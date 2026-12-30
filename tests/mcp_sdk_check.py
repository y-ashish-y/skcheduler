#!/usr/bin/env python3
"""Real-client check of skcheduler's MCP endpoint with the official Python SDK.

Starts build/skchedulerd with a temporary data dir and free loopback port, then
connects with mcp==2.4.1 over stateless Streamable HTTP using MCP 2026-07-28
(server/discover, no legacy initialize) and exercises the schedule/job/log tools.

Usage:
  uv tool run --from uv==0.14.0 uv run --python 3.15.3 --with mcp==2.4.1 tests/mcp_sdk_check.py

Exit codes: 0 all checks pass, 1 failure, 2 daemon binary missing/not executable.
"""

import asyncio
import json
import os
import secrets
import signal
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
import uuid
from pathlib import Path

import httpx2
from mcp.client.session import ClientSession
from mcp.client.streamable_http import streamable_http_client

REPO_ROOT = Path(__file__).resolve().parent.parent
DAEMON = REPO_ROOT / "build" / "skchedulerd"
PROTOCOL_VERSION = "2026-07-28"
TERMINAL_STATUSES = {"complete", "failed", "aborted", "launch_failure"}
REQUIRED_TOOLS = {
    "list_schedules",
    "get_schedule",
    "create_schedule",
    "update_schedule",
    "delete_schedule",
    "run_schedule",
    "list_jobs",
    "get_job",
    "get_job_log",
    "abort_job",
}

CHECKS = 0


# ---------------------------------------------------------------------------
# Small assertion/result helpers
# ---------------------------------------------------------------------------

def check(cond, label, detail=""):
    global CHECKS
    if not cond:
        raise AssertionError(f"{label}: {detail}" if detail else label)
    CHECKS += 1
    print(f"PASS  {CHECKS:02d} {label}", flush=True)


def flag(value):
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
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, str):
        try:
            return int(value.strip(), 10)
        except ValueError:
            pass
    raise AssertionError(f"{what}: expected integer, got {value!r}")


def maybe_int(value):
    try:
        return as_int(value)
    except AssertionError:
        return None


def error_message(exc):
    if isinstance(exc, BaseExceptionGroup):
        parts = [error_message(child) for child in exc.exceptions]
        return "; ".join(part for part in parts if part) or str(exc)
    if isinstance(exc, AssertionError):
        return str(exc) or "assertion failed"
    text = str(exc)
    return f"{type(exc).__name__}: {text}" if text else type(exc).__name__


def result_text(result):
    parts = []
    for item in result.content or []:
        text = getattr(item, "text", None)
        if isinstance(text, str):
            parts.append(text)
    return "\n".join(parts)


def describe(result):
    return (
        f"isError={result.is_error!r} "
        f"structuredContent={result.structured_content!r} "
        f"text={result_text(result)[:400]!r}"
    )


def expect_ok(result, label):
    if result.is_error:
        raise AssertionError(f"{label}: unexpected tool error ({describe(result)})")
    structured = result.structured_content
    if not isinstance(structured, dict):
        raise AssertionError(
            f"{label}: missing structuredContent object ({describe(result)})")
    code = structured.get("code")
    if isinstance(code, bool) or code != 0:
        raise AssertionError(
            f"{label}: structuredContent.code is not 0 ({describe(result)})")
    text = result_text(result)
    if not text:
        raise AssertionError(f"{label}: missing text content ({describe(result)})")
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError as exc:
        raise AssertionError(
            f"{label}: content text is not JSON: {text[:200]!r}") from exc
    if not isinstance(parsed, dict):
        raise AssertionError(
            f"{label}: content JSON is not an object: {text[:200]!r}")
    return structured


def error_payload(result):
    candidates = []
    if isinstance(result.structured_content, dict):
        candidates.append(result.structured_content)
    try:
        parsed = json.loads(result_text(result))
        if isinstance(parsed, dict):
            candidates.append(parsed)
    except json.JSONDecodeError:
        pass
    for candidate in candidates:
        if "code" in candidate:
            return candidate
        nested = candidate.get("error")
        if isinstance(nested, dict) and "code" in nested:
            return nested
    return None


