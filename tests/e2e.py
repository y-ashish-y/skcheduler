#!/usr/bin/env python3
"""Black-box end-to-end tests for skchedulerd.

Starts build/skchedulerd against a throwaway data directory on a free loopback
port, with a known admin API key, and exercises the documented REST API,
scheduler tick, job runner (shell + JSON plugin protocols), webhooks, queues,
retries/chains, timeouts/aborts, API key privileges and restart persistence.

Scenarios
  1. status without key (version, hostname, pid, tick_age)
  2. API auth: missing/wrong key rejected; header, query and body accepted
  3. seeded categories/plugins/settings
  4. event lifecycle (create/get/schedule/update) and input validation
  5. manual shell run: env (JOB_*), params override, log, history, active jobs
  6. JSON plugin protocol: stdin JSON, progress, perf, complete, plain log
  7. failure, retry then success, failure chain_error and success chain
  8. timeout aborts process tree; abort_job aborts active; abort completed fails
  9. concurrency + queue (max_children=1), queue drains, flush_queue
 10. webhook delivery (job_start/job_complete) with custom header
 11. scheduler master state pause/resume and validation
 12. real scheduler minute tick (skipped with --skip-schedule)
 13. persistence of events/history across daemon restart
 14. API keys: restricted key denied run_event, reads allowed, delete/invalid

Usage:
  python3 tests/e2e.py [--daemon PATH] [--port PORT] [--admin-key KEY]
                       [--keep] [--verbose] [--skip-schedule]

Exit codes: 0 all scenarios passed, 1 failures or daemon startup failure,
2 daemon binary missing/not executable.

Exits 0 only if every non-skipped scenario passes. Uses the Python 3 standard
library only. Leaves no daemon or job child processes behind on exit.
"""

import argparse
import json
import os
import re
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DAEMON = REPO_ROOT / "build" / "skchedulerd"
DEFAULT_ADMIN_KEY = "0123456789abcdef0123456789abcdef"
TERMINAL_STATUSES = {"complete", "failed", "aborted", "launch_failure"}

_ADMIN = object()


# ---------------------------------------------------------------------------
# Small value helpers (tolerant of documented numeric/string flag variations)
# ---------------------------------------------------------------------------

def flag(value):
    """Interpret a JSON boolean or 0/1-ish flag."""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        return value.strip().lower() not in ("", "0", "false", "no", "off")
    return bool(value)


def as_int(value, what="value"):
    if isinstance(value, bool) or value is None:
        raise AssertionError(f"{what}: expected integer, got {value!r}")
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if not value.is_integer():
            raise AssertionError(f"{what}: expected integer, got {value!r}")
        return int(value)
    if isinstance(value, str):
        try:
            return int(value.strip(), 10)
        except ValueError:
            pass
    raise AssertionError(f"{what}: expected integer, got {value!r}")


def as_number(value, what="value"):
    if isinstance(value, bool) or value is None:
        raise AssertionError(f"{what}: expected number, got {value!r}")
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value.strip())
        except ValueError:
            pass
    raise AssertionError(f"{what}: expected number, got {value!r}")


def queue_count(value):
    """run_event queue count (number, or accept a list for tolerance)."""
    if value is None:
        return 0
    if isinstance(value, (list, tuple, dict)):
        return len(value)
    return as_int(value, "queue count")


def job_terminal(job):
    if not isinstance(job, dict):
        return False
    if str(job.get("status", "")).lower() in TERMINAL_STATUSES:
        return True
    return job.get("complete") is True


def job_code(job):
    return as_int(job.get("code", 0), "job code")


def log_value(log, key):
    prefix = key + "="
    for line in log.splitlines():
        line = line.strip()
        if line.startswith(prefix):
            return line[len(prefix):]
    return None


def is_success_code(code):
    return (isinstance(code, (int, float)) and not isinstance(code, bool)
            and code == 0)


# ---------------------------------------------------------------------------
# HTTP API client
# ---------------------------------------------------------------------------

class ApiClient:
    def __init__(self, port, admin_key, verbose=False):
        self.port = port
        self.admin_key = admin_key
        self.verbose = verbose
        self.base = f"http://127.0.0.1:{port}/api/app"

    def raw(self, name, params=None, method="POST", key=_ADMIN, auth="header",
            timeout=20.0):
        params = dict(params or {})
        method = method.upper()
        qs = []
        headers = {}
        body = None

        if auth == "none":
            pass
        elif key is not None:
            k = self.admin_key if key is _ADMIN else key
            if auth == "header":
                headers["X-API-Key"] = k
            elif auth == "query":
                qs.append(("api_key", k))
            elif auth == "body":
                if method != "POST":
                    raise ValueError("auth='body' requires POST")
                params["api_key"] = k
            else:
                raise ValueError(f"unknown auth mode: {auth}")

        url = f"{self.base}/{name}/v1"
        if method == "GET":
            for k, v in params.items():
                if isinstance(v, (list, tuple)):
                    for item in v:
                        qs.append((k, str(item)))
                else:
                    qs.append((k, str(v)))
            if qs:
                url += "?" + urllib.parse.urlencode(qs)
        else:
            if qs:
                url += "?" + urllib.parse.urlencode(qs)
            body = json.dumps(params).encode("utf-8")
            headers["Content-Type"] = "application/json"

        if self.verbose:
            shown = body.decode("utf-8", "replace")[:300] if body else ""
            print(f"  -> {method} /api/app/{name}/v1 auth={auth} "
                  f"params={shown or qs}", file=sys.stderr)

        req = urllib.request.Request(url, data=body, headers=headers,
                                     method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                status = resp.getcode()
                raw_bytes = resp.read()
        except urllib.error.HTTPError as exc:
            status = exc.code
            raw_bytes = exc.read()
        except Exception as exc:
            raise AssertionError(
                f"{name}: request to {url} failed: {exc}") from exc

        text = raw_bytes.decode("utf-8", "replace")
        try:
            data = json.loads(text) if text.strip() else None
        except Exception:
            data = text

        if self.verbose:
            shown = text[:500].replace("\n", " ")
            print(f"  <- {status} {shown}", file=sys.stderr)
        return status, data

    def ok(self, name, params=None, **kw):
        status, data = self.raw(name, params, **kw)
        assert status == 200, (
            f"{name}: expected HTTP 200, got {status}: {data!r}"[:1200])
        assert isinstance(data, dict), (
            f"{name}: expected JSON object, got "
            f"{type(data).__name__}: {data!r}"[:1200])
        code = data.get("code")
        assert is_success_code(code), (
            f"{name}: expected code 0, got {data!r}"[:1200])
        return data

    def err(self, name, params=None, **kw):
        status, data = self.raw(name, params, **kw)
        assert status == 200, (
            f"{name}: expected HTTP 200 error envelope, got {status}: "
            f"{data!r}"[:1200])
        assert isinstance(data, dict), (
            f"{name}: expected JSON error object, got "
            f"{type(data).__name__}: {data!r}"[:1200])
        code = data.get("code")
        nonzero = False
        if isinstance(code, bool):
            nonzero = False
        elif isinstance(code, (int, float)):
            nonzero = code != 0
        elif isinstance(code, str):
            nonzero = bool(code.strip()) and code.strip() != "0"
        assert nonzero, (
            f"{name}: expected non-zero numeric/string code, got {data!r}"
            [:1200])
        desc = data.get("description")
        assert isinstance(desc, str) and desc.strip(), (
            f"{name}: expected non-empty description, got {data!r}"[:1200])
        return data


# ---------------------------------------------------------------------------
# Polling / job helpers
# ---------------------------------------------------------------------------

def poll(fn, timeout, interval=0.1, desc="condition"):
    deadline = time.monotonic() + timeout
    last = None
    while True:
        try:
            last = fn()
        except Exception as exc:  # keep retrying until deadline
            last = exc
        if last and not isinstance(last, Exception):
            return last
        if time.monotonic() >= deadline:
            raise AssertionError(
                f"timed out after {timeout:g}s waiting for {desc}; "
                f"last={last!r}"[:2000])
        time.sleep(interval)


def get_job(api, job_id):
    resp = api.ok("get_job_status", {"id": job_id})
    job = resp.get("job")
    assert isinstance(job, dict), (
        f"get_job_status missing job object for {job_id}: {resp!r}"[:1200])
    return job


def wait_job(api, job_id, timeout=20.0, until=None, desc=None, interval=0.1):
    def check():
        job = get_job(api, job_id)
        if until is not None:
            return job if until(job) else None
        return job if job_terminal(job) else None

    return poll(check, timeout, interval, desc or f"job {job_id} to finish")


def wait_active(api, job_id, timeout=10.0):
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        job = get_job(api, job_id)
        last = job
        if str(job.get("status", "")).lower() == "active":
            return job
        if job_terminal(job):
            raise AssertionError(
                f"job {job_id} finished before becoming active: {job!r}")
        time.sleep(0.05)
    raise AssertionError(
        f"timed out waiting for job {job_id} to become active; last={last!r}")


def get_log(api, job_id, method="POST", **extra):
    params = {"id": job_id}
    params.update(extra)
    resp = api.ok("get_job_log", params, method=method)
    log = resp.get("log")
    assert isinstance(log, str), f"get_job_log missing log string: {resp!r}"
    return resp


def create_event(api, **fields):
    resp = api.ok("create_event", fields)
    eid = resp.get("id")
    assert isinstance(eid, str) and re.fullmatch(r"[0-9a-f]{8}", eid), (
        f"create_event expected 8-hex id, got {resp!r}")
    return eid


def create_plugin(api, **fields):
    resp = api.ok("create_plugin", fields)
    pid = resp.get("id")
    assert isinstance(pid, str) and pid.strip(), (
        f"create_plugin expected id, got {resp!r}")
    return pid


def write_script(path, body):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(textwrap.dedent(body).lstrip("\n"), encoding="utf-8")
    path.chmod(0o755)
    return path


def process_alive(pid):
    try:
        stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8",
                                                    errors="replace")
    except FileNotFoundError:
        return False
    except ProcessLookupError:
        return False
    except Exception:
        return True
    try:
        # Field 3 is state; comm in field 2 may contain spaces/parens.
        rest = stat.rsplit(")", 1)[1].strip()
        state = rest.split()[0]
        return state != "Z"
    except Exception:
        return True


