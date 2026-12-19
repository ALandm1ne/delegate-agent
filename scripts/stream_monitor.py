"""Live worker snapshots, recent runs and lossless NDJSON pipe capture."""
from __future__ import annotations

from contextlib import suppress
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any


MAX_PARSE_LINE_BYTES = 2 * 1024 * 1024
READER_JOIN_SECONDS = 3.0


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def atomic_json(path: Path, data: Any) -> None:
    handle = tempfile.NamedTemporaryFile(dir=path.parent, suffix=".tmp", delete=False)
    tmp = Path(handle.name)
    try:
        with handle:
            handle.write((json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
        for attempt in range(5):
            try:
                os.replace(tmp, path)
                return
            except PermissionError:
                if attempt == 4:
                    raise
                time.sleep(0.01 * (attempt + 1))
    finally:
        with suppress(OSError):
            tmp.unlink(missing_ok=True)


def registry_path() -> Path:
    return Path(os.environ.get("DELEGATE_AGENT_STATE_DIR") or tempfile.gettempdir()) / "delegate-agent-runs.json"


def recent_runs() -> list[dict]:
    try:
        rows = json.loads(registry_path().read_text(encoding="utf-8"))
        if isinstance(rows, list):
            return [r for r in rows if isinstance(r, dict) and isinstance(r.get("run_id"), str) and r["run_id"].strip()]
    except (OSError, ValueError, RecursionError):
        pass
    return []


def register(snapshot: dict) -> None:
    """Serialize read-modify-replace across processes. Closing releases the OS lock."""
    fields = ("run_id", "backend", "action", "cwd", "pid", "state", "started_at", "updated_at", "session_id")
    row = {key: snapshot.get(key) for key in fields}
    row.update({key: snapshot["artifacts"].get(key) for key in ("status_file", "scratch_dir", "receipt")})
    try:
        path = registry_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.with_suffix(".lock").open("a+b") as lock:
            for attempt in range(20):
                try:
                    if os.name == "nt":
                        import msvcrt
                        lock.seek(0)
                        msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
                    else:
                        import fcntl
                        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except OSError:
                    if attempt == 19:
                        return
                    time.sleep(0.01)
            rows = [r for r in recent_runs() if r["run_id"] != row["run_id"]]
            atomic_json(path, [row, *rows[:29]])
    except (OSError, ValueError, RecursionError):
        pass  # A missing or read-only registry must never stop a worker.


def alive(pid: int | None) -> bool:
    if type(pid) is not int or not 0 < pid <= 0xFFFFFFFF:
        return False
    try:
        if os.name == "nt":
            import ctypes
            from ctypes import wintypes
            kernel = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel.OpenProcess.restype = wintypes.HANDLE
            handle = kernel.OpenProcess(0x1000, False, pid)
            if not handle:
                return ctypes.get_last_error() == 5  # Access denied
            try:
                code = wintypes.DWORD()
                return bool(kernel.GetExitCodeProcess(wintypes.HANDLE(handle), ctypes.byref(code)) and code.value == 259)
            finally:
                kernel.CloseHandle(wintypes.HANDLE(handle))
        os.kill(pid, 0)
        return True
    except PermissionError:
        return True
    except (OSError, OverflowError):
        return False


def snapshot(row: dict) -> dict:
    result = dict(row)
    if isinstance(row.get("status_file"), str) and os.path.isfile(row["status_file"]):
        try:
            live = json.loads(Path(row["status_file"]).read_text(encoding="utf-8"))
            if isinstance(live, dict) and live.get("run_id") == row.get("run_id"):
                result.update(live)
        except (OSError, ValueError, RecursionError):
            pass
    result["alive"] = alive(result.get("pid"))
    return result


def read_status(args) -> dict:
    cwd = Path(args.cwd).expanduser().resolve() if args.cwd is not None else None

    def matches(row):
        if cwd is None:
            return True
        try:
            return isinstance(row.get("cwd"), str) and Path(row["cwd"]).resolve() == cwd
        except (OSError, RuntimeError, ValueError):
            return False

    if args.run_dir is not None or args.status_file is not None:
        if args.run_dir is not None:
            root = Path(args.run_dir).expanduser()
            files = [p for p in (root / "status.json", *root.glob("*-status.json")) if p.is_file()]
            if len(files) != 1:
                raise ValueError("Expected one status file in --run-dir.")
            path = files[0]
        else:
            path = Path(args.status_file).expanduser()
        if not path.is_file():
            raise ValueError("Expected an existing status file.")
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, RecursionError) as exc:
            raise ValueError("Cannot read run status file.") from exc
        if not isinstance(data, dict) or not isinstance(data.get("run_id"), str) or not data["run_id"].strip():
            raise ValueError("Invalid run status file.")
        if not matches(data):
            raise ValueError("Run does not match --cwd.")
        return dict(data, ok=True, status_file=str(path), alive=alive(data.get("pid")))
    rows = recent_runs()
    if args.run_id is not None:
        for row in rows:
            if row["run_id"] == args.run_id and matches(row):
                return dict(snapshot(row), ok=True)
        raise ValueError("Unknown run ID in recent registry.")
    if args.limit < 1:
        raise ValueError("--limit must be positive.")
    runs = []
    for row in rows:
        if not matches(row):
            continue
        run = snapshot(row)
        if not args.running_only or (run["alive"] and run.get("state") in ("starting", "running")):
            runs.append(run)
        if len(runs) == args.limit:
            break
    return {"ok": True, "runs": runs}


class Activity:
    """The same event reducer drives live progress and post-exit recovery."""

    def __init__(self, backend: str):
        self.backend = backend
        self.fields = dict(session_id=None, event_count=0, turn_count=0, command_count=0,
                           files_changed=[], files_changed_count=0, recent_activity=[],
                           last_event_type=None, last_command="", last_agent_message="")
        self.paths: set[str] = set()
        self.started: set[str] = set()
        self.message = ""
        self.usage = None
        self.error = None
        self.result_seen = False
        self.structured_output = None

    def change(self, path):
        if isinstance(path, str) and path and path not in self.paths:
            self.paths.add(path)
            self.fields["files_changed_count"] = len(self.paths)
            if len(self.paths) <= 50:
                self.fields["files_changed"].append(path)

    def command(self, command):
        self.fields["command_count"] += 1
        self.fields["last_command"] = " ".join(str(command or "").split())[:200]
        return "cmd: " + self.fields["last_command"]

    def line(self, line):
        try:
            self.event(json.loads(line))
        except (ValueError, RecursionError):
            pass  # Keep partial/noisy records in the raw log.

    def event(self, event):
        if not isinstance(event, dict):
            return
        if self.backend == "codex" and (
            not isinstance(event.get("type"), str) or not event["type"].strip()
        ):
            return
        f = self.fields
        f["event_count"] += 1
        kind = f["last_event_type"] = str(event.get("type") or "unknown")
        sid = event.get("thread_id") or event.get("session_id")
        if isinstance(sid, str) and sid.strip() and not f["session_id"]:
            f["session_id"] = sid.strip()
        detail = kind
        if self.backend == "codex":
            if kind == "turn.started":
                f["turn_count"] += 1
            if event.get("usage") is not None:
                self.usage = event["usage"]
            if kind in ("error", "turn.failed"):
                err = event.get("error") or event.get("message") or kind
                self.error = str(err.get("message") or err) if isinstance(err, dict) else str(err)
            item = event.get("item")
            if kind in ("item.started", "item.completed") and isinstance(item, dict):
                detail = str(item.get("type"))
                if detail == "command_execution":
                    key = str(item.get("id") or item.get("command") or "")
                    if kind == "item.started" or key not in self.started:
                        detail = self.command(item.get("command"))
                    if kind == "item.started":
                        self.started.add(key)
                    else:
                        self.started.discard(key)
                elif detail == "agent_message" and isinstance(item.get("text"), str):
                    self.message = item["text"].strip() or self.message
                elif detail in ("file_change", "patch_apply"):
                    self.change(item.get("path"))
                    changes = item.get("changes") or item.get("files") or []
                    if isinstance(changes, (list, dict)):
                        for change in changes:
                            self.change(change.get("path") if isinstance(change, dict) else change)
        elif self.backend == "claude":
            msg = event.get("message")
            if kind == "assistant" and isinstance(msg, dict):
                f["turn_count"] += 1
                self.usage = msg.get("usage") or self.usage
                blocks = msg.get("content")
                for block in blocks if isinstance(blocks, list) else []:
                    if not isinstance(block, dict):
                        continue
                    if block.get("type") == "text" and isinstance(block.get("text"), str):
                        self.message = block["text"].strip() or self.message
                    inputs = block.get("input")
                    if block.get("type") == "tool_use" and isinstance(inputs, dict):
                        detail = str(block.get("name"))
                        if "command" in inputs:
                            detail = self.command(inputs["command"])
                        if detail in ("Write", "Edit", "MultiEdit", "NotebookEdit"):
                            self.change(inputs.get("file_path") or inputs.get("notebook_path"))
            if kind in ("result", "unknown") and event.keys() & {"result", "is_error", "structured_output"}:
                self.result_seen = True
                self.structured_output = event.get("structured_output")
                result = event.get("result")
                if result is not None:
                    text = result.strip() if isinstance(result, str) else json.dumps(result, ensure_ascii=False, indent=2)
                    self.message = text or self.message
                if event.get("is_error") is True:
                    self.error = str(event.get("result") or event.get("error") or "Claude returned is_error=true")
                self.usage = event.get("usage") or self.usage
                if event.get("total_cost_usd") is not None:
                    self.usage = {"total_cost_usd": event["total_cost_usd"], "tokens": self.usage}
        f["last_agent_message"] = self.message[:500]
        f["recent_activity"] = [*f["recent_activity"][-7:], detail[:210]]


class Heartbeat:
    def __init__(self, run_id, backend, action, cwd, artifacts, progress=False):
        self.start = time.monotonic()
        self.last = 0.0
        self.activity = Activity(backend)
        self.data = dict(schema_version=1, run_id=run_id, backend=backend, action=action,
                         cwd=str(cwd), pid=os.getpid(), started_at=utc_now(), artifacts=artifacts)
        self.progress = progress
        self.last_progress = None
        self.last_progress_time = self.start
        self.finished = False
        self.lock = threading.RLock()
        self.publish("starting")

    def line(self, line):
        with self.lock:
            if self.finished:
                return
            sid = self.activity.fields["session_id"]
            self.activity.line(line)
            if self.activity.fields["session_id"] != sid:
                self.publish("running")

    def publish(self, state=None, **updates):
        with self.lock:
            if self.finished:
                return
            now = time.monotonic()
            if not state and now - self.last < 1:
                return
            self.last = now
            d = self.data
            d.update(self.activity.fields)
            d.update(state=state or "running", updated_at=utc_now(), elapsed_sec=round(now - self.start, 2))
            d.update(updates)
            with suppress(OSError):
                atomic_json(Path(d["artifacts"]["status_file"]), d)
            if state:
                register(d)
            self.finished = d["state"] in ("completed", "error", "timeout", "cancelled")
            progress = (d["state"], d["session_id"], d["event_count"])
            if self.progress and (progress != self.last_progress or now - self.last_progress_time >= 30):
                self.last_progress, self.last_progress_time = progress, now
                detail = (d["recent_activity"] or [d["state"]])[-1]
                if d["last_command"] and detail == "command_execution":
                    detail = "cmd: " + d["last_command"]
                line = f"[{d['backend']} {d['elapsed_sec']:.0f}s ev={d['event_count']}] {d['state']} session={d['session_id'] or '-'} {detail}"
                with suppress(OSError, ValueError):
                    print(" ".join(line.split())[:320], file=sys.stderr, flush=True)


class Cancellation:
    """Track live children, including concurrent SDK approval hooks."""

    def __init__(self, terminate):
        self.event = threading.Event()
        self.lock = threading.Lock()
        self.active = set()
        self.terminate = terminate

    def add(self, proc):
        with self.lock:
            if not self.event.is_set():
                self.active.add(proc)
                return
        self.terminate(proc)  # Spawn raced with cancel().

    def discard(self, proc):
        with self.lock:
            self.active.discard(proc)

    def cancel(self):
        with self.lock:
            self.event.set()
            active = list(self.active)
        for proc in active:
            with suppress(OSError):
                self.terminate(proc)


def records(chunks):
    """Skip oversized lines without losing the next record or buffering the whole log."""
    pending = bytearray()
    skipping = False
    for chunk in chunks:
        for index, part in enumerate(chunk.split(b"\n")):
            if index:
                if pending and not skipping:
                    yield pending
                pending = bytearray()
                skipping = False
            if len(pending) + len(part) > MAX_PARSE_LINE_BYTES:
                skipping = True
            if not skipping:
                pending.extend(part)
    if pending and not skipping:
        yield pending


def pump(proc, out, err, timeout, terminate_tree, monitor=None, cancellation=None):
    """Drain both pipes independently. A late descendant cannot write after return."""
    errors = []
    stopped = threading.Event()
    capture = threading.Lock()
    readers = []
    timed_out = cancelled = terminated = False

    def chunks(pipe, target):
        read = getattr(pipe, "read1", pipe.read)
        while chunk := read(65536):
            with capture:
                if stopped.is_set():
                    return
                target.write(chunk)
                target.flush()
            yield chunk

    def drain(pipe, target, parse):
        try:
            with pipe:
                stream = chunks(pipe, target)
                if parse:
                    for line in records(stream):
                        with capture:
                            if stopped.is_set():
                                return
                            monitor.line(line)
                else:
                    for _ in stream:
                        pass
        except (OSError, ValueError) as exc:
            errors.append(exc)

    try:
        if cancellation:
            cancellation.add(proc)
        deadline = time.monotonic() + timeout if timeout else None
        if monitor:
            monitor.publish("running", pid=proc.pid)
        for pipe, target in ((proc.stdout, out), (proc.stderr, err)):
            parse = monitor is not None and pipe is proc.stdout
            reader = threading.Thread(target=drain, args=(pipe, target, parse), daemon=True)
            reader.start()
            readers.append(reader)
        while proc.poll() is None:
            if cancellation and cancellation.event.is_set():
                break
            if errors:
                terminated = terminate_tree(proc)
                break
            remaining = deadline - time.monotonic() if deadline else 1
            if remaining <= 0:
                timed_out = True
                terminated = terminate_tree(proc)
                break
            with suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=min(0.2 if cancellation else 1, remaining))
            if monitor:
                monitor.publish()
    except KeyboardInterrupt:
        cancelled = True
        terminated = terminate_tree(proc)
    except BaseException:
        terminate_tree(proc)
        raise
    finally:
        if cancellation:
            cancellation.discard(proc)
            if cancellation.event.is_set() and not timed_out:
                cancelled = True
                with suppress(subprocess.TimeoutExpired):
                    proc.wait(timeout=2)
                terminated = proc.poll() is not None
        for pipe in (proc.stdout, proc.stderr)[len(readers):]:
            with suppress(OSError):
                pipe.close()
        end = time.monotonic() + READER_JOIN_SECONDS
        for reader in readers:
            reader.join(timeout=max(0, end - time.monotonic()))
        with capture:
            stopped.set()
            if any(reader.is_alive() for reader in readers):
                warning = "Output pipe remained open after worker exit. Capture may be incomplete."
                if monitor:
                    monitor.data["capture_warning"] = warning
                else:
                    errors.append(OSError(warning))
    if errors and not (timed_out or cancelled):
        raise OSError(f"Failed to capture worker output: {errors[0]}")
    return proc.returncode, timed_out, cancelled, terminated