def expect_error(result, expected_code, label):
    if result.is_error is not True:
        raise AssertionError(
            f"{label}: expected isError=true ({describe(result)})")
    payload = error_payload(result)
    if payload is None:
        raise AssertionError(
            f"{label}: missing {{code, description}} error object ({describe(result)})")
    code = payload.get("code")
    if code != expected_code:
        raise AssertionError(
            f"{label}: expected error code {expected_code!r}, got {code!r} "
            f"({describe(result)})")
    description = payload.get("description")
    if not isinstance(description, str) or not description:
        raise AssertionError(
            f"{label}: error missing description ({describe(result)})")
    text = result_text(result)
    if not text:
        raise AssertionError(f"{label}: error missing text content ({describe(result)})")
    if expected_code not in text and description not in text:
        raise AssertionError(
            f"{label}: error text lacks code/description ({describe(result)})")
    return payload


def check_error(result, expected_code, label):
    payload = expect_error(result, expected_code, label)
    check(True, f"{label} (code={payload.get('code')!r})")


# ---------------------------------------------------------------------------
# Daemon process helpers (standalone copy of the e2e.py pattern)
# ---------------------------------------------------------------------------

def pick_free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def tail(path, max_bytes=4000):
    try:
        data = Path(path).read_bytes()
    except FileNotFoundError:
        return ""
    if len(data) > max_bytes:
        data = data[-max_bytes:]
    return data.decode("utf-8", "replace")


def wait_ready(proc, port, out_path, err_path, timeout=20.0):
    deadline = time.monotonic() + timeout
    last = None
    url = f"http://127.0.0.1:{port}/api/app/status/v1"
    while time.monotonic() < deadline:
        rc = proc.poll()
        if rc is not None:
            logs = "\n".join(
                f"--- daemon {name} (tail) ---\n{text.strip()}"
                for name, path in (("stdout", out_path), ("stderr", err_path))
                if (text := tail(path)).strip()
            )
            raise RuntimeError(f"daemon exited early with code {rc}\n{logs}")
        try:
            with urllib.request.urlopen(url, timeout=1.0) as resp:
                raw = resp.read()
                if resp.getcode() == 200:
                    data = json.loads(raw.decode("utf-8", "replace"))
                    if isinstance(data, dict) and data.get("code") == 0:
                        return
        except Exception as exc:
            last = exc
        time.sleep(0.05)
    raise RuntimeError(
        f"daemon did not become ready within {timeout:g}s "
        f"(last error: {last})")