def wait_pid_dead(pid, timeout=3.0, what="process"):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not process_alive(pid):
            return
        time.sleep(0.05)
    raise AssertionError(f"{what} pid {pid} is still running after {timeout:g}s")


# ---------------------------------------------------------------------------
# Daemon process management
# ---------------------------------------------------------------------------

def pick_free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class Daemon:
    def __init__(self, binary, data_dir, port, admin_key, log_dir,
                 verbose=False):
        self.binary = Path(binary)
        self.data_dir = Path(data_dir)
        self.port = port
        self.admin_key = admin_key
        self.log_dir = Path(log_dir)
        self.verbose = verbose
        self.proc = None
        self.pgid = None
        self._out_f = None
        self._err_f = None
        self.runs = []
        self.current = None

    def start(self, timeout=20.0):
        n = len(self.runs) + 1
        self.log_dir.mkdir(parents=True, exist_ok=True)
        out_path = self.log_dir / f"daemon-{n}.out"
        err_path = self.log_dir / f"daemon-{n}.err"
        out_f = open(out_path, "wb", buffering=0)
        err_f = open(err_path, "wb", buffering=0)
        cmd = [
            str(self.binary), "serve",
            "--data-dir", str(self.data_dir),
            "--port", str(self.port),
            "--admin-key", self.admin_key,
        ]
        if self.verbose:
            print(f"[daemon {n}] {' '.join(cmd)}", file=sys.stderr)
        try:
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=out_f,
                stderr=err_f,
                start_new_session=True,
                cwd=str(REPO_ROOT),
            )
        except Exception:
            out_f.close()
            err_f.close()
            raise

        self.proc = proc
        # start_new_session makes the child its own process-group leader.
        self.pgid = proc.pid
        self._out_f, self._err_f = out_f, err_f
        self.current = {"n": n, "out": out_path, "err": err_path}
        self.runs.append(self.current)

        deadline = time.monotonic() + timeout
        last = None
        status_url = f"http://127.0.0.1:{self.port}/api/app/status/v1"
        while time.monotonic() < deadline:
            rc = proc.poll()
            if rc is not None:
                self._close_files()
                raise RuntimeError(
                    f"daemon exited early with code {rc}\n{self.tail()}")
            try:
                with urllib.request.urlopen(status_url, timeout=1.0) as resp:
                    raw = resp.read()
                    if resp.getcode() == 200:
                        data = json.loads(raw.decode("utf-8", "replace"))
                        if isinstance(data, dict) and data.get("code") == 0:
                            return
            except Exception as exc:
                last = exc
            time.sleep(0.05)

        self.stop(graceful=True, timeout=2.0)
        raise RuntimeError(
            f"daemon did not become ready within {timeout:g}s "
            f"(last error: {last})\n{self.tail()}")

    def _close_files(self):
        for handle in (self._out_f, self._err_f):
            try:
                if handle:
                    handle.close()
            except Exception:
                pass
        self._out_f = None
        self._err_f = None

    def tail(self, max_bytes=4000):
        if not self.current:
            return ""
        parts = []
        for label, path in (("stdout", self.current["out"]),
                            ("stderr", self.current["err"])):
            try:
                data = Path(path).read_bytes()
            except FileNotFoundError:
                continue
            if len(data) > max_bytes:
                data = data[-max_bytes:]
            text = data.decode("utf-8", "replace").strip()
            if text:
                parts.append(f"--- daemon {label} (tail) ---\n{text}")
        return "\n".join(parts) if parts else "(no daemon output captured)"

    def stop(self, graceful=True, timeout=10.0):
        proc = self.proc
        pgid = self.pgid
        self.proc = None
        self.pgid = None
        rc = None
        if proc is not None:
            if proc.poll() is None:
                if graceful:
                    try:
                        proc.terminate()
                    except ProcessLookupError:
                        pass
                    try:
                        rc = proc.wait(timeout=timeout)
                    except subprocess.TimeoutExpired:
                        rc = None
                if proc.poll() is None:
                    try:
                        os.killpg(pgid, signal.SIGKILL)
                    except (ProcessLookupError, PermissionError):
                        pass
                    try:
                        proc.kill()
                    except ProcessLookupError:
                        pass
                    try:
                        rc = proc.wait(timeout=5.0)
                    except subprocess.TimeoutExpired:
                        rc = None
            else:
                rc = proc.returncode
            # Clean up any orphaned job children left in the daemon's group.
            if pgid:
                try:
                    os.killpg(pgid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError):
                    pass
        self._close_files()
        if self.verbose and proc is not None:
            print(f"[daemon] stopped rc={rc}", file=sys.stderr)
        return rc


