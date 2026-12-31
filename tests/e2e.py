#!/usr/bin/env python3
"""Black-box end-to-end tests for skchedulerd.

Starts build/skchedulerd against a throwaway data directory on a free loopback
port, with a known admin API key, and exercises the documented REST API,
scheduler tick, job runner (shell + JSON plugin protocols), webhooks, queues,
retries/chains, timeouts/aborts, API key privileges, restart persistence and
the local MCP endpoint (protocol, auth, tools, jobs, logs).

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
 12. API keys: restricted key denied run_event, reads allowed, delete/invalid
 13. real scheduler minute tick (skipped with --skip-schedule)
 14. persistence of events/history across daemon restart
 15. MCP 2026-07-28: auth/origin/headers, discover, tools, CRUD including
     script_path file loading, jobs, logs, privileges
 16. MCP client workflow using Blood's pkg/mcp/http (build/mcp-check)

Usage:
  python3 tests/e2e.py [--daemon PATH] [--port PORT] [--admin-key KEY]
                       [--keep] [--verbose] [--skip-schedule]

Exit codes: 0 all scenarios passed, 1 failures or daemon startup failure,
2 daemon binary missing/not executable.

Exits 0 only if every non-skipped scenario passes. Uses the Python 3 standard
library only. Leaves no daemon or job child processes behind on exit.
"""

import argparse
import http.client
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
    expected_base = f"http://127.0.0.1:{ctx.port}"
    assert value.get("base_app_url") == expected_base, (
        f"default base_app_url should follow the listen port {expected_base}: "
        f"{value!r}")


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

    # Crontab timing input must be normalized to dimension arrays.
    cron_eid = create_event(
        api,
        title="E2E Crontab Normalize",
        plugin="shell",
        category="general",
        enabled=False,
        timing={"crontab": "0 9 * * *"},
        params={"script": "echo cron"},
    )
    cron_ev = api.ok("get_event", {"id": cron_eid})["event"]
    assert cron_ev.get("timing") == {"hours": [9], "minutes": [0]}, (
        f"crontab timing was not normalized: {cron_ev.get('timing')!r}")

    # Verify get_event returns cursor_ts/cursor_time and queue count when queried by title.
    assert "cursor_ts" in cron_ev or "cursor_ts" in api.ok("get_event", {"id": cron_eid}), (
        "get_event missing cursor_ts")
    q_ev_title = "E2E Queue By Title"
    q_ev_id = create_event(
        api,
        title=q_ev_title,
        plugin="shell",
        category="general",
        enabled=True,
        max_children=1,
        queue=True,
        params={"script": "sleep 5"},
    )
    qj1 = api.ok("run_event", {"id": q_ev_id})["ids"][0]
    qj2 = api.ok("run_event", {"id": q_ev_id})["ids"][0]
    wait_active(api, qj1, timeout=10.0)
    by_title = api.ok("get_event", {"title": q_ev_title})
    assert as_int(by_title.get("queue"), "get_event by title queue") >= 1, (
        f"get_event by title omitted queue count: {by_title!r}")
    assert "cursor_ts" in by_title and "cursor_time" in by_title, (
        f"get_event missing cursor fields: {by_title!r}")
    api.ok("flush_queue", {"id": q_ev_id})
    api.ok("abort_job", {"id": qj1})
    wait_job(api, qj1, timeout=10.0)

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

    # Memory limit must count child processes in the job's process group (not just /bin/sh).
    mem_eid = create_event(
        api,
        title="E2E Group Memory Limit",
        plugin="shell",
        category="general",
        enabled=True,
        memory_limit=30 * 1024 * 1024,
        memory_sustain=0,
        params={
            "script": (
                "python3 -c \"import time; x = bytearray(60 * 1024 * 1024); time.sleep(10)\"\n"
                "echo should-not-finish\n"
            )
        },
    )
    mem_jid = api.ok("run_event", {"id": mem_eid})["ids"][0]
    mem_job = wait_job(api, mem_jid, timeout=10.0)
    assert str(mem_job.get("status", "")).lower() == "aborted", (
        f"group memory limit did not abort job: {mem_job!r}")
    assert "memory" in str(mem_job.get("description", "")).lower(), (
        f"expected memory limit description: {mem_job!r}")

    # Log-size limit must work even when the log contains non-UTF-8 bytes.
    binlog_eid = create_event(
        api,
        title="E2E Binary Log Limit",
        plugin="shell",
        category="general",
        enabled=True,
        log_max_size=100,
        params={
            "script": (
                "printf '\\377\\376'\n"
                "python3 -c \"import sys, time; sys.stdout.write('A' * 500); sys.stdout.flush(); time.sleep(5)\"\n"
            )
        },
    )
    binlog_jid = api.ok("run_event", {"id": binlog_eid})["ids"][0]
    binlog_job = wait_job(api, binlog_jid, timeout=10.0)
    assert str(binlog_job.get("status", "")).lower() == "aborted", (
        f"binary log did not enforce log_max_size: {binlog_job!r}")
    assert as_int(binlog_job.get("log_file_size"), "log_file_size") > 100, (
        f"expected non-zero log_file_size > 100: {binlog_job!r}")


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

    # Two concurrent active jobs: earlier short job must finish while later long job runs,
    # and update_job/update_jobs must accept an active job id.
    fast_eid = create_event(
        api,
        title="E2E Concurrent Fast",
        plugin="shell",
        category="general",
        enabled=True,
        params={"script": "sleep 0.4\necho fast-done"},
    )
    slow_eid = create_event(
        api,
        title="E2E Concurrent Slow",
        plugin="shell",
        category="general",
        enabled=True,
        params={"script": "sleep 10"},
    )
    fast_jid = api.ok("run_event", {"id": fast_eid})["ids"][0]
    wait_active(api, fast_jid, timeout=10.0)
    slow_jid = api.ok("run_event", {"id": slow_eid})["ids"][0]
    wait_active(api, slow_jid, timeout=10.0)
    api.ok("update_job", {"id": slow_jid, "timeout": 30, "retries": 0})
    upd_many = api.ok("update_jobs", {"id": slow_jid, "updates": {"timeout": 25}})
    assert as_int(upd_many.get("count"), "update_jobs count") == 1, f"update_jobs: {upd_many!r}"
    fast_done = wait_job(api, fast_jid, timeout=5.0)
    assert job_code(fast_done) == 0 and str(fast_done.get("status", "")).lower() == "complete", (
        f"concurrent fast job starved by slow job: {fast_done!r}")
    slow_still = get_job(api, slow_jid)
    assert str(slow_still.get("status", "")).lower() == "active", (
        f"slow job should still be active: {slow_still!r}")
    api.ok("abort_job", {"id": slow_jid})
    wait_job(api, slow_jid, timeout=10.0)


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

    # Empty [header:] suffix must not crash the daemon.
    bad_hook_eid = create_event(
        api,
        title="E2E Malformed Webhook Header",
        plugin="shell",
        category="general",
        enabled=True,
        web_hook="http://127.0.0.1:1/unreachable [header:]",
        params={"script": "echo ok"},
    )
    bh_jid = api.ok("run_event", {"id": bad_hook_eid})["ids"][0]
    bh_job = wait_job(api, bh_jid, timeout=15.0)
    assert job_code(bh_job) == 0, f"malformed webhook job failed: {bh_job!r}"
    api.ok("status")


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

    custom_base = f"http://127.0.0.1:{ctx.port}/custom-base"
    api.ok("update_settings", {"base_app_url": custom_base})
    api.ok("update_master_state", {"enabled": 0})

    ctx.daemon.stop(graceful=True, timeout=10.0)
    ctx.daemon.start(timeout=20.0)
    api2 = ApiClient(ctx.port, ctx.admin_key, verbose=api.verbose)

    st = api2.ok("status", auth="none")
    assert is_success_code(st.get("code"))

    persisted_settings = api2.ok("get_settings").get("settings")
    assert isinstance(persisted_settings, dict) \
        and persisted_settings.get("base_app_url") == custom_base, (
            f"settings did not persist across restart: {persisted_settings!r}")
    persisted_master = api2.ok("get_master_state").get("state")
    assert isinstance(persisted_master, dict) \
        and flag(persisted_master.get("enabled")) is False, (
            f"master state did not persist across restart: {persisted_master!r}")
    api2.ok("update_settings", {"base_app_url": ""})
    reset_base = api2.ok("get_settings").get("settings", {}).get("base_app_url")
    assert reset_base == f"http://127.0.0.1:{ctx.port}", (
        f"clearing base_app_url should derive from the port: {reset_base!r}")
    api2.ok("update_master_state", {"enabled": 1})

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