def stop_daemon(proc, out_f, err_f):
    try:
        if proc is not None:
            pgid = proc.pid
            if proc.poll() is None:
                try:
                    proc.terminate()
                except ProcessLookupError:
                    pass
                try:
                    proc.wait(timeout=10.0)
                except subprocess.TimeoutExpired:
                    try:
                        os.killpg(pgid, signal.SIGKILL)
                    except (ProcessLookupError, PermissionError):
                        pass
                    try:
                        proc.wait(timeout=5.0)
                    except subprocess.TimeoutExpired:
                        pass
            # Clean up any orphaned job children left in the daemon's group.
            try:
                os.killpg(pgid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
    finally:
        for handle in (out_f, err_f):
            if handle is not None:
                try:
                    handle.close()
                except Exception:
                    pass


# ---------------------------------------------------------------------------
# MCP checks
# ---------------------------------------------------------------------------

async def run_checks(port, admin_key):
    url = f"http://127.0.0.1:{port}/mcp"
    unique = uuid.uuid4().hex[:8]
    title = f"SDK MCP check {unique}"
    script = f"echo SDK_MCP_OK_{unique}"

    async with httpx2.AsyncClient(
        headers={"Authorization": f"Bearer {admin_key}"},
        timeout=httpx2.Timeout(30.0),
        trust_env=False,
    ) as http:
        async with streamable_http_client(url, http_client=http) as (
            read_stream,
            write_stream,
        ):
            async with ClientSession(read_stream, write_stream) as session:
                discover = await session.discover()
                version = session.protocol_version
                print(f"protocol version: {version}", flush=True)
                check(
                    version == PROTOCOL_VERSION,
                    f"negotiated protocol is {PROTOCOL_VERSION}",
                    f"got {version!r} (supported={discover.supported_versions!r})",
                )
                check(
                    PROTOCOL_VERSION in discover.supported_versions,
                    f"discover advertises {PROTOCOL_VERSION}",
                    f"supported={discover.supported_versions!r}",
                )
                check(
                    session.initialize_result is None
                    and session.discover_result is not None,
                    "modern discovery used without legacy initialize",
                )
                capabilities = discover.capabilities
                check(
                    capabilities is not None and capabilities.tools is not None,
                    "discover reports tools capability",
                    f"capabilities={capabilities!r}",
                )
                server_info = session.server_info
                check(
                    server_info is not None and server_info.name == "skcheduler",
                    "serverInfo name is skcheduler",
                    f"serverInfo={server_info!r}",
                )

                listing = await session.list_tools()
                tools = {tool.name: tool for tool in listing.tools}
                missing = sorted(REQUIRED_TOOLS - tools.keys())
                extra = sorted(tools.keys() - REQUIRED_TOOLS)
                check(
                    len(listing.tools) == len(REQUIRED_TOOLS)
                    and not missing
                    and not extra,
                    "list_tools returns exactly the 10 expected tools",
                    f"missing={missing} extra={extra}",
                )
                bad_schemas = sorted(
                    name
                    for name, tool in tools.items()
                    if not isinstance(tool.input_schema, dict)
                )
                check(
                    not bad_schemas,
                    "every tool has an inputSchema object",
                    f"bad={bad_schemas}",
                )

                invalid = await session.call_tool("get_schedule", {"id": 123})
                check(
                    invalid.is_error is True
                    and isinstance(invalid.structured_content, dict)
                    and invalid.structured_content.get("code") == "validation"
                    and "must be a string" in str(
                        invalid.structured_content.get("description", "")
                    ),
                    "invalid tool arguments return an isError validation result",
                    f"result={invalid!r}",
                )

                created = expect_ok(
                    await session.call_tool(
                        "create_schedule",
                        {
                            "title": title,
                            "params": {"script": script},
                            "timing": {"crontab": "0 0 1 1 *"},
                            "enabled": True,
                            "notes": "created by mcp sdk check",
                        },
                    ),
                    "create_schedule",
                )
                event_id = created.get("id")
                check(
                    isinstance(event_id, str) and bool(event_id),
                    "create_schedule returns an event id",
                    f"result={created!r}",
                )

                listed = expect_ok(
                    await session.call_tool(
                        "list_schedules", {"limit": 50, "offset": 0}
                    ),
                    "list_schedules",
                )
                rows = listed.get("rows")
                check(
                    isinstance(rows, list)
                    and any(
                        isinstance(row, dict) and row.get("id") == event_id
                        for row in rows
                    ),
                    "list_schedules contains the new schedule",
                    f"result={listed!r}",
                )
                check(
                    isinstance(listed.get("list"), dict),
                    "list_schedules returns list metadata",
                    f"result={listed!r}",
                )

                got = expect_ok(
                    await session.call_tool("get_schedule", {"id": event_id}),
                    "get_schedule",
                )
                event = got.get("event")
                check(
                    isinstance(event, dict) and event.get("id") == event_id,
                    "get_schedule returns the event",
                    f"result={got!r}",
                )
                check(
                    event.get("title") == title
                    and isinstance(event.get("params"), dict)
                    and event["params"].get("script") == script,
                    "get_schedule has title and params.script",
                    f"event={event!r}",
                )

                updated_title = f"{title} updated"
                updated_notes = "updated by mcp sdk check"
                expect_ok(
                    await session.call_tool(
                        "update_schedule",
                        {
                            "id": event_id,
                            "title": updated_title,
                            "notes": updated_notes,
                            "enabled": False,
                        },
                    ),
                    "update_schedule",
                )
                got = expect_ok(
                    await session.call_tool("get_schedule", {"id": event_id}),
                    "get_schedule after update",
                )
                event = got.get("event")
                check(
                    isinstance(event, dict)
                    and event.get("title") == updated_title
                    and event.get("notes") == updated_notes
                    and not flag(event.get("enabled"))
                    and isinstance(event.get("params"), dict)
                    and event["params"].get("script") == script,
                    "update_schedule changes title/notes/enabled and keeps params",
                    f"event={event!r}",
                )

                expect_ok(
                    await session.call_tool(
                        "update_schedule", {"id": event_id, "enabled": True}
                    ),
                    "update_schedule re-enable",
                )
                got = expect_ok(
                    await session.call_tool("get_schedule", {"id": event_id}),
                    "get_schedule after re-enable",
                )
                event = got.get("event")
                check(
                    isinstance(event, dict) and flag(event.get("enabled")),
                    "schedule is re-enabled",
                    f"event={event!r}",
                )

                run = expect_ok(
                    await session.call_tool("run_schedule", {"id": event_id}),
                    "run_schedule",
                )
                ids = run.get("ids")
                check(
                    isinstance(ids, list)
                    and bool(ids)
                    and isinstance(ids[0], str)
                    and bool(ids[0]),
                    "run_schedule returns a job id",
                    f"result={run!r}",
                )
                job_id = ids[0]

                deadline = time.monotonic() + 15.0
                job = None
                while True:
                    got_job = expect_ok(
                        await session.call_tool("get_job", {"id": job_id}),
                        "get_job",
                    )
                    job = got_job.get("job")
                    if not isinstance(job, dict):
                        raise AssertionError(
                            f"get_job missing job object: {got_job!r}")
                    status = str(job.get("status", "")).lower()
                    if status in TERMINAL_STATUSES:
                        break
                    if time.monotonic() >= deadline:
                        raise AssertionError(
                            f"job {job_id} did not reach a terminal status within "
                            f"15s (status={status!r}, job={job!r})")
                    await asyncio.sleep(0.1)

                status = str(job.get("status", "")).lower()
                description = str(job.get("description", ""))
                check(
                    status == "complete",
                    "run_schedule job reaches complete",
                    f"job={job!r}",
                )
                check(
                    maybe_int(job.get("code")) == 0
                    or description.lower() == "success",
                    "completed job reports success (code 0)",
                    f"job={job!r}",
                )

                full = expect_ok(
                    await session.call_tool("get_job_log", {"id": job_id}),
                    "get_job_log",
                )
                full_log = full.get("log")
                full_size = full.get("size")
                check(
                    full.get("id") == job_id,
                    "get_job_log returns the requested job id",
                    f"result={full!r}",
                )
                check(
                    isinstance(full_log, str)
                    and f"SDK_MCP_OK_{unique}" in full_log,
                    "job log contains the script output",
                    f"result={full!r}",
                )
                check(
                    (maybe_int(full_size) or 0) > 0,
                    "get_job_log reports positive size",
                    f"result={full!r}",
                )

                paged = expect_ok(
                    await session.call_tool(
                        "get_job_log", {"id": job_id, "offset": 0, "limit": 10}
                    ),
                    "get_job_log paged",
                )
                paged_log = paged.get("log")
                check(
                    isinstance(paged_log, str)
                    and len(paged_log) <= 10
                    and isinstance(full_log, str)
                    and full_log.startswith(paged_log)
                    and maybe_int(paged.get("size")) == maybe_int(full_size),
                    "get_job_log paging honors limit/offset and keeps size",
                    f"paged={paged!r}",
                )

                jobs = expect_ok(
                    await session.call_tool(
                        "list_jobs", {"event_id": event_id}
                    ),
                    "list_jobs",
                )
                job_rows = jobs.get("rows")
                check(
                    isinstance(job_rows, list)
                    and any(
                        isinstance(row, dict) and row.get("id") == job_id
                        for row in job_rows
                    ),
                    "list_jobs filters by event_id and includes the job",
                    f"result={jobs!r}",
                )
                check(
                    isinstance(jobs.get("list"), dict),
                    "list_jobs returns list metadata",
                    f"result={jobs!r}",
                )

                got_job = expect_ok(
                    await session.call_tool("get_job", {"id": job_id}),
                    "get_job after log",
                )
                check(
                    isinstance(got_job.get("job"), dict)
                    and got_job["job"].get("id") == job_id,
                    "get_job still returns the completed job",
                    f"result={got_job!r}",
                )

                missing_log = await session.call_tool(
                    "get_job_log", {"id": "jdoesnotexist"}
                )
                check_error(
                    missing_log,
                    "no_such_job",
                    "get_job_log unknown job is a tool error",
                )

                expect_ok(
                    await session.call_tool(
                        "delete_schedule", {"id": event_id}
                    ),
                    "delete_schedule",
                )
                gone = await session.call_tool(
                    "get_schedule", {"id": event_id}
                )
                check_error(
                    gone,
                    "no_such_event",
                    "get_schedule after delete is a tool error",
                )

                listed = expect_ok(
                    await session.call_tool(
                        "list_schedules", {"limit": 50, "offset": 0}
                    ),
                    "list_schedules after delete",
                )
                rows = listed.get("rows")
                check(
                    isinstance(rows, list)
                    and all(
                        not (
                            isinstance(row, dict)
                            and row.get("id") == event_id
                        )
                        for row in rows
                    ),
                    "deleted schedule is absent from list_schedules",
                    f"result={listed!r}",
                )


def main():
    if not DAEMON.is_file():
        print(f"FAIL: daemon binary not found: {DAEMON}", file=sys.stderr)
        return 2
    if not os.access(DAEMON, os.X_OK):
        print(f"FAIL: daemon binary is not executable: {DAEMON}", file=sys.stderr)
        return 2

    try:
        with tempfile.TemporaryDirectory(prefix="skcheduler-mcp-") as tmp:
            tmp_path = Path(tmp)
            data_dir = tmp_path / "data"
            log_dir = tmp_path / "logs"
            out_path = log_dir / "daemon.out"
            err_path = log_dir / "daemon.err"
            port = pick_free_port()
            admin_key = secrets.token_hex(16)
            print(f"daemon: {DAEMON} port={port} data_dir={data_dir}", flush=True)

            proc = None
            out_f = None
            err_f = None
            try:
                log_dir.mkdir(parents=True, exist_ok=True)
                out_f = open(out_path, "wb", buffering=0)
                err_f = open(err_path, "wb", buffering=0)
                cmd = [
                    str(DAEMON),
                    "serve",
                    "--data-dir",
                    str(data_dir),
                    "--port",
                    str(port),
                    "--admin-key",
                    admin_key,
                ]
                proc = subprocess.Popen(
                    cmd,
                    stdin=subprocess.DEVNULL,
                    stdout=out_f,
                    stderr=err_f,
                    start_new_session=True,
                    cwd=str(REPO_ROOT),
                )
                wait_ready(proc, port, out_path, err_path, timeout=20.0)
                asyncio.run(run_checks(port, admin_key))
            except BaseException:
                for name, path in (("stdout", out_path), ("stderr", err_path)):
                    text = tail(path).strip()
                    if text:
                        print(
                            f"--- daemon {name} (tail) ---\n{text}",
                            file=sys.stderr,
                        )
                raise
            finally:
                stop_daemon(proc, out_f, err_f)
    except Exception as exc:
        print(f"FAIL: SDK MCP check: {error_message(exc)}", file=sys.stderr)
        return 1

    print(f"PASS: SDK MCP check ({CHECKS} checks)", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