# ---------------------------------------------------------------------------
# Scenarios
# ---------------------------------------------------------------------------

SCENARIOS = []


def scenario(label, skip_flag=False):
    def deco(fn):
        SCENARIOS.append((label, fn, skip_flag))
        return fn
    return deco


class Context:
    def __init__(self, daemon, api, tmpdir, scripts_dir, port, admin_key):
        self.daemon = daemon
        self.api = api
        self.tmpdir = tmpdir
        self.scripts_dir = scripts_dir
        self.port = port
        self.admin_key = admin_key
        self.state = {}


@scenario("status without key")
def scenario_status(api, ctx):
    st = api.ok("status", auth="none")
    version = st.get("version")
    assert isinstance(version, str) and version.strip(), f"bad version: {st!r}"
    hostname = st.get("hostname")
    assert isinstance(hostname, str) and hostname.strip(), (
        f"bad hostname: {st!r}")
    pid = as_int(st.get("pid"), "status.pid")
    assert pid > 0, f"bad pid: {st!r}"
    tick_age = as_number(st.get("tick_age"), "status.tick_age")
    assert tick_age >= 0, f"bad tick_age: {st!r}"


@scenario("API auth (missing/wrong rejected; header/query/body accepted)")
def scenario_auth(api, ctx):
    # No key at all.
    api.err("get_schedule", {"offset": 0, "limit": 5}, auth="none")
    # Wrong key.
    wrong = "0" * 32 if ctx.admin_key != "0" * 32 else "f" * 32
    api.err("get_schedule", {"offset": 0, "limit": 5}, key=wrong, auth="header")
    # Header auth with GET query params.
    r1 = api.ok("get_schedule", {"offset": 0, "limit": 3}, method="GET",
                auth="header")
    assert isinstance(r1.get("rows"), list), f"get_schedule rows: {r1!r}"
    # Query auth with GET query params (api_key + limit/offset in URL).
    r2 = api.ok("get_schedule", {"offset": 0, "limit": 3}, method="GET",
                auth="query")
    assert isinstance(r2.get("rows"), list), f"get_schedule rows: {r2!r}"
    # Body auth on POST.
    r3 = api.ok("get_schedule", {"offset": 0, "limit": 3}, method="POST",
                auth="body")
    assert isinstance(r3.get("rows"), list), f"get_schedule rows: {r3!r}"


@scenario("seeded categories/plugins/settings")
def scenario_seeds(api, ctx):
    cats = api.ok("get_categories")
    rows = cats.get("rows")
    assert isinstance(rows, list), f"get_categories rows: {cats!r}"
    cat_ids = {r.get("id") for r in rows if isinstance(r, dict)}
    assert "general" in cat_ids, f"missing general category: {cat_ids!r}"

    plugins = api.ok("get_plugins")
    prows = plugins.get("rows")
    assert isinstance(prows, list), f"get_plugins rows: {plugins!r}"
    plug_ids = {r.get("id") for r in prows if isinstance(r, dict)}
    assert {"shell", "http"} <= plug_ids, f"missing seed plugins: {plug_ids!r}"

    settings = api.ok("get_settings")
    value = settings.get("settings")
    assert isinstance(value, dict), f"get_settings settings: {settings!r}"


@scenario("event lifecycle + validation")
def scenario_event_lifecycle(api, ctx):
    script = "echo e2e-lifecycle"
    eid = create_event(
        api,
        title="E2E Shell",
        enabled=False,
        plugin="shell",
        category="general",
        timing={"minutes": [0]},
        params={"script": script},
    )
    ctx.state["lifecycle_event"] = eid

    got = api.ok("get_event", {"id": eid})
    ev = got.get("event")
    assert isinstance(ev, dict), f"get_event missing event: {got!r}"
    assert ev.get("id") == eid, f"event id mismatch: {ev!r}"
    assert ev.get("title") == "E2E Shell", f"event title: {ev!r}"
    assert ev.get("plugin") == "shell", f"event plugin: {ev!r}"
    assert ev.get("category") == "general", f"event category: {ev!r}"
    assert not flag(ev.get("enabled")), f"event should start disabled: {ev!r}"
    timing = ev.get("timing")
    assert isinstance(timing, dict) and timing.get("minutes") == [0], (
        f"event timing: {ev!r}")
    params = ev.get("params")
    assert isinstance(params, dict) and params.get("script") == script, (
        f"event params: {ev!r}")
    assert isinstance(got.get("jobs"), list), f"get_event jobs: {got!r}"
    if "queue" in got:
        as_int(got.get("queue"), "get_event.queue")

    sched = api.ok("get_schedule")
    rows = sched.get("rows")
    assert isinstance(rows, list), f"get_schedule rows: {sched!r}"
    assert any(isinstance(r, dict) and r.get("id") == eid for r in rows), (
        f"created event missing from get_schedule: {eid}")
    lst = sched.get("list")
    assert isinstance(lst, dict), f"get_schedule list: {sched!r}"
    assert as_int(lst.get("length"), "list.length") >= 1, (
        f"get_schedule list.length: {lst!r}")

    api.ok("update_event", {
        "id": eid,
        "title": "E2E Shell Renamed",
        "enabled": True,
        "notes": "renamed by e2e",
    })
    got2 = api.ok("get_event", {"id": eid})
    ev2 = got2.get("event")
    assert isinstance(ev2, dict), f"get_event after update: {got2!r}"
    assert ev2.get("title") == "E2E Shell Renamed", (
        f"title not updated: {ev2!r}")
    assert flag(ev2.get("enabled")) is True, f"enabled not updated: {ev2!r}"
    assert ev2.get("notes") == "renamed by e2e", f"notes not updated: {ev2!r}"

    # Disable again so minutes:[0] cannot fire during the rest of the suite.
    api.ok("update_event", {"id": eid, "enabled": False})

    bad_cases = [
        ("missing title", {"plugin": "shell", "params": {"script": "echo x"}}),
        ("unknown plugin", {
            "title": "E2E Bad Plugin", "plugin": "does_not_exist",
            "params": {"script": "echo x"},
        }),
        ("invalid timing minute 99", {
            "title": "E2E Bad Timing", "plugin": "shell",
            "timing": {"minutes": [99]}, "params": {"script": "echo x"},
        }),
        ("invalid timezone", {
            "title": "E2E Bad TZ", "plugin": "shell",
            "timezone": "Mars/Olympus", "params": {"script": "echo x"},
        }),
    ]
    for name, fields in bad_cases:
        try:
            api.err("create_event", fields)
        except AssertionError as exc:
            raise AssertionError(f"invalid create ({name}): {exc}") from exc