@scenario("MCP 2026-07-28: protocol, auth, tools, jobs and logs")
def scenario_mcp(api, ctx):
    port = ctx.port
    admin = ctx.admin_key
    proto = "2026-07-28"
    version_key = "io.modelcontextprotocol/protocolVersion"
    caps_key = "io.modelcontextprotocol/clientCapabilities"
    info_key = "io.modelcontextprotocol/clientInfo"
    server_info_key = "io.modelcontextprotocol/serverInfo"
    expected_server_info = {"name": "skcheduler", "version": "0.1.3"}

    def modern(method, params=None, version=proto):
        p = dict(params or {})
        p["_meta"] = {
            version_key: version,
            caps_key: {},
            info_key: {"name": "sk-e2e", "version": "1.0"},
        }
        return {"jsonrpc": "2.0", "id": 1, "method": method, "params": p}

    def mcp_http(method, payload=None, key=admin, auth="bearer",
                 extra_headers=None, origin=None, drop=(), path="/mcp",
                 timeout=20.0):
        headers = {}
        if key is not None:
            if auth == "bearer":
                headers["Authorization"] = f"Bearer {key}"
            elif auth == "x-api-key":
                headers["X-API-Key"] = key
            else:
                raise ValueError(f"unknown MCP auth mode: {auth}")
        if origin is not None:
            headers["Origin"] = origin
        body = None
        if payload is not None:
            body = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"
            headers["Accept"] = "application/json, text/event-stream"
            p = payload.get("params") if isinstance(payload, dict) else None
            if isinstance(p, dict) and isinstance(p.get("_meta"), dict):
                pv = p["_meta"].get(version_key)
                if isinstance(pv, str):
                    headers["MCP-Protocol-Version"] = pv
            if isinstance(payload, dict) and isinstance(payload.get("method"),
                                                        str):
                headers["Mcp-Method"] = payload["method"]
                if (payload["method"] == "tools/call"
                        and isinstance(p, dict)
                        and isinstance(p.get("name"), str)):
                    headers["Mcp-Name"] = p["name"]
        if extra_headers:
            headers.update(extra_headers)
        for name in drop:
            for existing in list(headers):
                if existing.lower() == name.lower():
                    del headers[existing]
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
        try:
            conn.request(method, path, body=body, headers=headers)
            resp = conn.getresponse()
            status = resp.status
            resp_headers = {k.lower(): v for k, v in resp.getheaders()}
            raw = resp.read()
        except Exception as exc:
            raise AssertionError(
                f"MCP {method} {path} failed: {exc}") from exc
        finally:
            conn.close()
        text = raw.decode("utf-8", "replace")
        parsed = None
        if text.strip():
            try:
                parsed = json.loads(text)
            except Exception:
                parsed = text
        return status, resp_headers, parsed

    def expect_rpc_error(label, payload, expected_code, status=400,
                         check_id=True, **kw):
        st, _, parsed = mcp_http("POST", payload, **kw)
        assert st == status, (
            f"{label}: expected HTTP {status}, got {st}: {parsed!r}"[:1200])
        assert isinstance(parsed, dict), (
            f"{label}: expected JSON-RPC error object, got {parsed!r}"
            [:1200])
        assert parsed.get("jsonrpc") == "2.0", (
            f"{label}: missing jsonrpc 2.0: {parsed!r}"[:1200])
        err = parsed.get("error")
        assert isinstance(err, dict), (
            f"{label}: missing error object: {parsed!r}"[:1200])
        assert as_int(err.get("code"), f"{label} error code") == expected_code, (
            f"{label}: expected error code {expected_code}, got {parsed!r}"
            [:1200])
        if check_id:
            assert parsed.get("id") == payload.get("id"), (
                f"{label}: error id {parsed.get('id')!r} != request id "
                f"{payload.get('id')!r}: {parsed!r}"[:1200])
        msg = err.get("message")
        assert isinstance(msg, str) and msg.strip(), (
            f"{label}: error message missing: {parsed!r}"[:1200])
        return err

    def rpc(payload, **kw):
        st, _, parsed = mcp_http("POST", payload, **kw)
        method = payload.get("method") if isinstance(payload, dict) else "?"
        assert st == 200, (
            f"MCP {method}: expected HTTP 200, got {st}: {parsed!r}"[:1200])
        assert isinstance(parsed, dict), (
            f"MCP {method}: expected JSON object, got {parsed!r}"[:1200])
        assert parsed.get("jsonrpc") == "2.0", (
            f"MCP {method}: missing jsonrpc 2.0: {parsed!r}"[:1200])
        assert parsed.get("error") is None, (
            f"MCP {method}: unexpected JSON-RPC error: {parsed!r}"[:1200])
        result = parsed.get("result")
        assert isinstance(result, dict), (
            f"MCP {method}: missing result object: {parsed!r}"[:1200])
        assert result.get("resultType") == "complete", (
            f"MCP {method}: resultType != complete: {result!r}"[:1200])
        smeta = result.get("_meta")
        assert isinstance(smeta, dict), (
            f"MCP {method}: missing result._meta: {result!r}"[:1200])
        assert smeta.get(server_info_key) == expected_server_info, (
            f"MCP {method}: bad serverInfo meta: {smeta!r}"[:1200])
        return result

    def call_tool(name, arguments, **kw):
        payload = modern("tools/call", {"name": name, "arguments": arguments})
        result = rpc(payload, **kw)
        content = result.get("content")
        assert isinstance(content, list) and content, (
            f"tools/call {name}: missing content array: {result!r}"[:1200])
        structured = result.get("structuredContent")
        assert isinstance(structured, dict), (
            f"tools/call {name}: missing structuredContent: {result!r}"
            [:1200])
        text_obj = None
        for item in content:
            if not isinstance(item, dict) or item.get("type") != "text":
                continue
            text = item.get("text")
            if not isinstance(text, str):
                continue
            try:
                parsed_text = json.loads(text)
            except Exception:
                continue
            if isinstance(parsed_text, dict):
                text_obj = parsed_text
                break
        assert isinstance(text_obj, dict), (
            f"tools/call {name}: content missing text JSON: {result!r}"
            [:1200])
        assert text_obj == structured, (
            f"tools/call {name}: text JSON differs from structuredContent: "
            f"{text_obj!r} vs {structured!r}"[:1200])
        return result

    def ok_tool(name, arguments, **kw):
        result = call_tool(name, arguments, **kw)
        assert result.get("isError") is not True, (
            f"tools/call {name}: unexpected isError result: {result!r}"
            [:1200])
        sc = result["structuredContent"]
        assert as_int(sc.get("code"), f"{name}.code") == 0, (
            f"tools/call {name}: expected code 0, got {sc!r}"[:1200])
        return sc

    def err_tool(name, arguments, **kw):
        result = call_tool(name, arguments, **kw)
        assert result.get("isError") is True, (
            f"tools/call {name}: expected isError true, got {result!r}"
            [:1200])
        sc = result["structuredContent"]
        code = sc.get("code")
        assert isinstance(code, str) and code.strip(), (
            f"tools/call {name}: error result missing code: {sc!r}"[:1200])
        desc = sc.get("description")
        assert isinstance(desc, str) and desc.strip(), (
            f"tools/call {name}: error result missing description: {sc!r}"
            [:1200])
        return sc

    # 1. Transport, auth, method and Origin checks.
    discover = modern("server/discover")
    st, _, parsed = mcp_http("POST", discover, key=None)
    assert st == 401, f"MCP without key expected 401, got {st}: {parsed!r}"
    wrong_key = "0" * 32 if admin != "0" * 32 else "f" * 32
    st, _, parsed = mcp_http("POST", discover, key=wrong_key)
    assert st == 401, f"MCP wrong key expected 401, got {st}: {parsed!r}"
    st, _, parsed = mcp_http(
        "POST", discover, key=None,
        path="/mcp?api_key=" + urllib.parse.quote(admin))
    assert st == 401, f"MCP query key expected 401, got {st}: {parsed!r}"
    rpc(discover, auth="x-api-key")
    for verb in ("GET", "DELETE"):
        st, rh, parsed = mcp_http(verb, None)
        assert st == 405 and "POST" in rh.get("allow", ""), (
            f"MCP {verb} expected 405 Allow: POST, got {st} {rh}: {parsed!r}")
    st, _, parsed = mcp_http("POST", discover, origin="https://evil.example")
    assert st == 403, f"MCP evil Origin expected 403, got {st}: {parsed!r}"
    rpc(discover, origin="http://localhost:9999")
    expect_rpc_error("missing Content-Type", discover, -32600, status=415,
                     check_id=False, drop=("Content-Type",))
    expect_rpc_error("wrong Content-Type", discover, -32600, status=415,
                     check_id=False,
                     extra_headers={"Content-Type": "text/plain"})
    expect_rpc_error("unacceptable Accept", discover, -32600, status=406,
                     check_id=False,
                     extra_headers={"Accept": "text/event-stream"})

    runtime_path = ctx.daemon.data_dir / "runtime.json"
    assert runtime_path.is_file(), "daemon did not write runtime.json"
    runtime_info = json.loads(runtime_path.read_text(encoding="utf-8"))
    assert runtime_info.get("mcp_url") == f"http://127.0.0.1:{port}/mcp", (
        f"runtime.json mcp_url: {runtime_info!r}")
    assert runtime_info.get("api_url") == f"http://127.0.0.1:{port}", (
        f"runtime.json api_url: {runtime_info!r}")
    assert runtime_info.get("protocol_version") == proto, (
        f"runtime.json protocol_version: {runtime_info!r}")
    assert runtime_info.get("port") == port, (
        f"runtime.json port: {runtime_info!r}")
    assert not any("key" in str(k).lower() for k in runtime_info), (
        f"runtime.json must not contain a key: {runtime_info!r}")

    # 2. Strict modern protocol headers, _meta, version and method checks.
    expect_rpc_error("tools/list missing Mcp-Method", modern("tools/list"),
                     -32020, drop=("Mcp-Method",))
    expect_rpc_error("tools/list mismatched Mcp-Method", modern("tools/list"),
                     -32020, extra_headers={"Mcp-Method": "server/discover"})
    expect_rpc_error("discover missing protocol header", discover, -32020,
                     drop=("MCP-Protocol-Version",))
    expect_rpc_error("discover mismatched protocol header", discover, -32020,
                     extra_headers={"MCP-Protocol-Version": "2026-07-27"})
    tool_call = modern("tools/call", {
        "name": "list_schedules", "arguments": {"limit": 1},
    })
    expect_rpc_error("tools/call missing Mcp-Name", tool_call, -32020,
                     drop=("Mcp-Name",))
    expect_rpc_error("tools/call mismatched Mcp-Name", tool_call, -32020,
                     extra_headers={"Mcp-Name": "get_schedule"})

    no_meta = modern("tools/list")
    del no_meta["params"]["_meta"]
    expect_rpc_error(
        "tools/list missing _meta", no_meta, -32602,
        extra_headers={"MCP-Protocol-Version": proto,
                       "Mcp-Method": "tools/list"})
    no_caps = modern("tools/list")
    del no_caps["params"]["_meta"][caps_key]
    expect_rpc_error("tools/list missing clientCapabilities", no_caps, -32602)

    old = modern("server/discover", version="1900-01-01")
    err = expect_rpc_error("unsupported version", old, -32022)
    err_data = err.get("data")
    assert isinstance(err_data, dict), (
        f"unsupported version error missing data: {err!r}")
    supported = err_data.get("supported")
    assert supported == [proto], (
        f"unsupported version error supported list: {err!r}")

    bad_env = modern("tools/list")
    bad_env["jsonrpc"] = "1.0"
    expect_rpc_error("invalid jsonrpc envelope", bad_env, -32600)

    expect_rpc_error("unknown method", modern("does/not/exist"), -32601,
                     status=404)

    # Batches are rejected with a JSON-RPC error (id null: no single request id).
    st, _, parsed = mcp_http("POST", [modern("tools/list")])
    assert st == 400 and isinstance(parsed, dict), (
        f"MCP batch expected 400 JSON error, got {st}: {parsed!r}")
    assert parsed.get("error", {}).get("code") == -32600, (
        f"MCP batch error code: {parsed!r}")

    notif = modern("notifications/initialized")
    notif.pop("id")
    st, _, parsed = mcp_http("POST", notif)
    assert st == 202, (
        f"MCP notification expected HTTP 202, got {st}: {parsed!r}")
    assert parsed is None, (
        f"MCP notification expected empty body, got {parsed!r}")
    bad_notif = modern("notifications/initialized", version="1999-01-01")
    bad_notif.pop("id")
    st, _, parsed = mcp_http("POST", bad_notif)
    assert st == 400 and parsed.get("error", {}).get("code") == -32022, (
        f"MCP unsupported-version notification: {st} {parsed!r}")
    # 2026-07-28 defines no required routing headers for notifications; pkg/mcp/http accepts
    # a well-formed modern notification without Mcp-Method.
    nohdr_notif = modern("notifications/initialized")
    nohdr_notif.pop("id")
    st, _, parsed = mcp_http("POST", nohdr_notif, drop=("Mcp-Method",))
    assert st == 202 and parsed is None, (
        f"MCP notification without Mcp-Method: {st} {parsed!r}")

    # 3. Discovery and deterministic tool catalog.
    disc = rpc(modern("server/discover"))
    supported = disc.get("supportedVersions")
    assert supported == [proto], (
        f"server/discover supportedVersions: {disc!r}")
    caps = disc.get("capabilities")
    assert isinstance(caps, dict) and caps.get("tools") is not None, (
        f"server/discover capabilities.tools missing: {disc!r}")
    si = (disc.get("_meta") or {}).get(server_info_key) if isinstance(
        disc.get("_meta"), dict) else None
    assert (isinstance(si, dict) and si.get("name") == "skcheduler"
            and si.get("version") == "0.1.3"), (
        f"server/discover _meta.serverInfo: {disc!r}")
    instructions = disc.get("instructions")
    assert isinstance(instructions, str) and instructions.strip(), (
        f"server/discover instructions: {disc!r}")

    required_tools = [
        "list_schedules", "get_schedule", "create_schedule",
        "update_schedule", "delete_schedule", "run_schedule",
        "list_jobs", "get_job", "get_job_log", "abort_job",
    ]

    def list_tools(**kw):
        res = rpc(modern("tools/list"), **kw)
        tools = res.get("tools")
        assert isinstance(tools, list), f"tools/list missing tools: {res!r}"
        return tools

    tools1 = list_tools()
    names1 = []
    for tool in tools1:
        assert isinstance(tool, dict), f"tools/list tool not object: {tool!r}"
        name = tool.get("name")
        assert isinstance(name, str) and name, f"tools/list bad name: {tool!r}"
        names1.append(name)
        desc = tool.get("description")
        assert isinstance(desc, str) and desc.strip(), (
            f"tools/list {name}: missing description: {tool!r}")
        schema = tool.get("inputSchema")
        assert isinstance(schema, dict) and schema.get("type") == "object", (
            f"tools/list {name}: inputSchema must be object: {tool!r}")
        assert isinstance(tool.get("annotations"), dict), (
            f"tools/list {name}: missing annotations object: {tool!r}")
    assert names1 == required_tools, (
        f"tools/list must expose exactly the expected tools in order: "
        f"{names1!r}")
    tools2 = list_tools()
    names2 = [t.get("name") for t in tools2 if isinstance(t, dict)]
    assert names2 == names1, (
        f"tools/list order not deterministic: {names1!r} vs {names2!r}")

    # 4. Schedule CRUD, manual run, job/log reads and delete.
    suffix = f"{int(time.time() * 1000):x}{os.getpid() & 0xffff:04x}"
    title = f"MCP task {suffix}"
    script = f"echo MCP_E2E_OK_{suffix}"
    created = ok_tool("create_schedule", {
        "title": title,
        "enabled": True,
        "category": "general",
        "plugin": "shell",
        "params": {"script": script},
        "timing": {"crontab": "0 0 1 1 *"},
        "notes": "created via MCP",
    })
    eid = created.get("id")
    assert isinstance(eid, str) and re.fullmatch(r"[0-9a-f]{8}", eid), (
        f"create_schedule expected 8-hex id, got {created!r}")

    listed = ok_tool("list_schedules", {"limit": 100, "offset": 0})
    rows = listed.get("rows")
    assert isinstance(rows, list), f"list_schedules rows: {listed!r}"
    assert isinstance(listed.get("list"), dict), (
        f"list_schedules missing list: {listed!r}")
    assert any(isinstance(r, dict) and r.get("id") == eid for r in rows), (
        f"create_schedule id {eid} missing from list_schedules")

    got = ok_tool("get_schedule", {"id": eid})
    ev = got.get("event")
    assert isinstance(ev, dict), f"get_schedule missing event: {got!r}"
    assert ev.get("id") == eid, f"get_schedule event id: {ev!r}"
    assert ev.get("title") == title, f"get_schedule title: {ev!r}"
    assert ev.get("notes") == "created via MCP", (
        f"get_schedule notes: {ev!r}")
    ev_params = ev.get("params")
    assert isinstance(ev_params, dict) and ev_params.get("script") == script, (
        f"get_schedule script: {ev!r}")

    missing_event = "ffffffff" if eid != "ffffffff" else "eeeeeeee"
    sc = err_tool("get_schedule", {"id": missing_event})
    assert sc.get("code") == "no_such_event", (
        f"get_schedule missing id expected no_such_event: {sc!r}")

    # Input schema validation happens before dispatch and never reaches the actions.
    for label, tool_name, bad_args, needle in (
        ("numeric id", "get_schedule", {"id": 123}, "must be a string"),
        ("extra field", "get_schedule", {"id": eid, "bogus": 1},
         "Unknown argument"),
        ("huge limit", "list_schedules",
         {"offset": 1, "limit": 18446744073709551615}, "must be at most"),
        ("negative offset", "get_job_log",
         {"id": "j0000000000", "offset": -1}, "must be at least"),
        ("zero log limit", "get_job_log",
         {"id": "j0000000000", "limit": 0}, "must be at least"),
        ("non-object params", "create_schedule",
         {"title": "x", "params": ["echo hi"]}, "must be an object"),
    ):
        sc = err_tool(tool_name, bad_args)
        assert sc.get("code") == "validation" \
            and needle in str(sc.get("description", "")), (
                f"{label} argument validation: {sc!r}")
    # The daemon must still be healthy after rejected huge-limit input.
    rpc(modern("server/discover"))

    updated_title = f"MCP task updated {suffix}"
    updated_script = f"echo MCP_E2E_UPDATED_{suffix} é"
    ok_tool("update_schedule", {
        "id": eid,
        "title": updated_title,
        "notes": "updated via MCP",
        "enabled": False,
    })
    got2 = ok_tool("get_schedule", {"id": eid})
    ev2 = got2.get("event")
    assert isinstance(ev2, dict), f"get_schedule after update: {got2!r}"
    assert ev2.get("title") == updated_title, (
        f"update_schedule title not applied: {ev2!r}")
    assert ev2.get("notes") == "updated via MCP", (
        f"update_schedule notes not applied: {ev2!r}")
    assert flag(ev2.get("enabled")) is False, (
        f"update_schedule enabled false not applied: {ev2!r}")
    ok_tool("update_schedule", {"id": eid, "enabled": True})
    ev3 = ok_tool("get_schedule", {"id": eid}).get("event")
    assert isinstance(ev3, dict) and flag(ev3.get("enabled")) is True, (
        f"update_schedule enabled true not applied: {ev3!r}")
    ok_tool("update_schedule", {
        "id": eid, "params": {"script": updated_script},
    })
    ev4 = ok_tool("get_schedule", {"id": eid}).get("event")
    assert isinstance(ev4, dict), (
        f"get_schedule after params update: {ev4!r}")
    p4 = ev4.get("params")
    assert isinstance(p4, dict) and p4.get("script") == updated_script, (
        f"update_schedule params script not applied: {ev4!r}")

    # 4a. script_path loads a shell script from a local file (create and update).
    file_script_a = write_script(
        ctx.scripts_dir / "mcp_from_file_a.sh",
        f"echo MCP_FILE_A_{suffix}\n")
    file_script_b = write_script(
        ctx.scripts_dir / "mcp_from_file_b.sh",
        f"echo MCP_FILE_B_{suffix}\n")
    file_created = ok_tool("create_schedule", {
        "title": f"MCP file script {suffix}",
        "enabled": False,
        "params": {"custom": "keep-me"},
        "script_path": str(file_script_a),
    })
    file_eid = file_created.get("id")
    assert isinstance(file_eid, str) and re.fullmatch(r"[0-9a-f]{8}",
                                                      file_eid), (
        f"create_schedule script_path id: {file_created!r}")
    f_ev = ok_tool("get_schedule", {"id": file_eid}).get("event")
    assert isinstance(f_ev, dict), f"get_schedule file script: {f_ev!r}"
    f_params = f_ev.get("params")
    assert isinstance(f_params, dict) \
        and f_params.get("script") == f"echo MCP_FILE_A_{suffix}\n" \
        and f_params.get("custom") == "keep-me", (
            f"create_schedule script_path params: {f_ev!r}")
    ok_tool("update_schedule", {
        "id": file_eid, "script_path": str(file_script_b),
    })
    f_ev2 = ok_tool("get_schedule", {"id": file_eid}).get("event")
    assert isinstance(f_ev2, dict), f"get_schedule file updated: {f_ev2!r}"
    f_params2 = f_ev2.get("params")
    assert isinstance(f_params2, dict) \
        and f_params2.get("script") == f"echo MCP_FILE_B_{suffix}\n" \
        and f_params2.get("custom") == "keep-me", (
            f"update_schedule script_path params: {f_ev2!r}")
    f_run = ok_tool("run_schedule", {"id": file_eid})
    f_jid = f_run["ids"][0]
    f_job = poll(
        lambda: (lambda j: j if job_terminal(j) else None)(
            ok_tool("get_job", {"id": f_jid}).get("job", {})),
        15.0, 0.1, f"MCP file script job {f_jid} to finish")
    assert str(f_job.get("status", "")).lower() == "complete", (
        f"MCP file script job status: {f_job!r}")
    f_log = ok_tool("get_job_log", {"id": f_jid}).get("log", "")
    assert isinstance(f_log, str) and f"MCP_FILE_B_{suffix}" in f_log, (
        f"MCP file script job log: {f_log!r}")
    for label, tool_name, bad_args, want_code, needle in (
        ("script_path conflict", "create_schedule",
         {"title": f"file conflict {suffix}",
          "params": {"script": "echo nope"},
          "script_path": str(file_script_a)}, "validation", "not both"),
        ("script_path relative", "create_schedule",
         {"title": f"file relative {suffix}", "script_path": "relative.sh"},
         "validation", "absolute"),
        ("script_path missing", "create_schedule",
         {"title": f"file missing {suffix}",
          "script_path": str(ctx.scripts_dir / "does_not_exist.sh")},
         "script_file", "not found"),
        ("script_path directory", "create_schedule",
         {"title": f"file directory {suffix}",
          "script_path": str(ctx.scripts_dir)},
         "script_file", "directory"),
    ):
        sc = err_tool(tool_name, bad_args)
        assert sc.get("code") == want_code \
            and needle in str(sc.get("description", "")), (
                f"{label}: {sc!r}")
    ok_tool("delete_schedule", {"id": file_eid})

    bad = err_tool("create_schedule", {
        "enabled": True,
        "category": "general",
        "plugin": "shell",
        "params": {"script": "echo missing-title"},
        "timing": {"crontab": "0 0 1 1 *"},
    })
    assert isinstance(bad.get("description"), str) \
        and bad["description"].strip(), (
        f"missing title error description: {bad!r}")

    # The shell script parameter is never overridable per run; the saved script must run.
    run = ok_tool("run_schedule", {
        "id": eid,
        "params": {"script": "echo MCP_SCRIPT_OVERRIDE_SHOULD_NOT_RUN"},
    })
    ids = run.get("ids")
    assert (isinstance(ids, list) and len(ids) == 1
            and isinstance(ids[0], str) and ids[0].startswith("j")), (
        f"run_schedule ids: {run!r}")
    jid = ids[0]

    def mcp_job():
        sc = ok_tool("get_job", {"id": jid})
        job = sc.get("job")
        assert isinstance(job, dict), f"get_job missing job: {sc!r}"
        return job if job_terminal(job) else None

    job = poll(mcp_job, 15.0, 0.1, f"MCP job {jid} to finish")
    assert str(job.get("status", "")).lower() == "complete", (
        f"MCP job status: {job!r}")
    assert as_int(job.get("code"), "MCP job code") == 0, (
        f"MCP job code: {job!r}")
    job_pid = job.get("pid")
    if (isinstance(job_pid, int) and not isinstance(job_pid, bool)
            and job_pid > 0):
        wait_pid_dead(job_pid, timeout=3.0, what="MCP job process")

    log_sc = ok_tool("get_job_log", {"id": jid})
    assert log_sc.get("id") == jid, f"get_job_log id: {log_sc!r}"
    log = log_sc.get("log")
    assert isinstance(log, str), f"get_job_log log: {log_sc!r}"
    marker = f"MCP_E2E_UPDATED_{suffix}"
    assert marker in log, f"MCP job log missing updated marker: {log!r}"
    assert "MCP_SCRIPT_OVERRIDE_SHOULD_NOT_RUN" not in log, (
        f"run_schedule script override was not ignored: {log!r}")
    log_bytes = log.encode("utf-8")
    log_size = as_int(log_sc.get("size"), "get_job_log.size")
    assert log_size == len(log_bytes), (
        f"get_job_log size {log_size} != byte length {len(log_bytes)}")
    assert as_int(log_sc.get("offset"), "get_job_log.offset") == 0, (
        f"get_job_log offset: {log_sc!r}")

    page = ok_tool("get_job_log", {"id": jid, "offset": 2, "limit": 8})
    chunk = page.get("log")
    assert isinstance(chunk, str), f"get_job_log page log: {page!r}"
    assert len(chunk.encode("utf-8")) <= 8, (
        f"get_job_log page exceeded byte limit: {chunk!r}")
    assert chunk == log[2:10], (
        f"get_job_log page mismatch: {chunk!r} vs {log[2:10]!r}")
    assert as_int(page.get("size"), "get_job_log page size") == log_size, (
        f"get_job_log page size changed: {page!r}")
    assert as_int(page.get("offset"), "get_job_log page offset") == 2, (
        f"get_job_log page offset: {page!r}")

    # Small pages over multi-byte text must tile the log exactly, and an offset inside a
    # multi-byte character must snap to a valid boundary instead of crashing the daemon.
    rebuilt = b""
    next_off = 0
    while next_off < log_size:
        pg = ok_tool("get_job_log", {"id": jid, "offset": next_off, "limit": 7})
        piece = pg.get("log")
        assert isinstance(piece, str) and piece, (
            f"get_job_log paging stalled at {next_off}: {pg!r}")
        assert as_int(pg.get("offset"), "paging offset") == next_off, (
            f"get_job_log paging offset drift at {next_off}: {pg!r}")
        piece_bytes = piece.encode("utf-8")
        assert len(piece_bytes) <= 7 or len(piece) == 1, (
            f"get_job_log paging exceeded limit: {piece!r}")
        rebuilt += piece_bytes
        next_off += len(piece_bytes)
    assert rebuilt == log_bytes, (
        f"get_job_log paging did not reconstruct log: {rebuilt!r}")

    e_acute = log_bytes.find("é".encode("utf-8"))
    assert e_acute > 0, f"unicode marker missing from log: {log!r}"
    mid = ok_tool("get_job_log", {
        "id": jid, "offset": e_acute + 1, "limit": 1,
    })
    assert mid.get("log") == "é" and as_int(
        mid.get("offset"), "mid-character offset") == e_acute, (
            f"get_job_log mid-character page: {mid!r}")
    assert as_int(mid.get("size"), "mid-character size") == log_size, (
        f"get_job_log mid-character size: {mid!r}")

    sc = err_tool("get_job_log", {"id": "j0000000000"})
    assert sc.get("code") == "no_such_job", (
        f"get_job_log unknown id expected no_such_job: {sc!r}")

    jobs_sc = ok_tool("list_jobs", {"event_id": eid, "limit": 5})
    jrows = jobs_sc.get("rows")
    assert isinstance(jrows, list), f"list_jobs rows: {jobs_sc!r}"
    assert isinstance(jobs_sc.get("list"), dict), (
        f"list_jobs missing list: {jobs_sc!r}")
    assert any(isinstance(r, dict) and r.get("id") == jid for r in jrows), (
        f"list_jobs(event_id) missing job {jid}: {jobs_sc!r}")

    all_jobs = ok_tool("list_jobs", {"limit": 50})
    all_rows = all_jobs.get("rows")
    assert isinstance(all_rows, list), f"list_jobs rows: {all_jobs!r}"
    assert any(isinstance(r, dict) and r.get("id") == jid for r in all_rows), (
        f"list_jobs missing job {jid} in recent 50")

    ok_tool("delete_schedule", {"id": eid})
    after = ok_tool("list_schedules", {"limit": 100, "offset": 0})
    arows = after.get("rows")
    assert isinstance(arows, list), f"list_schedules after delete: {after!r}"
    assert not any(isinstance(r, dict) and r.get("id") == eid for r in arows), (
        f"deleted schedule {eid} still in list_schedules")
    sc = err_tool("get_schedule", {"id": eid})
    assert sc.get("code") == "no_such_event", (
        f"deleted schedule expected no_such_event: {sc!r}")

    # 4b. abort_job stops an active run.
    abort_sched = ok_tool("create_schedule", {
        "title": f"MCP abortable {suffix}",
        "params": {"script": "sleep 30"},
    })
    abort_eid = abort_sched.get("id")
    assert isinstance(abort_eid, str) and abort_eid, (
        f"abort schedule id: {abort_sched!r}")
    abort_run = ok_tool("run_schedule", {"id": abort_eid})
    abort_jid = abort_run["ids"][0]

    def abort_job_state(want):
        def check():
            j = ok_tool("get_job", {"id": abort_jid}).get("job")
            assert isinstance(j, dict), f"get_job abort job: {j!r}"
            return j if str(j.get("status", "")).lower() == want else None
        return check

    poll(abort_job_state("active"), 10.0, 0.05,
         f"MCP job {abort_jid} to become active")
    ok_tool("abort_job", {"id": abort_jid})
    aborted_job = poll(
        lambda: ok_tool("get_job", {"id": abort_jid}).get("job")
        if str(ok_tool("get_job", {"id": abort_jid}).get("job", {}).get(
            "status", "")).lower() in TERMINAL_STATUSES else None,
        10.0, 0.05, f"MCP job {abort_jid} to abort")
    assert str(aborted_job.get("status", "")).lower() == "aborted", (
        f"abort_job status: {aborted_job!r}")
    abort_pid = aborted_job.get("pid")
    if (isinstance(abort_pid, int) and not isinstance(abort_pid, bool)
            and abort_pid > 0):
        wait_pid_dead(abort_pid, timeout=3.0, what="aborted MCP job process")
    ok_tool("delete_schedule", {"id": abort_eid})

    # 5. Restricted API key over MCP: reads allowed, create denied.
    restricted_key = f"{time.time_ns():032x}"[-32:]
    if restricted_key == admin:
        restricted_key = (
            ("f" if admin[0] != "f" else "0") + restricted_key[1:])
    key_resp = api.ok("create_api_key", {
        "title": f"E2E MCP Restricted {suffix}",
        "key": restricted_key,
        "enabled": True,
        "description": "e2e MCP restricted key",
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
    key_id = key_resp.get("id")
    key_val = key_resp.get("key")
    assert isinstance(key_id, str) and key_id.strip(), (
        f"create_api_key missing id: {key_resp!r}")
    assert isinstance(key_val, str) and key_val.strip(), (
        f"create_api_key missing key: {key_resp!r}")

    temp = ok_tool("create_schedule", {
        "title": f"MCP restricted read {suffix}",
        "enabled": False,
        "category": "general",
        "plugin": "shell",
        "params": {"script": "echo MCP_E2E_RESTRICTED_READ"},
        "timing": {"crontab": "0 0 1 1 *"},
    })
    temp_eid = temp.get("id")
    assert isinstance(temp_eid, str) and re.fullmatch(r"[0-9a-f]{8}",
                                                      temp_eid), (
        f"temp create_schedule id: {temp!r}")
    try:
        rtools = list_tools(key=key_val)
        assert isinstance(rtools, list) and rtools, (
            f"restricted tools/list empty: {rtools!r}")
        rget = ok_tool("get_schedule", {"id": temp_eid}, key=key_val)
        rev = rget.get("event")
        assert isinstance(rev, dict) and rev.get("id") == temp_eid, (
            f"restricted get_schedule: {rget!r}")
        rcreate = err_tool("create_schedule", {
            "title": f"MCP restricted create {suffix}",
            "enabled": False,
            "category": "general",
            "plugin": "shell",
            "params": {"script": "echo MCP_E2E_RESTRICTED_CREATE"},
            "timing": {"crontab": "0 0 1 1 *"},
        }, key=key_val)
        assert (str(rcreate.get("code", "")).lower() == "privilege"
                or "privilege" in str(
                    rcreate.get("description", "")).lower()), (
            f"restricted create_schedule expected privilege error: "
            f"{rcreate!r}")
    finally:
        api.ok("delete_api_key", {"id": key_id})
        try:
            ok_tool("delete_schedule", {"id": temp_eid})
        except Exception:
            pass
    st, _, parsed = mcp_http("POST", modern("tools/list"), key=key_val)
    assert st == 401, (
        f"deleted MCP key expected 401, got {st}: {parsed!r}")


@scenario("MCP Blood client workflow (pkg/mcp/http)")
def scenario_mcp_blood_client(api, ctx):
    binary = REPO_ROOT / "build" / "mcp-check"
    if not binary.is_file():
        raise AssertionError(
            "build/mcp-check is missing; run ./scripts/build-linux.sh or "
            "./scripts/blood-ui.sh build skcheduler.mcpcheck.main -o build/mcp-check")
    url = f"http://127.0.0.1:{ctx.port}/mcp"
    try:
        proc = subprocess.run(
            [str(binary), "--url", url, "--key", ctx.admin_key],
            capture_output=True, text=True, timeout=60.0)
    except subprocess.TimeoutExpired as exc:
        raise AssertionError(f"mcp-check timed out: {exc}") from exc
    if proc.returncode != 0:
        raise AssertionError(
            f"mcp-check exited {proc.returncode}\n"
            f"stdout:\n{proc.stdout[-2000:]}\nstderr:\n{proc.stderr[-2000:]}")
    m = re.search(r"PASS: Blood MCP client check \((\d+) checks\)", proc.stdout)
    assert m is not None, (
        f"mcp-check missing final PASS summary: {proc.stdout[-1500:]!r}")
    assert int(m.group(1)) >= 20, (
        f"mcp-check ran unexpectedly few checks: {m.group(0)!r}")
    assert proc.stderr.strip() == "", (
        f"mcp-check wrote to stderr: {proc.stderr[-1000:]!r}")
    # Daemon is still responsive after the client workflow.
    api.ok("get_master_state")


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