@scenario("manual shell run: env, params override, log, history")
def scenario_manual_run(api, ctx):
    script = textwrap.dedent("""\
        echo "manual-stdout-line"
        echo "manual-stderr-line" >&2
        sleep 1
        echo "JOB_EVENT=$JOB_EVENT"
        echo "JOB_ID=$JOB_ID"
        echo "JOB_NOW=$JOB_NOW"
        echo "CUSTOM_PARAM=$CUSTOM_PARAM"
        echo "GREETING=$GREETING"
        echo "JOB_SOURCE=$JOB_SOURCE"
    """)
    eid = create_event(
        api,
        title="E2E Manual Shell",
        plugin="shell",
        category="general",
        enabled=True,
        params={"script": script, "custom_param": "saved-value",
                "greeting": "hello-world"},
    )
    ctx.state["manual_event"] = eid

    run = api.ok("run_event", {
        "id": eid,
        "params": {"custom_param": "override-value"},
        "now": 1700000123,
    })
    ids = run.get("ids")
    assert isinstance(ids, list) and len(ids) == 1 and isinstance(ids[0], str) \
        and ids[0], f"run_event ids: {run!r}"
    jid = ids[0]
    ctx.state["manual_job"] = jid

    job = wait_job(api, jid, timeout=20.0)
    assert job_code(job) == 0, f"manual job failed: {job!r}"
    assert str(job.get("status", "")).lower() == "complete", (
        f"manual job status: {job!r}")
    assert isinstance(job.get("description", ""), str), f"description: {job!r}"
    elapsed = as_number(job.get("elapsed"), "job.elapsed")
    assert elapsed >= 0.5, f"elapsed too small for 1s script: {elapsed}"
    assert job.get("event") == eid, f"job.event: {job!r}"
    assert job.get("id") == jid, f"job.id: {job!r}"
    assert as_int(job.get("now"), "job.now") == 1700000123, (
        f"job.now: {job!r}")
    attempts = as_int(job.get("attempts"), "job.attempts")
    assert attempts >= 1, f"job.attempts: {job!r}"

    job_params = job.get("params")
    assert isinstance(job_params, dict), f"job.params: {job!r}"
    assert job_params.get("custom_param") == "override-value", (
        f"params override not merged: {job_params!r}")
    assert job_params.get("greeting") == "hello-world", (
        f"saved params lost: {job_params!r}")

    source = job.get("source")
    assert isinstance(source, str) and "API" in source, (
        f"job.source should mention API: {source!r}")

    # GET with query params + header auth.
    log_resp = get_log(api, jid, method="GET")
    log = log_resp["log"]
    assert "manual-stdout-line" in log, f"stdout missing from log: {log!r}"
    assert "manual-stderr-line" in log, f"stderr missing from log: {log!r}"
    assert log_value(log, "JOB_EVENT") == eid, (
        f"JOB_EVENT mismatch: {log_value(log, 'JOB_EVENT')!r} vs {eid}")
    assert log_value(log, "JOB_ID") == jid, (
        f"JOB_ID mismatch: {log_value(log, 'JOB_ID')!r} vs {jid}")
    now_val = log_value(log, "JOB_NOW")
    assert now_val is not None, f"JOB_NOW missing from log: {log!r}"
    assert abs(float(now_val) - 1700000123) < 0.001, (
        f"JOB_NOW override not used: {now_val!r}")
    assert log_value(log, "CUSTOM_PARAM") == "override-value", (
        f"uppercase param env not overridden: {log!r}")
    assert log_value(log, "GREETING") == "hello-world", (
        f"uppercase param env missing saved param: {log!r}")
    log_source = log_value(log, "JOB_SOURCE")
    assert log_source is not None and "API" in log_source, (
        f"JOB_SOURCE should include API: {log_source!r}")

    hist = api.ok("get_history", {"offset": 0, "limit": 100})
    hrows = hist.get("rows")
    assert isinstance(hrows, list), f"get_history rows: {hist!r}"
    assert any(isinstance(r, dict) and r.get("id") == jid for r in hrows), (
        f"manual job {jid} missing from get_history")

    ehist = api.ok("get_event_history",
                   {"id": eid, "offset": 0, "limit": 50}, method="GET")
    erows = ehist.get("rows")
    assert isinstance(erows, list), f"get_event_history rows: {ehist!r}"
    assert any(isinstance(r, dict) and r.get("id") == jid for r in erows), (
        f"manual job {jid} missing from get_event_history")

    active = api.ok("get_active_jobs")
    assert isinstance(active.get("jobs"), dict), (
        f"get_active_jobs jobs should be object: {active!r}")


@scenario("JSON plugin protocol: progress, perf, complete, plain log")
def scenario_json_plugin(api, ctx):
    script_path = write_script(ctx.scripts_dir / "json_plugin.py", """
        #!/usr/bin/env python3
        import sys, json, time

        raw = sys.stdin.readline()
        try:
            job = json.loads(raw) if raw.strip() else {}
        except Exception as exc:
            job = {"_error": str(exc)}

        def emit(obj):
            sys.stdout.write(json.dumps(obj) + "\\n")
            sys.stdout.flush()

        ok = (isinstance(job, dict) and bool(job.get("id"))
              and isinstance(job.get("params"), dict))
        print("stdin-ok" if ok else "stdin-bad:" + repr(job), flush=True)
        if ok:
            print("stdin-foo=" + str(job.get("params", {}).get("foo")), flush=True)
        print("json-plugin plain stdout line", flush=True)
        print("json-plugin plain stderr line", file=sys.stderr, flush=True)
        emit({"progress": 0.5})
        time.sleep(0.25)
        emit({"perf": "scale=1&total=1.23&foo=bar"})
        time.sleep(0.25)
        emit({"complete": 1, "code": 0, "description": "Good"})
        time.sleep(0.05)
    """)
    plugin_id = create_plugin(
        api,
        title="E2E JSON Plugin",
        executable=str(script_path),
        enabled=True,
        params=[{"id": "foo", "label": "Foo", "type": "text", "value": "bar"}],
        notes="e2e json plugin",
    )
    eid = create_event(
        api,
        title="E2E JSON Run",
        plugin=plugin_id,
        category="general",
        enabled=True,
        params={"foo": "baz"},
    )

    run = api.ok("run_event", {"id": eid})
    ids = run.get("ids")
    assert isinstance(ids, list) and len(ids) == 1 and ids[0], (
        f"run_event ids: {run!r}")
    jid = ids[0]

    seen_progress = [0.0]

    def check():
        job = get_job(api, jid)
        try:
            seen_progress[0] = max(seen_progress[0],
                                   float(job.get("progress") or 0))
        except (TypeError, ValueError):
            pass
        return job if job_terminal(job) else None

    job = poll(check, 20.0, 0.05, f"JSON plugin job {jid} to finish")
    assert job_code(job) == 0, f"JSON plugin job failed: {job!r}"
    assert str(job.get("status", "")).lower() == "complete", (
        f"JSON plugin status: {job!r}")

    desc = job.get("description")
    assert isinstance(desc, str) and "Good" in desc, (
        f"JSON plugin description not retained: {job!r}")

    perf = job.get("perf")
    assert isinstance(perf, str) and perf.strip(), (
        f"JSON plugin perf empty: {job!r}")

    final_progress = as_number(job.get("progress", 0), "job.progress")
    assert final_progress == 1.0 or seen_progress[0] == 1.0, (
        f"progress never reached 1 at completion: "
        f"final={final_progress}, seen={seen_progress[0]}, job={job!r}")

    log_resp = get_log(api, jid)
    log = log_resp["log"]
    assert "stdin-ok" in log, f"plugin stdin JSON not valid/params missing: {log!r}"
    assert "stdin-foo=baz" in log, f"event params not passed on stdin: {log!r}"
    assert "json-plugin plain stdout line" in log, (
        f"non-JSON stdout not captured: {log!r}")
    assert "json-plugin plain stderr line" in log, (
        f"non-JSON stderr not captured: {log!r}")


@scenario("failure, retries, success chain and failure chain_error")
def scenario_retries_chains(api, ctx):
    counter_path = ctx.tmpdir / "retry_counter.txt"
    retry_script = write_script(ctx.scripts_dir / "retry_plugin.py", f"""
        #!/usr/bin/env python3
        import sys, json

        sys.stdin.readline()
        counter = {str(counter_path)!r}
        try:
            with open(counter, "r", encoding="utf-8") as fh:
                n = int(fh.read().strip() or "0")
        except Exception:
            n = 0
        n += 1
        with open(counter, "w", encoding="utf-8") as fh:
            fh.write(str(n))

        def emit(obj):
            sys.stdout.write(json.dumps(obj) + "\\n")
            sys.stdout.flush()

        print("PLUGIN-ATTEMPT-%d" % n, flush=True)
        if n == 1:
            emit({{"complete": 1, "code": 7, "description": "Boom seven"}})
        else:
            emit({{"complete": 1, "code": 0, "description": "Recovered"}})
    """)
    retry_pid = create_plugin(
        api, title="E2E Retry Plugin", executable=str(retry_script),
        enabled=True, params=[])
    retry_eid = create_event(
        api,
        title="E2E Retry Event",
        plugin=retry_pid,
        category="general",
        enabled=True,
        retries=1,
        retry_delay=0,
    )
    run = api.ok("run_event", {"id": retry_eid})
    ids = run.get("ids")
    assert isinstance(ids, list) and len(ids) == 1 and ids[0], (
        f"retry run_event ids: {run!r}")
    retry_jid = ids[0]

    job = wait_job(
        api, retry_jid, timeout=20.0,
        until=lambda j: job_terminal(j)
        and as_int(j.get("attempts", 0), "attempts") >= 2,
        desc="retry job to finish after >=2 attempts",
    )
    assert job_code(job) == 0, f"retry job final code: {job!r}"
    assert str(job.get("status", "")).lower() == "complete", (
        f"retry job final status: {job!r}")
    attempts = as_int(job.get("attempts"), "job.attempts")
    assert attempts >= 2, f"expected >=2 attempts, got {attempts}: {job!r}"
    try:
        counter = int(counter_path.read_text(encoding="utf-8").strip())
    except Exception as exc:
        raise AssertionError(f"retry counter missing/unreadable: {exc}")
    assert counter >= 2, f"plugin counter expected >=2 runs, got {counter}"
    log = get_log(api, retry_jid)["log"]
    assert "PLUGIN-ATTEMPT-2" in log, (
        f"retry log missing second attempt marker: {log!r}")

    # Target event for chains (enabled).
    target_eid = create_event(
        api,
        title="E2E Chain Target",
        plugin="shell",
        category="general",
        enabled=True,
        params={"script": "echo chain-target-ran"},
    )

    # Always-failing plugin (retries=0) with chain_error -> target.
    fail_script = write_script(ctx.scripts_dir / "fail_plugin.py", """
        #!/usr/bin/env python3
        import sys, json

        sys.stdin.readline()

        def emit(obj):
            sys.stdout.write(json.dumps(obj) + "\\n")
            sys.stdout.flush()

        print("ALWAYS-FAIL-ATTEMPT", flush=True)
        emit({"complete": 1, "code": 7, "description": "Always fails"})
    """)
    fail_pid = create_plugin(
        api, title="E2E Fail Plugin", executable=str(fail_script),
        enabled=True, params=[])
    fail_eid = create_event(
        api,
        title="E2E Fail Event",
        plugin=fail_pid,
        category="general",
        enabled=True,
        retries=0,
        chain_error=target_eid,
    )
    run2 = api.ok("run_event", {"id": fail_eid})
    fids = run2.get("ids")
    assert isinstance(fids, list) and len(fids) == 1 and fids[0], (
        f"fail run_event ids: {run2!r}")
    fail_jid = fids[0]
    fail_job = wait_job(api, fail_jid, timeout=20.0)
    assert str(fail_job.get("status", "")).lower() == "failed", (
        f"fail job status should be failed: {fail_job!r}")
    assert job_code(fail_job) == 7, f"fail job code should be 7: {fail_job!r}"
    fdesc = fail_job.get("description")
    assert isinstance(fdesc, str) and fdesc.strip(), (
        f"fail job missing description: {fail_job!r}")

    def target_rows():
        resp = api.ok("get_event_history",
                      {"id": target_eid, "offset": 0, "limit": 50})
        rows = resp.get("rows")
        assert isinstance(rows, list), f"get_event_history rows: {resp!r}"
        return rows

    chained = poll(
        lambda: next((r for r in target_rows()
                      if isinstance(r, dict) and job_terminal(r)), None),
        15.0, 0.1, "chain_error target job to appear in event history")
    assert job_code(chained) == 0, f"chain_error target job failed: {chained!r}"
    base_ids = {r.get("id") for r in target_rows() if isinstance(r, dict)}

    # Success chain: another event chains to the same target.
    main_eid = create_event(
        api,
        title="E2E Chain Success Main",
        plugin="shell",
        category="general",
        enabled=True,
        chain=target_eid,
        params={"script": "echo chain-success-main"},
    )
    run3 = api.ok("run_event", {"id": main_eid})
    mids = run3.get("ids")
    assert isinstance(mids, list) and len(mids) == 1 and mids[0], (
        f"chain main run_event ids: {run3!r}")
    main_job = wait_job(api, mids[0], timeout=20.0)
    assert job_code(main_job) == 0, f"chain main job failed: {main_job!r}"
    assert str(main_job.get("status", "")).lower() == "complete", (
        f"chain main status: {main_job!r}")

    chained2 = poll(
        lambda: next((r for r in target_rows()
                      if isinstance(r, dict)
                      and r.get("id") not in base_ids
                      and job_terminal(r)), None),
        15.0, 0.1, "success-chain target job to appear in event history")
    assert job_code(chained2) == 0, f"success chain target job failed: {chained2!r}"


@scenario("timeout kills process tree; abort active; abort completed fails")
def scenario_timeout_abort(api, ctx):
    child_pid_file = ctx.tmpdir / "timeout_child.pid"
    timeout_script = (
        'echo "timeout-begin"\n'
        'sleep 30 &\n'
        'child=$!\n'
        f'echo "$child" > {shlex.quote(str(child_pid_file))}\n'
        'wait "$child"\n'
    )
    timeout_eid = create_event(
        api,
        title="E2E Timeout",
        plugin="shell",
        category="general",
        enabled=True,
        timeout=1,
        params={"script": timeout_script},
    )
    run = api.ok("run_event", {"id": timeout_eid})
    ids = run.get("ids")
    assert isinstance(ids, list) and len(ids) == 1 and ids[0], (
        f"timeout run_event ids: {run!r}")
    timeout_jid = ids[0]
    job = wait_job(api, timeout_jid, timeout=15.0)
    status = str(job.get("status", "")).lower()
    assert status in ("aborted", "failed"), (
        f"timeout job status should be aborted/failed: {job!r}")
    assert job_code(job) != 0, f"timeout job code should be non-zero: {job!r}"
    elapsed = as_number(job.get("elapsed"), "job.elapsed")
    assert elapsed < 10, f"timeout job elapsed too large: {elapsed}"
    pid = as_int(job.get("pid"), "job.pid")
    assert pid > 0, f"timeout job missing pid: {job!r}"
    wait_pid_dead(pid, timeout=3.0, what="timeout shell process")
    assert child_pid_file.exists(), (
        f"timeout script did not record child pid: {child_pid_file}")
    child_pid = as_int(
        child_pid_file.read_text(encoding="utf-8").strip(), "child pid")
    wait_pid_dead(child_pid, timeout=3.0, what="timeout child process")

    # Abort an active long-running job.
    abort_eid = create_event(
        api,
        title="E2E Abort",
        plugin="shell",
        category="general",
        enabled=True,
        params={"script": "echo abort-begin\nsleep 30\necho abort-end"},
    )
    run2 = api.ok("run_event", {"id": abort_eid})
    ids2 = run2.get("ids")
    assert isinstance(ids2, list) and len(ids2) == 1 and ids2[0], (
        f"abort run_event ids: {run2!r}")
    abort_jid = ids2[0]
    active_job = wait_active(api, abort_jid, timeout=10.0)
    api.ok("abort_job", {"id": abort_jid})
    aborted = wait_job(api, abort_jid, timeout=10.0)
    assert str(aborted.get("status", "")).lower() == "aborted", (
        f"aborted job status should be aborted: {aborted!r}")
    assert job_code(aborted) != 0, f"aborted job code non-zero: {aborted!r}"
    abort_pid = as_int(
        aborted.get("pid") or active_job.get("pid"), "aborted job pid")
    assert abort_pid > 0, f"aborted job pid missing: {aborted!r}"
    wait_pid_dead(abort_pid, timeout=3.0, what="aborted job process")

    # Aborting a completed job must fail.
    api.err("abort_job", {"id": timeout_jid})


@scenario("concurrency + queue + flush_queue")
def scenario_concurrency_queue(api, ctx):
    conc_eid = create_event(
        api,
        title="E2E Concurrency",
        plugin="shell",
        category="general",
        enabled=True,
        max_children=1,
        queue=True,
        queue_max=5,
        params={"script": "echo conc-start\nsleep 3\necho conc-end"},
    )
    t0 = time.monotonic()
    r1 = api.ok("run_event", {"id": conc_eid})
    ids1 = r1.get("ids")
    assert isinstance(ids1, list) and len(ids1) == 1 and ids1[0], (
        f"first run_event ids: {r1!r}")
    jid1 = ids1[0]
    wait_active(api, jid1, timeout=10.0)

    r2 = api.ok("run_event", {"id": conc_eid})
    ids2 = r2.get("ids")
    assert isinstance(ids2, list) and len(ids2) == 1 and ids2[0], (
        f"second run_event ids: {r2!r}")
    jid2 = ids2[0]
    assert jid2 != jid1, f"second run reused first job id: {jid2}"
    assert len(ids1 + ids2) == 2, f"expected 2 job ids total: {r1!r} {r2!r}"
    assert queue_count(r2.get("queue")) >= 1, (
        f"second run_event should report queue>=1: {r2!r}")

    queued_job = get_job(api, jid2)
    assert str(queued_job.get("status", "")).lower() == "queued", (
        f"second job should be queued: {queued_job!r}")

    qresp = api.ok("get_queues")
    queues = qresp.get("queues")
    qrows = qresp.get("rows")
    assert isinstance(queues, dict), f"get_queues queues: {qresp!r}"
    assert isinstance(qrows, list), f"get_queues rows: {qresp!r}"
    found_queued = (
        jid2 in (queues.get(conc_eid) or [])
        or any(isinstance(r, dict) and r.get("id") == jid2 for r in qrows)
    )
    assert found_queued, f"queued job {jid2} missing from get_queues: {qresp!r}"

    job1 = wait_job(api, jid1, timeout=20.0)
    job2 = wait_job(api, jid2, timeout=20.0)
    for label, job in (("first", job1), ("second", job2)):
        assert job_code(job) == 0, f"{label} job failed: {job!r}"
        assert str(job.get("status", "")).lower() == "complete", (
            f"{label} job status: {job!r}")
    total = time.monotonic() - t0
    assert total >= 5.0, (
        f"two 3s jobs with max_children=1 finished too fast: {total:.2f}s")

    def queue_drained():
        resp = api.ok("get_queues")
        q = resp.get("queues")
        rows = resp.get("rows")
        assert isinstance(q, dict), f"get_queues queues: {resp!r}"
        assert isinstance(rows, list), f"get_queues rows: {resp!r}"
        leftover = q.get(conc_eid) or []
        if leftover:
            return None
        if any(isinstance(r, dict) and r.get("id") in (jid1, jid2)
               for r in rows):
            return None
        return resp

    poll(queue_drained, 3.0, 0.1, "queue to be empty after completion")

    # Queue flush test (short sleep to keep runtime small).
    flush_eid = create_event(
        api,
        title="E2E Flush Queue",
        plugin="shell",
        category="general",
        enabled=True,
        max_children=1,
        queue=True,
        queue_max=5,
        params={"script": "echo flush-start\nsleep 2\necho flush-end"},
    )
    f1 = api.ok("run_event", {"id": flush_eid})
    fids1 = f1.get("ids")
    assert isinstance(fids1, list) and len(fids1) == 1 and fids1[0], (
        f"flush first run ids: {f1!r}")
    fjid1 = fids1[0]
    wait_active(api, fjid1, timeout=10.0)
    f2 = api.ok("run_event", {"id": flush_eid})
    fids2 = f2.get("ids")
    assert isinstance(fids2, list) and len(fids2) == 1 and fids2[0], (
        f"flush second run ids: {f2!r}")
    fjid2 = fids2[0]
    assert queue_count(f2.get("queue")) >= 1, (
        f"flush second run should be queued: {f2!r}")
    api.ok("flush_queue", {"id": flush_eid})

    def flush_drained():
        resp = api.ok("get_queues")
        q = resp.get("queues")
        rows = resp.get("rows")
        assert isinstance(q, dict), f"get_queues queues: {resp!r}"
        assert isinstance(rows, list), f"get_queues rows: {resp!r}"
        if q.get(flush_eid):
            return None
        if any(isinstance(r, dict) and r.get("id") == fjid2 for r in rows):
            return None
        return resp

    poll(flush_drained, 3.0, 0.1, "flushed queue to be empty")
    fj = wait_job(api, fjid1, timeout=15.0)
    assert job_code(fj) == 0, f"flush first job failed: {fj!r}"
    assert str(fj.get("status", "")).lower() == "complete", (
        f"flush first job status: {fj!r}")


@scenario("webhook delivery with custom header")
def scenario_webhook(api, ctx):
    hooks = []
    lock = threading.Lock()

    class HookHandler(BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length > 0 else b""
            try:
                body = json.loads(raw.decode("utf-8")) if raw else None
            except Exception:
                body = raw.decode("utf-8", "replace")
            with lock:
                hooks.append({
                    "path": self.path,
                    "headers": dict(self.headers.items()),
                    "body": body,
                })
            payload = b'{"code":0}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), HookHandler)
    server.daemon_threads = True
    hook_port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        hook_url = (f"http://127.0.0.1:{hook_port}/hook "
                    f"[header: X-Test: sk]")
        eid = create_event(
            api,
            title="E2E Webhook",
            plugin="shell",
            category="general",
            enabled=True,
            web_hook=hook_url,
            params={"script": "echo webhook-e2e-ok"},
        )
        run = api.ok("run_event", {"id": eid})
        ids = run.get("ids")
        assert isinstance(ids, list) and len(ids) == 1 and ids[0], (
            f"webhook run ids: {run!r}")
        jid = ids[0]
        job = wait_job(api, jid, timeout=20.0)
        assert job_code(job) == 0, f"webhook job failed: {job!r}"
        assert str(job.get("status", "")).lower() == "complete", (
            f"webhook job status: {job!r}")

        def matching(action):
            with lock:
                snapshot = list(hooks)
            for h in snapshot:
                b = h.get("body")
                if (isinstance(b, dict)
                        and str(b.get("action", "")).lower() == action
                        and b.get("id") == jid
                        and b.get("event") == eid):
                    return h
            return None

        poll(lambda: matching("job_start") and matching("job_complete"),
             15.0, 0.1, f"job_start and job_complete webhooks for {jid}")

        for action in ("job_start", "job_complete"):
            h = matching(action)
            assert h is not None, (
                f"missing {action} webhook; received={hooks!r}")
            assert h["path"].split("?")[0] == "/hook", (
                f"unexpected webhook path: {h!r}")
            body = h["body"]
            assert body.get("id") == jid, f"{action} body id: {body!r}"
            assert body.get("event") == eid, f"{action} body event: {body!r}"
            assert str(body.get("action", "")).lower() == action, (
                f"{action} body action: {body!r}")
            header = next((v for k, v in h["headers"].items()
                           if k.lower() == "x-test"), None)
            assert header == "sk", (
                f"{action} webhook missing/custom header X-Test=sk: "
                f"headers={h['headers']!r}")
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3.0)


@scenario("scheduler master state pause/resume")
def scenario_master_state(api, ctx):
    st = api.ok("get_master_state")
    state = st.get("state")
    assert isinstance(state, dict), f"get_master_state state: {st!r}"
    assert flag(state.get("enabled")) is True, (
        f"scheduler should start enabled: {st!r}")
    try:
        api.ok("update_master_state", {"enabled": 0})
        st0 = api.ok("get_master_state")
        assert flag(st0["state"].get("enabled")) is False, (
            f"update_master_state 0 not persisted: {st0!r}")
        api.err("update_master_state", {"enabled": 99})
        st_after_bad = api.ok("get_master_state")
        assert flag(st_after_bad["state"].get("enabled")) is False, (
            f"invalid update_master_state changed state: {st_after_bad!r}")
    finally:
        api.ok("update_master_state", {"enabled": 1})
    st1 = api.ok("get_master_state")
    assert flag(st1["state"].get("enabled")) is True, (
        f"update_master_state 1 not persisted: {st1!r}")


@scenario("API keys: restricted privileges, delete, invalid")
def scenario_api_keys(api, ctx):
    restricted_key = "fedcba9876543210fedcba9876543210"
    resp = api.ok("create_api_key", {
        "title": "E2E Restricted",
        "key": restricted_key,
        "enabled": True,
        "description": "e2e restricted key",
        "privileges": {
            "admin": False,
            "create_events": False,
            "edit_events": False,
            "delete_events": False,
            "run_events": False,
            "abort_events": False,
            "state_update": False,
            "job_read_only": False,
        },
    })
    key_id = resp.get("id")
    key_val = resp.get("key")
    assert isinstance(key_id, str) and key_id.strip(), (
        f"create_api_key missing id: {resp!r}")
    assert isinstance(key_val, str) and key_val.strip(), (
        f"create_api_key missing key: {resp!r}")

    ev_id = create_event(
        api,
        title="E2E Key Event",
        plugin="shell",
        category="general",
        enabled=True,
        params={"script": "echo key-event-ok"},
    )

    api.err("run_event", {"id": ev_id}, key=key_val, auth="header")

    # Read endpoints work with the restricted key.
    for name, params in (
        ("get_schedule", {"offset": 0, "limit": 10}),
        ("get_categories", {}),
        ("get_plugins", {}),
        ("get_settings", {}),
        ("get_history", {"offset": 0, "limit": 10}),
        ("get_event", {"id": ev_id}),
    ):
        api.ok(name, params, key=key_val, auth="header")

    # Admin can still run the event; restricted key must not have launched it.
    admin_run = api.ok("run_event", {"id": ev_id})
    ids = admin_run.get("ids")
    assert isinstance(ids, list) and len(ids) == 1 and ids[0], (
        f"admin run_event ids: {admin_run!r}")
    job = wait_job(api, ids[0], timeout=15.0)
    assert job_code(job) == 0 and \
        str(job.get("status", "")).lower() == "complete", (
        f"key event job failed: {job!r}")

    # Delete the restricted key; it and an unknown key must then fail.
    api.ok("delete_api_key", {"id": key_id})
    api.err("get_schedule", key=key_val, auth="header")

    invalid_key = "deadbeef" * 4
    if invalid_key == ctx.admin_key:
        invalid_key = "cafebabe" * 4
    api.err("get_schedule", key=invalid_key, auth="header")


@scenario("scheduler real minute tick", skip_flag=True)
def scenario_schedule_tick(api, ctx):
    now = time.time()
    next_minute = (int(now // 60) + 1) * 60
    marker = f"scheduled-{int(now)}"
    eid = create_event(
        api,
        title="E2E Schedule Tick",
        plugin="shell",
        category="general",
        enabled=True,
        timing={},
        catch_up=False,
        params={"script": f"echo {marker}"},
    )
    ctx.state["schedule_event"] = eid
    try:
        def find_job():
            hist = api.ok("get_event_history",
                          {"id": eid, "offset": 0, "limit": 20})
            rows = hist.get("rows")
            assert isinstance(rows, list), f"get_event_history rows: {hist!r}"
            if rows:
                return rows[0]
            active = api.ok("get_active_jobs")
            jobs = active.get("jobs")
            assert isinstance(jobs, dict), f"get_active_jobs jobs: {active!r}"
            for j in jobs.values():
                if isinstance(j, dict) and j.get("event") == eid:
                    return j
            return None

        job = poll(
            find_job, 80.0, 0.2,
            f"scheduled job (next minute boundary was "
            f"{time.strftime('%H:%M', time.localtime(next_minute))}, "
            f"in {max(0.0, next_minute - time.time()):.0f}s)")
        jid = job.get("id")
        assert isinstance(jid, str) and jid, f"scheduled job missing id: {job!r}"

        # Disable immediately so subsequent minutes do not fire it again.
        api.ok("update_event", {"id": eid, "enabled": False})

        final = wait_job(api, jid, timeout=15.0)
        assert str(final.get("status", "")).lower() == "complete", (
            f"scheduled job status: {final!r}")
        assert job_code(final) == 0, f"scheduled job failed: {final!r}"
        assert final.get("event") == eid, f"scheduled job event: {final!r}"
        source = final.get("source")
        assert source == "Scheduler", (
            f"scheduled job source should be Scheduler: {source!r}")
        log = get_log(api, jid)["log"]
        assert marker in log, f"scheduled job log missing marker: {log!r}"

        got = api.ok("get_event", {"id": eid})
        assert flag(got["event"].get("enabled")) is False, (
            f"scheduled event was not disabled: {got!r}")
    finally:
        try:
            api.ok("update_event", {"id": eid, "enabled": False})
        except Exception:
            pass


@scenario("persistence across restart")
def scenario_restart(api, ctx):
    lifecycle = ctx.state.get("lifecycle_event")
    manual_job = ctx.state.get("manual_job")
    assert lifecycle, "lifecycle event id missing (scenario 4 did not set it)"
    assert manual_job, "manual job id missing (scenario 5 did not set it)"

    ctx.daemon.stop(graceful=True, timeout=10.0)
    ctx.daemon.start(timeout=20.0)
    api2 = ApiClient(ctx.port, ctx.admin_key, verbose=api.verbose)

    st = api2.ok("status", auth="none")
    assert is_success_code(st.get("code"))

    got = api2.ok("get_event", {"id": lifecycle})
    ev = got.get("event")
    assert isinstance(ev, dict), f"get_event after restart: {got!r}"
    assert ev.get("id") == lifecycle, f"persisted event id: {ev!r}"
    assert ev.get("title") == "E2E Shell Renamed", (
        f"persisted event title: {ev!r}")

    hist = api2.ok("get_history", {"offset": 0, "limit": 100})
    rows = hist.get("rows")
    assert isinstance(rows, list), f"get_history after restart: {hist!r}"
    assert any(isinstance(r, dict) and r.get("id") == manual_job
               for r in rows), (
        f"persisted job {manual_job} missing from get_history after restart")

    log = get_log(api2, manual_job, method="GET")["log"]
    assert "manual-stdout-line" in log, (
        f"persisted job log missing after restart: {log!r}")


# ---------------------------------------------------------------------------
# Main runner
# ---------------------------------------------------------------------------

def parse_args(argv):
    parser = argparse.ArgumentParser(
        prog="e2e.py",
        description="Black-box end-to-end tests for skchedulerd "
                    "(Cronicle v1 parity gate).",
        epilog="Requires a compiled daemon at build/skchedulerd unless "
               "--daemon is given. Runs in ~30s normally, up to ~100s with "
               "the real-minute scheduler test; use --skip-schedule to skip.",
    )
    parser.add_argument(
        "--daemon", default=str(DEFAULT_DAEMON), metavar="PATH",
        help="path to skchedulerd binary (default: build/skchedulerd "
             "relative to repo root)")
    parser.add_argument(
        "--port", type=int, default=None, metavar="PORT",
        help="daemon listen port (default: pick a free loopback port)")
    parser.add_argument(
        "--admin-key", default=DEFAULT_ADMIN_KEY, metavar="KEY",
        help="admin API key passed to skchedulerd "
             f"(default: {DEFAULT_ADMIN_KEY})")
    parser.add_argument(
        "--keep", action="store_true",
        help="keep the temporary data/script/log directory after the run")
    parser.add_argument(
        "--verbose", action="store_true",
        help="print daemon start/stop, HTTP requests/responses and tracebacks")
    parser.add_argument(
        "--skip-schedule", action="store_true",
        help="skip the real minute-boundary scheduler tick scenario")
    return parser.parse_args(argv)


def main(argv=None):
    args = parse_args(argv if argv is not None else sys.argv[1:])

    daemon_raw = Path(args.daemon).expanduser()
    if not daemon_raw.is_absolute():
        daemon_raw = Path.cwd() / daemon_raw
    daemon_path = daemon_raw.resolve()
    if not daemon_path.is_file():
        print(f"error: daemon binary not found: {daemon_path} "
              f"(use --daemon PATH)", file=sys.stderr)
        return 2
    if not os.access(daemon_path, os.X_OK):
        print(f"error: daemon binary is not executable: {daemon_path}",
              file=sys.stderr)
        return 2

    port = args.port if args.port is not None else pick_free_port()
    if not (1 <= port <= 65535):
        print(f"error: invalid port: {port}", file=sys.stderr)
        return 2

    try:
        tmpdir = Path(tempfile.mkdtemp(prefix="skcheduler-e2e-"))
    except Exception as exc:
        print(f"error: could not create temp dir: {exc}", file=sys.stderr)
        return 1
    data_dir = tmpdir / "data"
    scripts_dir = tmpdir / "scripts"
    logs_dir = tmpdir / "logs"
    scripts_dir.mkdir(parents=True, exist_ok=True)

    daemon = Daemon(
        binary=daemon_path,
        data_dir=data_dir,
        port=port,
        admin_key=args.admin_key,
        log_dir=logs_dir,
        verbose=args.verbose,
    )

    exit_code = 0
    try:
        try:
            daemon.start(timeout=20.0)
        except Exception as exc:
            print(f"ERROR: failed to start daemon: {exc}", file=sys.stderr)
            return 1

        api = ApiClient(port, args.admin_key, verbose=args.verbose)
        ctx = Context(daemon, api, tmpdir, scripts_dir, port, args.admin_key)

        passed = 0
        skipped = 0
        failures = []
        started_at = time.monotonic()
        if args.verbose:
            print(f"[e2e] daemon={daemon_path} port={port} "
                  f"data_dir={data_dir}", file=sys.stderr)

        for idx, (label, fn, skip_flag) in enumerate(SCENARIOS, start=1):
            if skip_flag and args.skip_schedule:
                print(f"SKIP  {idx:02d} {label} (--skip-schedule)",
                      flush=True)
                skipped += 1
                continue
            t0 = time.monotonic()
            try:
                fn(api, ctx)
                dt = time.monotonic() - t0
                print(f"PASS  {idx:02d} {label} ({dt:.2f}s)", flush=True)
                passed += 1
            except Exception as exc:
                dt = time.monotonic() - t0
                msg = str(exc) or exc.__class__.__name__
                print(f"FAIL  {idx:02d} {label} ({dt:.2f}s): {msg}",
                      flush=True)
                failures.append((label, msg))
                if args.verbose:
                    traceback.print_exc()
                rc = daemon.proc.poll() if daemon.proc is not None else None
                if rc is not None:
                    print(f"      (daemon exited unexpectedly with code {rc})",
                          flush=True)

        total_dt = time.monotonic() - started_at
        print(f"\nSummary: {passed} passed, {len(failures)} failed, "
              f"{skipped} skipped in {total_dt:.1f}s", flush=True)
        if failures:
            print("Failed scenarios:")
            for label, msg in failures:
                first = msg.splitlines()[0] if msg else ""
                print(f"  - {label}: {first}"[:600])
            tail = daemon.tail()
            if tail:
                print("Daemon output tail:")
                print(tail)
            exit_code = 1
    finally:
        try:
            daemon.stop(graceful=True, timeout=10.0)
        except Exception as exc:
            print(f"warning: error stopping daemon: {exc}", file=sys.stderr)
        if tmpdir.exists():
            if args.keep:
                print(f"Kept temp dir: {tmpdir}")
            else:
                shutil.rmtree(tmpdir, ignore_errors=True)
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
