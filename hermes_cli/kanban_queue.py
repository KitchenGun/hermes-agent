"""Kanban queue helpers for /enqueue and heartbeat dry-runs.

This module keeps queue orchestration above the Kanban service layer. It
does not write SQLite directly; all reads and mutations go through
``hermes_cli.kanban_db``.
"""

from __future__ import annotations

import argparse
import contextlib
import errno
import hashlib
import io
import json
import os
import signal
import re
import shlex
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows fallback
    fcntl = None
    try:
        import msvcrt
    except ImportError:  # pragma: no cover
        msvcrt = None

from hermes_cli import kanban_db as kb


QUEUE_MODES = {"dry-run", "safe", "managed", "autonomous"}
QUEUE_EVENT_TYPES = {
    "task_enqueued",
    "scheduled_due",
    "task_promoted",
    "task_started",
    "progress_changed",
    "stale_detected",
    "blocked_detected",
    "needs_user",
    "task_completed_candidate",
    "dispatch_candidate",
    "dispatch_started",
    "watchdog_error",
}
DEFAULT_BOARD = kb.DEFAULT_BOARD
DEFAULT_MODE = "safe"
DEFAULT_PROGRESS_WIDTH = 10
DEFAULT_WATCHDOG_LOCK_TIMEOUT = 1.0
DEFAULT_WATCHDOG_STALE_LOCK_AFTER = 15 * 60
DEFAULT_REPORT_STATE_LOCK_TIMEOUT = 1.0
DEFAULT_SCHEDULER_INTERVAL = 5
REPORTABLE_EVENT_TYPES = {
    "task_started",
    "dispatch_started",
    "scheduled_due",
    "stale_detected",
    "blocked_detected",
    "needs_user",
    "watchdog_error",
}
DEFAULT_REPORT_THROTTLE_WINDOW = 30 * 60
DEFAULT_REPORT_ERROR_THROTTLE_WINDOW = 10 * 60
REPORT_THROTTLE_WINDOWS = {
    "watchdog_error": DEFAULT_REPORT_ERROR_THROTTLE_WINDOW,
    "needs_user": 30 * 60,
    "stale_detected": 60 * 60,
}
REPORT_ONCE_EVENT_TYPES = {
    "task_started",
    "dispatch_started",
    "task_completed_candidate",
}

_CHECKBOX_RE = re.compile(r"^\s*[-*]\s+\[([ xX])\]\s+", re.MULTILINE)
_HEADING_RE = re.compile(r"^#{1,6}\s+", re.MULTILINE)
_KEY_VALUE_RE = re.compile(r"^(board|priority|repo|workspace|schedule|assignee):(.+)$", re.I)
_SENSITIVE_RE = re.compile(
    r"(api[_-]?key|token|secret|cookie|auth(?:\.json)?|session|password)",
    re.I,
)
_REPORT_STATE_LOCK_TIMEOUT_OVERRIDE: Optional[float] = None


@dataclass
class EnqueueRequest:
    raw: str
    title: str
    goal: str
    board: str
    priority: str
    priority_value: int
    repo: Optional[str]
    workspace: Optional[str]
    schedule: Optional[str]
    assignee: Optional[str]
    source: str
    requested_by: str
    idempotency_key: str


class QueueLockError(RuntimeError):
    """Raised when a queue watchdog lock cannot be acquired."""


class InspectorError(RuntimeError):
    """Safe, structured error for inspector diagnostics."""

    def __init__(
        self,
        message: str,
        *,
        failure_stage: str = "unknown",
        error_code: str = "codex_unknown_error",
        exit_code: Optional[int] = None,
        diagnostics: Optional[dict[str, Any]] = None,
    ) -> None:
        super().__init__(message)
        self.failure_stage = failure_stage
        self.error_code = error_code
        self.exit_code = exit_code
        self.diagnostics = diagnostics or {}


class QueueFileLock:
    """Small cross-process advisory lock with a sanitized owner sidecar."""

    def __init__(
        self,
        path: Path,
        *,
        timeout: float = DEFAULT_WATCHDOG_LOCK_TIMEOUT,
        stale_after: int = DEFAULT_WATCHDOG_STALE_LOCK_AFTER,
        write_owner: bool = True,
    ):
        self.path = path
        self.timeout = max(float(timeout), 0.0)
        self.stale_after = max(int(stale_after), 0)
        self.write_owner = write_owner
        self._fh = None

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._fh = self.path.open("a+", encoding="utf-8")
        deadline = time.monotonic() + self.timeout
        while True:
            try:
                self._lock_nonblocking()
                break
            except BlockingIOError as exc:
                if time.monotonic() >= deadline:
                    raise QueueLockError("queue-watchdog already running") from exc
                time.sleep(0.05)
        if self.write_owner:
            self._write_owner()
        return self

    def __exit__(self, exc_type, exc, tb):
        try:
            if self._fh is not None:
                self._unlock()
        finally:
            if self._fh is not None:
                self._fh.close()
                self._fh = None

    def _lock_nonblocking(self) -> None:
        if fcntl is not None:
            try:
                fcntl.flock(self._fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                return
            except OSError as exc:
                if exc.errno in {errno.EACCES, errno.EAGAIN}:
                    raise BlockingIOError from exc
                raise
        if "msvcrt" in globals() and msvcrt is not None:  # pragma: no cover - Windows
            try:
                msvcrt.locking(self._fh.fileno(), msvcrt.LK_NBLCK, 1)
                return
            except OSError as exc:
                raise BlockingIOError from exc

    def _unlock(self) -> None:
        if fcntl is not None:
            fcntl.flock(self._fh.fileno(), fcntl.LOCK_UN)
        elif "msvcrt" in globals() and msvcrt is not None:  # pragma: no cover - Windows
            try:
                self._fh.seek(0)
                msvcrt.locking(self._fh.fileno(), msvcrt.LK_UNLCK, 1)
            except OSError:
                pass

    def _owner_payload(self) -> dict[str, Any]:
        return {
            "pid": os.getpid(),
            "created_at": _utc_now().isoformat(),
            "purpose": "queue-watchdog",
        }

    def _write_owner(self) -> None:
        self._fh.seek(0)
        self._fh.truncate()
        json.dump(self._owner_payload(), self._fh, ensure_ascii=False, sort_keys=True)
        self._fh.write("\n")
        self._fh.flush()
        try:
            os.fsync(self._fh.fileno())
        except OSError:
            pass


def _watchdog_lock_path(path: Optional[str] = None) -> Path:
    cfg = _queue_config()
    raw = path or cfg.get("watchdog_lock_path")
    if raw:
        lock_path = Path(str(raw)).expanduser()
    else:
        try:
            from hermes_constants import get_hermes_home

            lock_path = get_hermes_home() / "cache" / "queue-watchdog.lock"
        except Exception:
            lock_path = Path.home() / ".hermes" / "cache" / "queue-watchdog.lock"
    if not lock_path.is_absolute():
        try:
            from hermes_constants import get_hermes_home

            lock_path = get_hermes_home() / lock_path
        except Exception:
            lock_path = Path.cwd() / lock_path
    return lock_path


def _report_state_lock_path(path: Optional[str] = None) -> Path:
    state_path = _report_state_path(path)
    return state_path.with_name(f".{state_path.name}.lock")


def _lock_meta(*, enabled: bool, acquired: bool, dry_run: bool = False, reason: str = "") -> dict[str, Any]:
    return {
        "enabled": bool(enabled),
        "lock_acquired": bool(acquired),
        "dry_run": bool(dry_run),
        "reason": reason,
    }


def _locked_watchdog_result(
    *,
    board: Optional[str],
    mode: Optional[str],
    dry_run: bool,
    reason: str = "queue-watchdog already running",
) -> dict[str, Any]:
    return {
        "board": board or _queue_config()["default_board"],
        "mode": mode or _queue_config()["default_mode"],
        "locked": True,
        "lock_acquired": False,
        "reason": reason,
        "actions_planned": [],
        "actions_applied": [],
        "events": [],
        "report": {
            "reportable_count": 0,
            "throttled_count": 0,
            "discord_preview": "",
            "events": [],
            "throttled_events": [],
            "persistent_throttle": {"enabled": True, "write_enabled": False},
        },
        "summary": reason,
        "dry_run": bool(dry_run),
    }


def _run_with_watchdog_lock(
    fn,
    *,
    board: Optional[str],
    mode: Optional[str],
    dry_run: bool,
    lock_enabled: Optional[bool] = None,
    lock_timeout: Optional[float] = None,
    stale_lock_after: Optional[int] = None,
    report_state_lock_timeout: Optional[float] = None,
):
    global _REPORT_STATE_LOCK_TIMEOUT_OVERRIDE
    cfg = _queue_config()
    enabled = cfg["watchdog_lock_enabled"] if lock_enabled is None else bool(lock_enabled)
    previous_report_lock_timeout = _REPORT_STATE_LOCK_TIMEOUT_OVERRIDE
    if report_state_lock_timeout is not None:
        _REPORT_STATE_LOCK_TIMEOUT_OVERRIDE = report_state_lock_timeout
    if not enabled:
        try:
            result = fn()
            result["execution_lock"] = _lock_meta(enabled=False, acquired=False, dry_run=dry_run)
            result["lock_acquired"] = False
            return result
        finally:
            _REPORT_STATE_LOCK_TIMEOUT_OVERRIDE = previous_report_lock_timeout
    try:
        try:
            with QueueFileLock(
                _watchdog_lock_path(),
                timeout=float(lock_timeout if lock_timeout is not None else cfg["watchdog_lock_timeout"]),
                stale_after=int(stale_lock_after if stale_lock_after is not None else cfg["watchdog_stale_lock_after"]),
                write_owner=not dry_run,
            ):
                result = fn()
                result["execution_lock"] = _lock_meta(enabled=True, acquired=True, dry_run=dry_run)
                result["lock_acquired"] = True
                result["locked"] = False
                return result
        except QueueLockError as exc:
            return _locked_watchdog_result(board=board, mode=mode, dry_run=dry_run, reason=_safe_error(exc))
    finally:
        _REPORT_STATE_LOCK_TIMEOUT_OVERRIDE = previous_report_lock_timeout


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _normalize_text(value: str) -> str:
    return re.sub(r"\s+", " ", value.strip()).casefold()


def _queue_config() -> dict[str, Any]:
    """Return queue defaults from config.yaml with safe fallbacks."""
    try:
        from hermes_cli.config import load_config

        cfg = load_config()
        queue = cfg.get("queue", {}) if isinstance(cfg, dict) else {}
    except Exception:
        queue = {}
    state_path = queue.get("report_state_path")
    if not state_path:
        try:
            from hermes_constants import get_hermes_home

            state_path = str(get_hermes_home() / "cache" / "queue-reporter-throttle.json")
        except Exception:
            state_path = str(Path.home() / ".hermes" / "cache" / "queue-reporter-throttle.json")
    return {
        "default_board": queue.get("default_board") or DEFAULT_BOARD,
        "default_mode": queue.get("default_mode") or DEFAULT_MODE,
        "max_running": int(queue.get("max_running") or 1),
        "stale_after": int(queue.get("stale_after") or 900),
        "max_fail_count": int(queue.get("max_fail_count") or 3),
        "progress_bar_width": int(queue.get("progress_bar_width") or DEFAULT_PROGRESS_WIDTH),
        "report_throttle_window": int(queue.get("report_throttle_window") or DEFAULT_REPORT_THROTTLE_WINDOW),
        "report_error_throttle_window": int(
            queue.get("report_error_throttle_window") or DEFAULT_REPORT_ERROR_THROTTLE_WINDOW
        ),
        "report_progress_delta_threshold": int(queue.get("report_progress_delta_threshold") or 0),
        "report_state_path": state_path,
        "watchdog_lock_enabled": bool(queue.get("watchdog_lock_enabled", True)),
        "watchdog_lock_path": queue.get("watchdog_lock_path") or "",
        "watchdog_lock_timeout": float(queue.get("watchdog_lock_timeout") or DEFAULT_WATCHDOG_LOCK_TIMEOUT),
        "watchdog_stale_lock_after": int(queue.get("watchdog_stale_lock_after") or DEFAULT_WATCHDOG_STALE_LOCK_AFTER),
        "report_state_lock_enabled": bool(queue.get("report_state_lock_enabled", True)),
        "report_state_lock_timeout": float(
            queue.get("report_state_lock_timeout") or DEFAULT_REPORT_STATE_LOCK_TIMEOUT
        ),
        "scheduler_enabled": bool(queue.get("scheduler_enabled", False)),
        "scheduler_interval": int(queue.get("scheduler_interval") or DEFAULT_SCHEDULER_INTERVAL),
        "scheduler_default_mode": queue.get("scheduler_default_mode") or "safe",
        "scheduler_notify_discord": bool(queue.get("scheduler_notify_discord", False)),
        "codex_inspector_enabled": bool(queue.get("codex_inspector_enabled", False)),
        "codex_inspector_provider": queue.get("codex_inspector_provider") or "auxiliary",
        "codex_inspector_prompt_path": queue.get("codex_inspector_prompt_path")
        or "prompts/codex-kanban-heartbeat-inspector.md",
        "codex_inspector_allow_external": bool(queue.get("codex_inspector_allow_external", False)),
        "codex_home": queue.get("codex_home") or "",
    }


def _priority_value(priority: str) -> int:
    return {
        "low": -10,
        "normal": 0,
        "high": 10,
        "urgent": 20,
    }.get(priority, 0)


def _parse_schedule_tokens(tokens: list[str]) -> tuple[Optional[str], list[str]]:
    if not tokens:
        return None, tokens
    lowered = [t.lower() for t in tokens]
    if lowered[0] == "tomorrow" and len(tokens) >= 2 and re.match(r"^\d{1,2}:\d{2}$", tokens[1]):
        tomorrow = _utc_now().date() + timedelta(days=1)
        return f"{tomorrow.isoformat()} {tokens[1]}", tokens[2:]
    if re.match(r"^\d{4}-\d{2}-\d{2}$", tokens[0]) and len(tokens) >= 2 and re.match(r"^\d{1,2}:\d{2}$", tokens[1]):
        return f"{tokens[0]} {tokens[1]}", tokens[2:]
    return None, tokens


def parse_enqueue_text(
    text: str,
    *,
    default_board: str = DEFAULT_BOARD,
    source: str = "unknown",
    requested_by: str = "unknown",
) -> EnqueueRequest:
    """Parse a slash-style enqueue request.

    Supports ``key:value`` options and ``--key value`` flags. Remaining text
    becomes the task title and normalized goal.
    """
    raw = text.strip()
    if raw.startswith("/"):
        raw = raw.lstrip("/")
    if raw.startswith("enqueue"):
        raw = raw[len("enqueue"):].lstrip()
    tokens = shlex.split(raw) if raw else []

    opts: dict[str, Optional[str]] = {
        "board": default_board,
        "priority": "normal",
        "repo": None,
        "workspace": None,
        "schedule": None,
        "assignee": None,
    }
    rest: list[str] = []
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if tok.startswith("--"):
            key = tok[2:].replace("-", "_")
            if key in opts:
                if i + 1 >= len(tokens):
                    raise ValueError(f"--{key.replace('_', '-')} requires a value")
                opts[key] = tokens[i + 1]
                i += 2
                continue
        m = _KEY_VALUE_RE.match(tok)
        if m:
            opts[m.group(1).lower()] = m.group(2).strip()
            i += 1
            continue
        rest.append(tok)
        i += 1

    if not opts.get("schedule"):
        schedule, rest = _parse_schedule_tokens(rest)
        opts["schedule"] = schedule

    title = " ".join(rest).strip()
    if not title:
        raise ValueError("enqueue text is required")

    priority = (opts.get("priority") or "normal").strip().lower()
    if priority not in {"low", "normal", "high", "urgent"}:
        raise ValueError("priority must be one of low, normal, high, urgent")

    board = (opts.get("board") or default_board).strip()
    kb._normalize_board_slug(board)
    workspace = opts.get("workspace") or opts.get("repo")
    goal = title
    date_bucket = _utc_now().strftime("%Y-%m-%d")
    idem_material = "|".join([
        _normalize_text(title),
        _normalize_text(workspace or "unknown"),
        _normalize_text(source or "unknown"),
        date_bucket,
    ])
    idempotency_key = "queue:" + hashlib.sha256(idem_material.encode("utf-8")).hexdigest()[:24]
    return EnqueueRequest(
        raw=text.strip(),
        title=title,
        goal=goal,
        board=board,
        priority=priority,
        priority_value=_priority_value(priority),
        repo=opts.get("repo"),
        workspace=workspace,
        schedule=opts.get("schedule"),
        assignee=opts.get("assignee"),
        source=source or "unknown",
        requested_by=requested_by or "unknown",
        idempotency_key=idempotency_key,
    )


def build_task_body(req: EnqueueRequest, *, created_at: Optional[datetime] = None) -> str:
    now = created_at or _utc_now()
    workspace = req.workspace or "unknown"
    schedule_block = f"\n# Schedule\n{req.schedule}\n" if req.schedule else ""
    return (
        f"# Original Request\n{req.raw}\n\n"
        f"# Goal\n{req.goal}\n\n"
        "# Source\n"
        f"- input: {req.source}\n"
        f"- requested_by: {req.requested_by}\n"
        f"- created_at: {now.isoformat()}\n\n"
        f"# Workspace\n{workspace}\n\n"
        f"# Priority\n{req.priority}\n"
        f"{schedule_block}\n"
        "# Queue Policy\n"
        "- mode: safe\n"
        "- sequential: true\n"
        "- require_triage: true\n"
        "- require_user_approval_for_destructive_actions: true\n\n"
        "# Acceptance Criteria\n"
        "- [ ] 요구사항 확인\n"
        "- [ ] 실행 범위 확인\n"
        "- [ ] 실제 처리 수행\n"
        "- [ ] 검증 또는 테스트\n"
        "- [ ] 결과 요약 작성\n\n"
        "# Progress\n0/5\n"
    )


def calculate_progress(body: Optional[str], *, width: int = DEFAULT_PROGRESS_WIDTH) -> dict[str, Any]:
    if not body:
        return {"completed": 0, "total": 0, "percent": 0, "bar": "", "source": "unknown"}
    start = re.search(r"^#\s+Acceptance Criteria\s*$", body, re.I | re.M)
    if not start:
        return {"completed": 0, "total": 0, "percent": 0, "bar": "", "source": "unknown"}
    tail = body[start.end():]
    next_heading = _HEADING_RE.search(tail)
    section = tail[:next_heading.start()] if next_heading else tail
    boxes = _CHECKBOX_RE.findall(section)
    total = len(boxes)
    completed = sum(1 for b in boxes if b in {"x", "X"})
    percent = int(round((completed / total) * 100)) if total else 0
    filled = int(round((percent / 100) * width)) if total else 0
    bar = "[" + ("█" * filled) + ("░" * max(width - filled, 0)) + f"] {percent}%"
    return {
        "completed": completed,
        "total": total,
        "percent": percent,
        "bar": bar,
        "source": "acceptance_criteria" if total else "unknown",
    }


def enqueue_task(
    text: str,
    *,
    source: str = "unknown",
    requested_by: str = "unknown",
    default_board: str = DEFAULT_BOARD,
) -> dict[str, Any]:
    req = parse_enqueue_text(
        text,
        default_board=default_board,
        source=source,
        requested_by=requested_by,
    )
    body = build_task_body(req)
    created = False
    with kb.connect(board=req.board) as conn:
        existing = [
            t for t in kb.list_tasks(conn, include_archived=False)
            if t.idempotency_key == req.idempotency_key
        ]
        if existing:
            task_id = existing[0].id
            kb.add_comment(
                conn,
                task_id,
                "queue",
                f"Duplicate enqueue request received; kept existing queue item.\n\n{req.raw}",
            )
        else:
            task_id = kb.create_task(
                conn,
                title=req.title,
                body=body,
                assignee=req.assignee,
                created_by=req.requested_by,
                workspace_kind="scratch",
                priority=req.priority_value,
                triage=True,
                idempotency_key=req.idempotency_key,
            )
            created = True
        task = kb.get_task(conn, task_id)
    progress = calculate_progress(task.body if task else body)
    event_type = "task_enqueued"
    return {
        "ok": True,
        "created": created,
        "task_id": task_id,
        "board": req.board,
        "status": task.status if task else None,
        "title": req.title,
        "priority": req.priority,
        "schedule": req.schedule,
        "idempotency_key": req.idempotency_key,
        "events": [
            _queue_event(
                event_type,
                board=req.board,
                created_at=_utc_now().isoformat(),
                task_id=task_id,
                title=req.title,
                status=task.status if task else None,
                progress=progress,
                message=(
                    f"Task enqueued: {req.title}"
                    if created else f"Duplicate enqueue kept existing task: {req.title}"
                ),
            )
        ],
    }


def _due_from_body(body: Optional[str], now: Optional[datetime] = None) -> bool:
    if not body:
        return True
    m = re.search(r"^#\s+Schedule\s*\n(.+?)\s*$", body, re.I | re.M)
    if not m:
        return True
    try:
        scheduled = datetime.strptime(m.group(1).strip(), "%Y-%m-%d %H:%M").replace(tzinfo=timezone.utc)
    except ValueError:
        return False
    return (now or _utc_now()) >= scheduled


def _schedule_from_body(body: Optional[str]) -> Optional[str]:
    if not body:
        return None
    m = re.search(r"^#\s+Schedule\s*\n(.+?)\s*$", body, re.I | re.M)
    return m.group(1).strip() if m else None


def _is_stale(task: kb.Task, *, stale_after: int, now_epoch: Optional[int] = None) -> bool:
    if task.status != "running":
        return False
    now = int(now_epoch if now_epoch is not None else time.time())
    marker = task.last_heartbeat_at or task.started_at or task.created_at
    return marker is not None and now - int(marker) >= stale_after


def _task_snapshot(task: kb.Task, *, progress_bar_width: int, stale_after: int, now_epoch: int) -> dict[str, Any]:
    progress = calculate_progress(task.body, width=progress_bar_width)
    schedule = _schedule_from_body(task.body)
    due = _due_from_body(task.body, datetime.fromtimestamp(now_epoch, tz=timezone.utc))
    return {
        "task_id": task.id,
        "title": task.title,
        "status": task.status,
        "assignee": task.assignee,
        "priority": task.priority,
        "created_at": task.created_at,
        "last_heartbeat_at": task.last_heartbeat_at,
        "consecutive_failures": task.consecutive_failures,
        "schedule": schedule,
        "due": due,
        "stale": _is_stale(task, stale_after=stale_after, now_epoch=now_epoch),
        "progress": progress,
    }


def build_kanban_snapshot(
    tasks: list[kb.Task],
    *,
    board: str,
    mode: str,
    progress_bar_width: int = DEFAULT_PROGRESS_WIDTH,
    stale_after: int = 900,
    now_epoch: Optional[int] = None,
) -> dict[str, Any]:
    """Build the safe snapshot passed to dry-run output or an inspector."""
    now = int(now_epoch if now_epoch is not None else time.time())
    counts = {status: 0 for status in sorted(kb.VALID_STATUSES)}
    scheduled = 0
    for task in tasks:
        counts[task.status] = counts.get(task.status, 0) + 1
        if _schedule_from_body(task.body) and not _due_from_body(
            task.body, datetime.fromtimestamp(now, tz=timezone.utc)
        ):
            scheduled += 1

    task_items = [
        _task_snapshot(
            task,
            progress_bar_width=progress_bar_width,
            stale_after=stale_after,
            now_epoch=now,
        )
        for task in tasks
    ]
    running = [item for item in task_items if item["status"] == "running"]
    ready = [
        item for item in task_items
        if item["status"] == "ready" and item["assignee"] and item["due"]
    ]
    ready.sort(key=lambda item: (-int(item["priority"]), int(item["created_at"])))
    scheduled_ready = [
        item for item in task_items
        if item["schedule"] and item["due"] and item["status"] in {"triage", "todo", "ready"}
    ]
    scheduled_ready.sort(key=lambda item: (-int(item["priority"]), int(item["created_at"])))

    return {
        "board": board,
        "mode": mode,
        "checked_at": datetime.fromtimestamp(now, tz=timezone.utc).isoformat(),
        "counts": counts,
        "scheduled": scheduled,
        "tasks": task_items,
        "running": running,
        "ready": ready,
        "scheduled_ready": scheduled_ready,
        "stale": [item for item in running if item["stale"]],
    }


def parse_codex_inspector_json(text: str) -> dict[str, Any]:
    """Parse and minimally validate the inspector's JSON-only response."""
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError as exc:
        raise InspectorError(
            "invalid inspector JSON",
            failure_stage="json_parse",
            error_code="codex_json_parse_failed",
            diagnostics={"json_error_message": exc.msg, "json_error_pos": exc.pos},
        ) from exc
    if not isinstance(parsed, dict):
        raise InspectorError(
            "inspector JSON must be an object",
            failure_stage="json_parse",
            error_code="codex_json_parse_failed",
        )
    parsed = normalize_codex_inspector_payload(parsed)
    required = {
        "inspector",
        "actual_codex_invoked",
        "board",
        "mode",
        "checked_at",
        "summary",
        "queue_status",
        "current_task",
        "actions_planned",
        "dispatch_recommendation",
        "needs_user",
        "report",
    }
    missing = sorted(required - set(parsed))
    if missing:
        raise InspectorError(
            "inspector JSON missing required fields",
            failure_stage="schema_validation",
            error_code="codex_schema_validation_failed",
            diagnostics={
                "schema_error_path": "$",
                "schema_error_kind": "missing_required",
                "schema_error_message_sanitized": f"missing field(s): {', '.join(missing)}",
            },
        )
    if not isinstance(parsed.get("actions_planned"), list):
        raise InspectorError(
            "inspector JSON field actions_planned must be a list",
            failure_stage="schema_validation",
            error_code="codex_schema_validation_failed",
            diagnostics={"schema_error_path": "$.actions_planned", "schema_error_kind": "wrong_type"},
        )
    if not isinstance(parsed.get("needs_user"), list):
        raise InspectorError(
            "inspector JSON field needs_user must be a list",
            failure_stage="schema_validation",
            error_code="codex_schema_validation_failed",
            diagnostics={"schema_error_path": "$.needs_user", "schema_error_kind": "wrong_type"},
        )
    if not isinstance(parsed.get("dispatch_recommendation"), dict):
        raise InspectorError(
            "inspector JSON field dispatch_recommendation must be an object",
            failure_stage="schema_validation",
            error_code="codex_schema_validation_failed",
            diagnostics={"schema_error_path": "$.dispatch_recommendation", "schema_error_kind": "wrong_type"},
        )
    return validate_inspector_response_schema(parsed)


def _progress_or_none(value: Any) -> Optional[dict[str, Any]]:
    if not isinstance(value, dict):
        return None
    return {
        "completed": int(value.get("completed") or 0),
        "total": int(value.get("total") or 0),
        "percent": int(value.get("percent") or 0),
        "bar": str(value.get("bar") or "[░░░░░░░░░░] 0%"),
        "source": str(value.get("source") or "unknown"),
    }


def normalize_codex_inspector_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """Normalize legacy/external inspector JSON into Hermes' internal schema.

    Older prompt drafts used ``codex-kanban-heartbeat`` plus fields like
    ``safe_to_dispatch`` and separate ``todo``/``ready`` counts. The runtime
    schema uses ``codex-kanban-heartbeat-inspector`` and ``todo_ready`` so the
    Codex CLI can enforce one stable shape. This adapter keeps both prompt
    dialects safe to parse.
    """
    if payload.get("inspector") != "codex-kanban-heartbeat":
        return payload

    normalized = dict(payload)
    normalized["inspector"] = "codex-kanban-heartbeat-inspector"
    normalized.setdefault("actual_codex_invoked", False)

    queue_status = normalized.get("queue_status")
    if isinstance(queue_status, dict):
        todo_ready = queue_status.get("todo_ready")
        if todo_ready is None:
            todo_ready = int(queue_status.get("todo") or 0) + int(queue_status.get("ready") or 0)
        normalized["queue_status"] = {
            "total": int(queue_status.get("total") or 0),
            "scheduled": int(queue_status.get("scheduled") or 0),
            "triage": int(queue_status.get("triage") or 0),
            "todo_ready": int(todo_ready or 0),
            "running": int(queue_status.get("running") or 0),
            "blocked": int(queue_status.get("blocked") or 0),
            "done": int(queue_status.get("done") or 0),
        }

    current_task = normalized.get("current_task")
    if isinstance(current_task, dict):
        normalized["current_task"] = {
            "task_id": current_task.get("task_id") or current_task.get("id"),
            "title": current_task.get("title"),
            "status": current_task.get("status"),
            "progress": _progress_or_none(current_task.get("progress")),
        }

    actions: list[dict[str, Any]] = []
    for action in normalized.get("actions_planned") or []:
        if not isinstance(action, dict):
            continue
        actions.append(
            {
                "action": action.get("action") or "no_action",
                "task_id": action.get("task_id"),
                "title": action.get("title"),
                "reason": action.get("reason"),
                "status": action.get("status"),
                "schedule": action.get("schedule"),
                "last_heartbeat_at": action.get("last_heartbeat_at") or action.get("last_heartbeat"),
                "fail_count": action.get("fail_count"),
                "progress": _progress_or_none(action.get("progress")),
            }
        )
    normalized["actions_planned"] = actions

    dispatch = normalized.get("dispatch_recommendation")
    if isinstance(dispatch, dict):
        normalized["dispatch_recommendation"] = {
            "should_dispatch": bool(dispatch.get("should_dispatch", dispatch.get("safe_to_dispatch", False))),
            "task_id": dispatch.get("task_id"),
            "reason": str(dispatch.get("reason") or ""),
        }

    needs_user: list[dict[str, Any]] = []
    for item in normalized.get("needs_user") or []:
        if not isinstance(item, dict):
            continue
        needs_user.append(
            {
                "reason": str(item.get("reason") or item.get("question") or ""),
                "task_id": item.get("task_id"),
                "title": item.get("title"),
                "detail": item.get("detail") or item.get("question"),
            }
        )
    normalized["needs_user"] = needs_user

    report = normalized.get("report")
    if isinstance(report, dict):
        normalized["report"] = str(report.get("message") or "")
    return normalized


def _safe_error(exc: Exception) -> str:
    msg = str(exc).strip() or exc.__class__.__name__
    if _SENSITIVE_RE.search(msg):
        return "[REDACTED]"
    return msg[:240]


def _redact_text(value: Any, *, limit: int = 500) -> str:
    text = str(value or "")
    if _SENSITIVE_RE.search(text):
        return "[REDACTED]"
    text = re.sub(r"(?i)(bearer\s+)[a-z0-9._~+/=-]+", r"\1[REDACTED]", text)
    text = re.sub(r"(?i)(api[_-]?key\s*[:=]\s*)\S+", r"\1[REDACTED]", text)
    text = re.sub(r"(?i)(token\s*[:=]\s*)\S+", r"\1[REDACTED]", text)
    return text[:limit]


def _safe_error_code(exc: Exception) -> str:
    if isinstance(exc, InspectorError):
        return exc.error_code
    return "codex_unknown_error"


def _safe_failure_stage(exc: Exception) -> str:
    if isinstance(exc, InspectorError):
        return exc.failure_stage
    return "unknown"


def _safe_exit_code(exc: Exception) -> Optional[int]:
    if isinstance(exc, InspectorError):
        return exc.exit_code
    return None


def _safe_diagnostics(exc: Exception) -> dict[str, Any]:
    if isinstance(exc, InspectorError):
        return _sanitize_diagnostics(exc.diagnostics)
    return {}


def _sanitize_diagnostics(value: Any) -> Any:
    if isinstance(value, dict):
        clean: dict[str, Any] = {}
        for key, item in value.items():
            key_text = str(key)
            if _SENSITIVE_RE.search(key_text) or key_text in {"command", "argv", "stdout", "stderr"}:
                continue
            clean[key_text] = _sanitize_diagnostics(item)
        return clean
    if isinstance(value, list):
        return [_sanitize_diagnostics(item) for item in value[:20]]
    if isinstance(value, (bool, int, float)) or value is None:
        return value
    text = str(value or "")
    safe_enum_values = {
        "none",
        "auth",
        "rate_limit",
        "schema",
        "timeout",
        "nonzero_exit",
        "runtime_missing",
        "repo_context",
        "missing_required",
        "wrong_type",
        "enum_mismatch",
        "const_mismatch",
        "additional_property",
        "whole_output",
        "markdown_json_fence",
        "embedded_object",
        "path",
        "hermes_node_bin",
        "api_key_env",
        "cached_or_unknown",
        "unknown",
    }
    if text in safe_enum_values:
        return text
    return _redact_text(value, limit=120)


def _classify_stderr(stderr: str) -> str:
    text = (stderr or "").lower()
    if not text.strip():
        return "none"
    if any(
        marker in text
        for marker in (
            "unauthorized",
            "authentication",
            "not authenticated",
            "not logged",
            "login",
            "sign in",
            "credential",
            "api key",
            "401",
        )
    ):
        return "auth"
    if "node" in text and any(marker in text for marker in ("no such file", "not found")):
        return "runtime_missing"
    if "git repo" in text or "repository" in text:
        return "repo_context"
    if any(marker in text for marker in ("rate limit", "quota", "429")):
        return "rate_limit"
    if "schema" in text:
        return "schema"
    if "timeout" in text:
        return "timeout"
    return "nonzero_exit"


def _event_dedupe_key(
    event_type: str,
    *,
    board: str,
    task_id: Optional[str] = None,
    status: Optional[str] = None,
    progress: Optional[dict[str, Any]] = None,
    message: str = "",
) -> str:
    parts = [event_type, board, task_id or "-", status or "-"]
    if event_type == "progress_changed" and progress:
        parts.append(str(progress.get("percent", 0)))
    elif event_type in {"watchdog_error", "needs_user"}:
        parts.append(hashlib.sha256(message.encode("utf-8")).hexdigest()[:12])
    return ":".join(parts)


def _queue_event(
    event_type: str,
    *,
    board: str,
    created_at: str,
    severity: str = "info",
    task_id: Optional[str] = None,
    title: Optional[str] = None,
    status: Optional[str] = None,
    progress: Optional[dict[str, Any]] = None,
    message: str = "",
    requires_user: bool = False,
    dedupe_key: Optional[str] = None,
) -> dict[str, Any]:
    if event_type not in QUEUE_EVENT_TYPES:
        raise ValueError(f"unknown queue event type: {event_type}")
    safe_progress = progress or {
        "completed": 0,
        "total": 0,
        "percent": 0,
        "bar": "",
    }
    return {
        "type": event_type,
        "severity": severity,
        "board": board,
        "task_id": task_id,
        "title": title,
        "status": status,
        "progress": {
            "completed": int(safe_progress.get("completed") or 0),
            "total": int(safe_progress.get("total") or 0),
            "percent": int(safe_progress.get("percent") or 0),
            "bar": str(safe_progress.get("bar") or ""),
        },
        "message": message,
        "requires_user": bool(requires_user),
        "created_at": created_at,
        "dedupe_key": dedupe_key or _event_dedupe_key(
            event_type,
            board=board,
            task_id=task_id,
            status=status,
            progress=safe_progress,
            message=message,
        ),
    }


def _dedupe_events(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    seen: set[tuple[str, str]] = set()
    deduped: list[dict[str, Any]] = []
    for event in events:
        key = (str(event.get("type") or ""), str(event.get("dedupe_key") or ""))
        if key in seen:
            continue
        seen.add(key)
        deduped.append(event)
    return deduped


def build_queue_events(result: dict[str, Any]) -> list[dict[str, Any]]:
    """Normalize a watchdog result into platform-independent queue events."""
    board = str(result.get("board") or DEFAULT_BOARD)
    snapshot = result.get("snapshot") if isinstance(result.get("snapshot"), dict) else {}
    created_at = str(snapshot.get("checked_at") or _utc_now().isoformat())
    tasks = {
        item.get("task_id"): item
        for item in snapshot.get("tasks", [])
        if isinstance(item, dict) and item.get("task_id")
    }
    events: list[dict[str, Any]] = []

    current = result.get("current_task")
    if isinstance(current, dict) and current.get("task_id"):
        task = tasks.get(current["task_id"], {})
        progress = current.get("progress") or task.get("progress")
        events.append(_queue_event(
            "task_started",
            board=board,
            created_at=created_at,
            task_id=current["task_id"],
            title=current.get("title") or task.get("title"),
            status=task.get("status") or "running",
            progress=progress,
            message=f"Task is running: {current.get('title') or current['task_id']}",
        ))
        if progress and int(progress.get("total") or 0) > 0:
            events.append(_queue_event(
                "progress_changed",
                board=board,
                created_at=created_at,
                task_id=current["task_id"],
                title=current.get("title") or task.get("title"),
                status=task.get("status") or "running",
                progress=progress,
                message=f"Progress is {progress.get('bar')}",
            ))

    for item in result.get("scheduled_ready_candidates", []) or []:
        if not isinstance(item, dict):
            continue
        events.append(_queue_event(
            "scheduled_due",
            board=board,
            created_at=created_at,
            task_id=item.get("task_id"),
            title=item.get("title"),
            status=item.get("status"),
            progress=item.get("progress"),
            message=f"Scheduled task is due: {item.get('title') or item.get('task_id')}",
        ))

    candidate = result.get("dispatch_candidate")
    if isinstance(candidate, dict) and candidate.get("task_id"):
        task = tasks.get(candidate["task_id"], {})
        events.append(_queue_event(
            "dispatch_candidate",
            board=board,
            created_at=created_at,
            task_id=candidate["task_id"],
            title=candidate.get("title") or task.get("title"),
            status=task.get("status") or "ready",
            progress=task.get("progress"),
            message=f"Ready dispatch candidate: {candidate.get('title') or candidate['task_id']}",
        ))

    for item in snapshot.get("stale", []) or []:
        if not isinstance(item, dict):
            continue
        events.append(_queue_event(
            "stale_detected",
            board=board,
            created_at=created_at,
            severity="warning",
            task_id=item.get("task_id"),
            title=item.get("title"),
            status=item.get("status") or "running",
            progress=item.get("progress"),
            message=f"Running task is stale: {item.get('title') or item.get('task_id')}",
            requires_user=True,
        ))

    for item in tasks.values():
        progress = item.get("progress") or {}
        if item.get("status") == "blocked":
            events.append(_queue_event(
                "blocked_detected",
                board=board,
                created_at=created_at,
                severity="warning",
                task_id=item.get("task_id"),
                title=item.get("title"),
                status=item.get("status"),
                progress=progress,
                message=f"Task is blocked: {item.get('title') or item.get('task_id')}",
                requires_user=True,
            ))
        if (
            int(progress.get("total") or 0) > 0
            and int(progress.get("completed") or 0) == int(progress.get("total") or 0)
            and item.get("status") != "done"
        ):
            events.append(_queue_event(
                "task_completed_candidate",
                board=board,
                created_at=created_at,
                task_id=item.get("task_id"),
                title=item.get("title"),
                status=item.get("status"),
                progress=progress,
                message=f"Acceptance criteria complete: {item.get('title') or item.get('task_id')}",
            ))

    for need in result.get("needs_user", []) or []:
        if not isinstance(need, dict):
            continue
        task_id = need.get("task_id")
        task = tasks.get(task_id, {})
        message = str(need.get("reason") or need.get("detail") or "User decision needed")
        events.append(_queue_event(
            "needs_user",
            board=board,
            created_at=created_at,
            severity="warning",
            task_id=task_id,
            title=task.get("title"),
            status=task.get("status"),
            progress=task.get("progress"),
            message=message,
            requires_user=True,
        ))

    if result.get("inspector_error"):
        message = f"Watchdog inspector error: {result['inspector_error']}"
        events.append(_queue_event(
            "watchdog_error",
            board=board,
            created_at=created_at,
            severity="warning",
            message=message,
            requires_user=True,
        ))

    for action in result.get("actions_applied", []) or []:
        if not isinstance(action, dict):
            continue
        task_id = action.get("task_id")
        task = tasks.get(task_id, {})
        if action.get("action") == "dispatch":
            events.append(_queue_event(
                "dispatch_started",
                board=board,
                created_at=created_at,
                task_id=task_id,
                title=task.get("title"),
                status="running",
                progress=task.get("progress"),
                message=f"Dispatch started: {task.get('title') or task_id}",
            ))
        elif action.get("action") == "promote_scheduled_due":
            events.append(_queue_event(
                "task_promoted",
                board=board,
                created_at=created_at,
                task_id=task_id,
                title=task.get("title"),
                status=action.get("status") or task.get("status"),
                progress=task.get("progress"),
                message=f"Scheduled task promoted: {task.get('title') or task_id}",
            ))

    return _dedupe_events(events)


def filter_reportable_events(
    events: list[dict[str, Any]],
    policy: Optional[dict[str, Any]] = None,
) -> list[dict[str, Any]]:
    """Return events that should be shown by reporters.

    This remains the first-stage reporter filter. Persistent throttle is
    applied separately by ``filter_throttled_events``.
    """
    policy = policy or {}
    reportable_types = set(policy.get("types") or REPORTABLE_EVENT_TYPES)
    include_progress = bool(policy.get("include_progress", True))
    seen: set[str] = set()
    filtered: list[dict[str, Any]] = []
    for event in events or []:
        if not isinstance(event, dict):
            continue
        dedupe_key = str(event.get("dedupe_key") or "")
        if dedupe_key and dedupe_key in seen:
            continue
        if dedupe_key:
            seen.add(dedupe_key)
        event_type = str(event.get("type") or "")
        severity = str(event.get("severity") or "info")
        progress = event.get("progress") if isinstance(event.get("progress"), dict) else {}
        reportable = (
            severity in {"warning", "error"}
            or bool(event.get("requires_user"))
            or event_type in reportable_types
            or (
                include_progress
                and event_type == "progress_changed"
                and int(progress.get("percent") or 0) > 0
            )
        )
        if reportable:
            filtered.append(event)
    return filtered


def _report_state_path(path: Optional[str] = None) -> Path:
    cfg = _queue_config()
    raw = path or cfg["report_state_path"]
    state_path = Path(str(raw)).expanduser()
    if not state_path.is_absolute():
        try:
            from hermes_constants import get_hermes_home

            state_path = get_hermes_home() / state_path
        except Exception:
            state_path = Path.cwd() / state_path
    return state_path


def load_queue_report_state(path: Optional[str] = None) -> dict[str, Any]:
    state_path = _report_state_path(path)
    if not state_path.exists():
        return {"version": 1, "events": {}}
    try:
        data = json.loads(state_path.read_text(encoding="utf-8"))
    except Exception:
        return {"version": 1, "events": {}}
    if not isinstance(data, dict):
        return {"version": 1, "events": {}}
    events = data.get("events")
    if not isinstance(events, dict):
        data["events"] = {}
    data.setdefault("version", 1)
    return data


def save_queue_report_state(state: dict[str, Any], path: Optional[str] = None) -> None:
    state_path = _report_state_path(path)
    state_path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(state, ensure_ascii=False, indent=2, sort_keys=True)
    tmp = state_path.with_name(f".{state_path.name}.{os.getpid()}.tmp")
    tmp.write_text(payload + "\n", encoding="utf-8")
    tmp.replace(state_path)


@contextlib.contextmanager
def _queue_report_state_lock(path: Optional[str] = None, *, write_owner: bool = True):
    cfg = _queue_config()
    if not cfg["report_state_lock_enabled"]:
        yield _lock_meta(enabled=False, acquired=False)
        return
    try:
        with QueueFileLock(
            _report_state_lock_path(path),
            timeout=float(
                _REPORT_STATE_LOCK_TIMEOUT_OVERRIDE
                if _REPORT_STATE_LOCK_TIMEOUT_OVERRIDE is not None
                else cfg["report_state_lock_timeout"]
            ),
            stale_after=max(int(float(cfg["report_state_lock_timeout"]) * 10), 10),
            write_owner=write_owner,
        ):
            yield _lock_meta(enabled=True, acquired=True)
    except QueueLockError as exc:
        raise QueueLockError("queue reporter throttle state is locked") from exc


def _event_message_hash(event: dict[str, Any]) -> str:
    message = _redact_text(event.get("message") or "", limit=1000)
    return hashlib.sha256(message.encode("utf-8")).hexdigest()[:16]


def _event_percent(event: dict[str, Any]) -> Optional[int]:
    progress = event.get("progress") if isinstance(event.get("progress"), dict) else {}
    if "percent" not in progress:
        return None
    try:
        return int(progress.get("percent") or 0)
    except (TypeError, ValueError):
        return None


def _throttle_window_for(event: dict[str, Any], policy: Optional[dict[str, Any]] = None) -> int:
    policy = policy or {}
    event_type = str(event.get("type") or "")
    if event_type == "watchdog_error":
        return int(policy.get("error_window") or _queue_config()["report_error_throttle_window"])
    if event_type in REPORT_THROTTLE_WINDOWS:
        return int(REPORT_THROTTLE_WINDOWS[event_type])
    return int(policy.get("window") or _queue_config()["report_throttle_window"])


def filter_throttled_events(
    events: list[dict[str, Any]],
    *,
    state: Optional[dict[str, Any]] = None,
    now: Optional[float] = None,
    policy: Optional[dict[str, Any]] = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Apply persistent dedupe/throttle state after reportable filtering."""
    state = state or {"events": {}}
    stored = state.get("events") if isinstance(state.get("events"), dict) else {}
    now_ts = float(now if now is not None else time.time())
    allowed: list[dict[str, Any]] = []
    throttled: list[dict[str, Any]] = []
    progress_delta = int(
        (policy or {}).get(
            "progress_delta_threshold",
            _queue_config()["report_progress_delta_threshold"],
        )
        or 0
    )

    for event in events or []:
        if not isinstance(event, dict):
            continue
        dedupe_key = str(event.get("dedupe_key") or "")
        prior = stored.get(dedupe_key) if dedupe_key else None
        if not isinstance(prior, dict):
            allowed.append(event)
            continue

        event_type = str(event.get("type") or "")
        last_reported = float(prior.get("last_reported_at") or 0)
        age = max(0.0, now_ts - last_reported)
        window = _throttle_window_for(event, policy)
        reason = ""

        if event_type == "progress_changed":
            current_percent = _event_percent(event)
            prior_percent = prior.get("last_percent")
            try:
                prior_percent = int(prior_percent) if prior_percent is not None else None
            except (TypeError, ValueError):
                prior_percent = None
            if current_percent is not None and prior_percent is not None:
                if abs(current_percent - prior_percent) > max(progress_delta, 0):
                    allowed.append(event)
                    continue
                reason = "progress percent unchanged within threshold"
        elif event_type in REPORT_ONCE_EVENT_TYPES:
            reason = "event already reported once"

        if not reason and age < window:
            reason = f"reported within throttle window ({int(age)}s/{window}s)"

        if reason:
            throttled_event = dict(event)
            throttled_event["throttle"] = {
                "suppressed": True,
                "reason": reason,
                "last_reported_at": prior.get("last_reported_iso"),
                "window_seconds": window,
            }
            throttled.append(throttled_event)
        else:
            allowed.append(event)
    return allowed, throttled


def update_queue_report_state(
    state: dict[str, Any],
    events: list[dict[str, Any]],
    *,
    now: Optional[float] = None,
) -> dict[str, Any]:
    updated = dict(state or {})
    stored = dict(updated.get("events") or {})
    now_ts = float(now if now is not None else time.time())
    now_iso = datetime.fromtimestamp(now_ts, timezone.utc).isoformat()
    for event in events or []:
        if not isinstance(event, dict):
            continue
        dedupe_key = str(event.get("dedupe_key") or "")
        if not dedupe_key:
            continue
        stored[dedupe_key] = {
            "dedupe_key": dedupe_key,
            "event_type": str(event.get("type") or ""),
            "board": event.get("board"),
            "task_id": event.get("task_id"),
            "last_reported_at": now_ts,
            "last_reported_iso": now_iso,
            "last_percent": _event_percent(event),
            "last_message_hash": _event_message_hash(event),
        }
    updated["version"] = 1
    updated["events"] = stored
    updated["updated_at"] = now_iso
    return updated


def apply_queue_report_throttle(
    events: list[dict[str, Any]],
    *,
    dry_run: bool = False,
    state_path: Optional[str] = None,
    now: Optional[float] = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, Any], dict[str, Any]]:
    meta = {
        "enabled": True,
        "state_path": str(_report_state_path(state_path)),
        "write_enabled": not dry_run,
        "lock_enabled": _queue_config()["report_state_lock_enabled"],
        "lock_acquired": False,
    }
    try:
        with _queue_report_state_lock(state_path, write_owner=not dry_run) as lock_meta:
            state = load_queue_report_state(state_path)
            allowed, throttled = filter_throttled_events(events, state=state, now=now)
            meta.update(lock_meta)
            meta["dry_run"] = bool(dry_run)
    except QueueLockError as exc:
        state = {"version": 1, "events": {}}
        allowed = []
        throttled = []
        meta["lock_error"] = _safe_error(exc)
        meta["write_enabled"] = False
        meta["reason"] = "report throttle state locked; reports skipped"
    return allowed, throttled, state, meta


def _event_icon(event: dict[str, Any]) -> str:
    if event.get("severity") == "error":
        return "!"
    if event.get("severity") == "warning" or event.get("requires_user"):
        return "!"
    return {
        "dispatch_started": ">",
        "task_started": ">",
        "scheduled_due": "*",
        "task_promoted": "^",
        "progress_changed": "%",
    }.get(str(event.get("type") or ""), "-")


def render_discord_queue_events(events: list[dict[str, Any]]) -> str:
    reportable = filter_reportable_events(events)
    lines = ["[Hermes Queue]", "", f"Status changes: {len(reportable)}"]
    for idx, event in enumerate(reportable[:10], start=1):
        progress = event.get("progress") if isinstance(event.get("progress"), dict) else {}
        lines.extend([
            "",
            f"{idx}. {_event_icon(event)} {event.get('type')}",
            f"Task: {_redact_text(event.get('title') or event.get('task_id') or '-', limit=160)}",
            f"Status: {_redact_text(event.get('status') or '-', limit=80)}",
        ])
        if progress.get("bar"):
            lines.append(f"Progress: {_redact_text(progress.get('bar'), limit=80)}")
        message = _redact_text(event.get("message"), limit=240)
        if message:
            lines.append(f"Message: {message}")
    if len(reportable) > 10:
        lines.append(f"\n... {len(reportable) - 10} more event(s)")
    return "\n".join(lines)[:3800]


def render_dashboard_queue_events(events: list[dict[str, Any]]) -> dict[str, Any]:
    reportable = filter_reportable_events(events)
    warnings = sum(1 for event in reportable if event.get("severity") == "warning")
    errors = sum(1 for event in reportable if event.get("severity") == "error")
    requires_user = sum(1 for event in reportable if event.get("requires_user"))
    board = next((event.get("board") for event in reportable if event.get("board")), None)
    return {
        "type": "hermes_queue_events",
        "board": board or DEFAULT_BOARD,
        "summary": {
            "total_events": len(reportable),
            "warnings": warnings,
            "errors": errors,
            "requires_user": requires_user,
        },
        "events": reportable,
    }


def build_queue_report_payload(
    events: list[dict[str, Any]],
    *,
    apply_persistent_throttle: bool = False,
    dry_run: bool = False,
    state_path: Optional[str] = None,
) -> dict[str, Any]:
    reportable = filter_reportable_events(events)
    throttled: list[dict[str, Any]] = []
    persistent_meta = {
        "enabled": False,
        "state_path": str(_report_state_path(state_path)),
        "write_enabled": False,
    }
    if apply_persistent_throttle:
        reportable, throttled, _state, persistent_meta = apply_queue_report_throttle(
            reportable,
            dry_run=dry_run,
            state_path=state_path,
        )
    dashboard_payload = render_dashboard_queue_events(reportable)
    payload = {
        "reportable_count": len(reportable),
        "throttled_count": len(throttled),
        "discord_preview": render_discord_queue_events(reportable),
        "dashboard_payload": dashboard_payload,
        "events": reportable,
        "throttled_events": throttled,
        "persistent_throttle": persistent_meta,
        "throttle": {
            "scope": "persistent" if apply_persistent_throttle else "in_result",
            "dedupe": "dedupe_key",
            "persistent": bool(apply_persistent_throttle),
        },
    }
    return payload


def build_queue_event_report(events: list[dict[str, Any]], format: str = "text") -> Any:
    if format == "discord":
        return render_discord_queue_events(events)
    if format == "dashboard":
        return render_dashboard_queue_events(events)
    if format == "payload":
        return build_queue_report_payload(events)
    if format != "text":
        raise ValueError("format must be one of text, discord, dashboard, payload")
    return render_discord_queue_events(events)


def _refresh_queue_report(result: dict[str, Any], *, dry_run: bool = False) -> None:
    result["report"] = build_queue_report_payload(
        result.get("events") if isinstance(result.get("events"), list) else [],
        apply_persistent_throttle=True,
        dry_run=dry_run,
    )


def _mark_queue_report_state_updated(result: dict[str, Any]) -> bool:
    report = result.get("report") if isinstance(result.get("report"), dict) else {}
    events = report.get("events") if isinstance(report.get("events"), list) else []
    if not events:
        report["state_updated"] = False
        result["report"] = report
        return False
    meta = report.get("persistent_throttle") if isinstance(report.get("persistent_throttle"), dict) else {}
    state_path = meta.get("state_path")
    try:
        with _queue_report_state_lock(state_path, write_owner=True) as lock_meta:
            state = load_queue_report_state(state_path)
            save_queue_report_state(update_queue_report_state(state, events), state_path)
            meta.update(lock_meta)
    except QueueLockError as exc:
        meta["lock_error"] = _safe_error(exc)
        report["persistent_throttle"] = meta
        report["state_updated"] = False
        result["report"] = report
        result["events"] = list(result.get("events") or []) + [
            _queue_event(
                "watchdog_error",
                board=result.get("board") or DEFAULT_BOARD,
                created_at=_utc_now().isoformat(),
                severity="error",
                message="Queue reporter throttle state update skipped",
                requires_user=True,
            )
        ]
        return False
    report["persistent_throttle"] = meta
    report["state_updated"] = True
    result["report"] = report
    return True


def send_discord_queue_report(message: str) -> dict[str, Any]:
    """Send via the existing send_message tool, returning a sanitized status."""
    try:
        from tools.send_message_tool import send_message_tool

        raw = send_message_tool({"action": "send", "target": "discord", "message": message})
        data = json.loads(raw) if isinstance(raw, str) else {}
    except Exception as exc:
        return {"success": False, "error": _safe_error(exc)}
    if isinstance(data, dict) and data.get("success"):
        return {"success": True}
    return {"success": False, "error": _safe_error((data or {}).get("error") or "Discord send failed")}


def _maybe_notify_discord(
    result: dict[str, Any],
    *,
    notify_discord: bool = False,
    dry_run: bool = False,
    sender=None,
) -> bool:
    report = result.get("report") if isinstance(result.get("report"), dict) else {}
    report["sent_discord"] = False
    if not notify_discord or dry_run:
        result["report"] = report
        return False
    message = str(report.get("discord_preview") or "").strip()
    if not message or int(report.get("reportable_count") or 0) <= 0:
        result["report"] = report
        return False
    send_fn = sender or send_discord_queue_report
    status = send_fn(message)
    if isinstance(status, dict) and status.get("success"):
        report["sent_discord"] = True
        result["report"] = report
        return True
    report["discord_error"] = _safe_error((status or {}).get("error") if isinstance(status, dict) else "Discord send failed")
    result["events"] = list(result.get("events") or []) + [
        _queue_event(
            "watchdog_error",
            board=result.get("board") or DEFAULT_BOARD,
            created_at=_utc_now().isoformat(),
            severity="error",
            message="Discord queue report delivery failed",
            requires_user=True,
        )
    ]
    result["report"] = report
    return False


def load_inspector_prompt(path: Optional[str] = None) -> str:
    return resolve_inspector_prompt_path(path).read_text(encoding="utf-8")


def resolve_inspector_prompt_path(path: Optional[str] = None) -> Path:
    cfg = _queue_config()
    prompt_path = Path(path or cfg["codex_inspector_prompt_path"])
    if not prompt_path.is_absolute():
        prompt_path = Path.cwd() / prompt_path
    return prompt_path


def resolve_inspector_schema_path(path: Optional[str] = None) -> Path:
    if path:
        schema_path = Path(path)
    else:
        schema_path = resolve_inspector_prompt_path().with_suffix(".schema.json")
    if not schema_path.is_absolute():
        schema_path = Path.cwd() / schema_path
    return schema_path


def load_inspector_schema(path: Optional[str] = None) -> dict[str, Any]:
    schema_path = resolve_inspector_schema_path(path)
    return json.loads(schema_path.read_text(encoding="utf-8"))


def _schema_type_matches(value: Any, expected: Any) -> bool:
    if isinstance(expected, list):
        return any(_schema_type_matches(value, item) for item in expected)
    if expected == "object":
        return isinstance(value, dict)
    if expected == "array":
        return isinstance(value, list)
    if expected == "string":
        return isinstance(value, str)
    if expected == "boolean":
        return isinstance(value, bool)
    if expected == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if expected == "null":
        return value is None
    return True


def _schema_error(
    message: str,
    *,
    path: str,
    kind: str,
) -> InspectorError:
    return InspectorError(
        "inspector response failed schema validation",
        failure_stage="schema_validation",
        error_code="codex_schema_validation_failed",
        diagnostics={
            "schema_error_path": path,
            "schema_error_kind": kind,
            "schema_error_message_sanitized": message,
        },
    )


def _validate_json_schema_subset(value: Any, schema: dict[str, Any], path: str = "$") -> None:
    expected_type = schema.get("type")
    if expected_type is not None and not _schema_type_matches(value, expected_type):
        raise _schema_error(f"{path} expected type {expected_type}", path=path, kind="wrong_type")
    if "const" in schema and value != schema["const"]:
        raise _schema_error(f"{path} expected constant", path=path, kind="const_mismatch")
    if "enum" in schema and value not in schema["enum"]:
        raise _schema_error(f"{path} enum mismatch", path=path, kind="enum_mismatch")
    if isinstance(value, dict):
        required = schema.get("required") or []
        missing = [name for name in required if name not in value]
        if missing:
            raise _schema_error(
                f"{path} missing required field(s): {', '.join(missing)}",
                path=path,
                kind="missing_required",
            )
        properties = schema.get("properties") or {}
        if schema.get("additionalProperties") is False:
            extra = sorted(set(value) - set(properties))
            if extra:
                raise _schema_error(
                    f"{path} has unexpected field(s): {', '.join(extra)}",
                    path=path,
                    kind="additional_property",
                )
        for key, subschema in properties.items():
            if key in value and isinstance(subschema, dict):
                _validate_json_schema_subset(value[key], subschema, f"{path}.{key}")
    if isinstance(value, list):
        item_schema = schema.get("items")
        if isinstance(item_schema, dict):
            for index, item in enumerate(value):
                _validate_json_schema_subset(item, item_schema, f"{path}[{index}]")


def validate_inspector_response_schema(response: dict[str, Any], *, schema_path: Optional[str] = None) -> dict[str, Any]:
    schema = load_inspector_schema(schema_path)
    _validate_json_schema_subset(response, schema)
    return response


def _balanced_json_object_candidates(text: str) -> list[str]:
    candidates: list[str] = []
    in_string = False
    escape = False
    depth = 0
    start: Optional[int] = None
    for index, char in enumerate(text or ""):
        if in_string:
            if escape:
                escape = False
            elif char == "\\":
                escape = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
            continue
        if char == "{":
            if depth == 0:
                start = index
            depth += 1
        elif char == "}" and depth:
            depth -= 1
            if depth == 0 and start is not None:
                candidates.append(text[start:index + 1])
                start = None
    return candidates


def _json_fence_candidates(text: str) -> list[str]:
    return [
        match.group(1).strip()
        for match in re.finditer(r"```(?:json|JSON)?\s*(\{.*?\})\s*```", text or "", re.S)
    ]


def _json_fence_block_candidates(text: str) -> list[str]:
    return [
        match.group(1).strip()
        for match in re.finditer(r"```(?:json|JSON)?\s*(.*?)\s*```", text or "", re.S)
        if match.group(1).strip().startswith("{")
    ]


def _json_extract_diagnostics(text: str, *, source: str) -> dict[str, Any]:
    stripped = (text or "").strip()
    return {
        f"{source}_len": len(text or ""),
        f"{source}_starts_with_json": stripped.startswith("{"),
        f"{source}_ends_with_json": stripped.endswith("}"),
    }


def extract_inspector_json_text(text: str) -> tuple[str, dict[str, Any]]:
    diagnostics = _json_extract_diagnostics(text, source="output")
    stripped = (text or "").strip()
    if not stripped:
        diagnostics.update({"json_candidate_found": False})
        raise InspectorError(
            "codex inspector output was empty",
            failure_stage="empty_output",
            error_code="codex_empty_stdout",
            diagnostics=diagnostics,
        )
    candidates: list[tuple[str, str]] = []
    try:
        parsed = json.loads(stripped)
        if isinstance(parsed, dict):
            diagnostics.update({
                "json_candidate_found": True,
                "json_candidate_source": "whole_output",
                "json_candidate_len": len(stripped),
                "json_candidate_count": 1,
            })
            return stripped, diagnostics
    except json.JSONDecodeError:
        pass
    seen_candidates: set[str] = set()
    for source, candidate_list in (
        ("markdown_json_fence", _json_fence_candidates(stripped)),
        ("markdown_json_fence", _json_fence_block_candidates(stripped)),
        ("embedded_object", _balanced_json_object_candidates(stripped)),
    ):
        for candidate in candidate_list:
            if candidate not in seen_candidates:
                seen_candidates.add(candidate)
                candidates.append((source, candidate))
    if stripped.startswith("{") and stripped not in seen_candidates:
        candidates.insert(0, ("whole_output", stripped))
    diagnostics["json_candidate_count"] = len(candidates)
    parsed_candidates: list[tuple[str, dict[str, Any], str]] = []
    malformed_found = False
    for source, candidate in candidates:
        try:
            parsed = json.loads(candidate)
        except json.JSONDecodeError:
            malformed_found = True
            continue
        if isinstance(parsed, dict):
            parsed_candidates.append((candidate, parsed, source))
    if parsed_candidates:
        selected = next(
            ((candidate, parsed, source) for candidate, parsed, source in parsed_candidates if parsed.get("inspector")),
            parsed_candidates[-1],
        )
        diagnostics.update({
            "json_candidate_found": True,
            "json_candidate_len": len(selected[0]),
            "json_candidate_source": selected[2],
            "json_candidate_has_inspector": bool(selected[1].get("inspector")),
        })
        return selected[0], diagnostics
    if "{" in stripped and not candidates:
        malformed_found = True
    diagnostics.update({"json_candidate_found": False, "malformed_json_candidate_found": malformed_found})
    raise InspectorError(
        "codex inspector JSON object not found",
        failure_stage="json_parse" if malformed_found else "json_extract",
        error_code="codex_json_parse_failed" if malformed_found else "codex_json_not_found",
        diagnostics=diagnostics,
    )


def _inspector_status(
    *,
    enabled: bool,
    provider: str = "none",
    actual_codex_invoked: bool = False,
    external_call_allowed: bool = False,
    prompt_path: Optional[str] = None,
    schema_path: Optional[str] = None,
    schema_enforced: bool = False,
    response_parsed: bool = False,
    response_validated: bool = False,
    failure_stage: str = "none",
    error_code: str = "none",
    exit_code: Optional[int] = None,
    sanitized_diagnostics: Optional[dict[str, Any]] = None,
    command_shape: Optional[dict[str, Any]] = None,
    error: Optional[str] = None,
) -> dict[str, Any]:
    return {
        "enabled": bool(enabled),
        "provider": provider,
        "actual_codex_invoked": bool(actual_codex_invoked),
        "external_call_allowed": bool(external_call_allowed),
        "prompt_path": prompt_path,
        "schema_path": schema_path,
        "schema_enforced": bool(schema_enforced),
        "response_parsed": bool(response_parsed),
        "response_validated": bool(response_validated),
        "failure_stage": failure_stage,
        "error_code": error_code,
        "exit_code": exit_code,
        "sanitized_diagnostics": sanitized_diagnostics or {},
        "command_shape": command_shape or {},
        "error": error,
    }


def build_inspector_messages(snapshot: dict[str, Any], *, prompt: Optional[str] = None) -> list[dict[str, str]]:
    """Build a JSON-only inspector request without exposing task bodies."""
    system_prompt = prompt if prompt is not None else load_inspector_prompt()
    payload = {
        "board": snapshot.get("board"),
        "mode": snapshot.get("mode"),
        "checked_at": snapshot.get("checked_at"),
        "counts": snapshot.get("counts", {}),
        "scheduled": snapshot.get("scheduled", 0),
        "running": snapshot.get("running", []),
        "ready": snapshot.get("ready", [])[:5],
        "scheduled_ready": snapshot.get("scheduled_ready", [])[:5],
        "stale": snapshot.get("stale", []),
    }
    return [
        {"role": "system", "content": system_prompt},
        {
            "role": "user",
            "content": (
                "Analyze this Hermes Kanban queue snapshot and return only the "
                "required JSON object.\n\n"
                + json.dumps(payload, ensure_ascii=False, sort_keys=True)
            ),
        },
    ]


def call_auxiliary_inspector(snapshot: dict[str, Any]) -> dict[str, Any]:
    """Call the Hermes auxiliary LLM and parse the inspector JSON."""
    from agent.auxiliary_client import call_llm

    response = call_llm(
        task="kanban_heartbeat_inspector",
        messages=build_inspector_messages(snapshot),
        temperature=0,
        max_tokens=1600,
    )
    content = response.choices[0].message.content
    if not isinstance(content, str):
        raise ValueError("inspector returned non-text content")
    return parse_codex_inspector_json(content)


def _codex_command_shape(timeout: float) -> dict[str, Any]:
    return {
        "uses_exec": True,
        "uses_output_schema": True,
        "uses_ephemeral": True,
        "passes_prompt_via_stdin": True,
        "timeout_sec": timeout,
    }


def _hermes_home() -> Path:
    try:
        from hermes_constants import get_hermes_home

        return Path(get_hermes_home())
    except Exception:
        return Path(os.environ.get("HERMES_HOME") or Path.home() / ".hermes")


def _prepend_path_entry(env: dict[str, str], entry: Path) -> None:
    entry_text = str(entry)
    path = env.get("PATH") or ""
    parts = [part for part in path.split(os.pathsep) if part]
    if entry_text not in parts:
        env["PATH"] = os.pathsep.join([entry_text, *parts])


def _codex_subprocess_env() -> dict[str, str]:
    env = os.environ.copy()
    cfg = _queue_config()
    codex_home = str(cfg.get("codex_home") or "").strip()
    if codex_home:
        env["CODEX_HOME"] = str(Path(codex_home).expanduser())
    node_bin = _hermes_home() / "node" / "bin"
    if node_bin.exists():
        _prepend_path_entry(env, node_bin)
    return env


def _codex_env_presence(env: dict[str, str]) -> dict[str, Any]:
    path = env.get("PATH") or ""
    node_bin = str(_hermes_home() / "node" / "bin")
    return {
        "HOME_present": bool(env.get("HOME")),
        "CODEX_HOME_present": bool(env.get("CODEX_HOME")),
        "OPENAI_API_KEY_present": bool(env.get("OPENAI_API_KEY")),
        "CODEX_API_KEY_present": bool(env.get("CODEX_API_KEY")),
        "PATH_entries": len([part for part in path.split(os.pathsep) if part]),
        "hermes_node_bin_in_path": node_bin in path.split(os.pathsep),
    }


def _codex_auth_mode(env: dict[str, str]) -> str:
    if env.get("OPENAI_API_KEY") or env.get("CODEX_API_KEY"):
        return "api_key_env"
    if env.get("HOME") or env.get("CODEX_HOME"):
        return "cached_or_unknown"
    return "unknown"


def _find_codex_executable(env: dict[str, str]) -> tuple[Optional[str], str]:
    codex = shutil.which("codex", path=env.get("PATH") or None)
    if codex:
        return codex, "path"
    bundled = _hermes_home() / "node" / "bin" / "codex"
    if bundled.exists():
        return str(bundled), "hermes_node_bin"
    return None, "unknown"


def call_codex_exec_inspector(snapshot: dict[str, Any], *, timeout: float = 120.0) -> dict[str, Any]:
    """Call the Codex CLI explicitly and parse its JSON-only final response."""
    env = _codex_subprocess_env()
    codex, executable_source = _find_codex_executable(env)
    if not codex:
        raise InspectorError(
            "codex CLI not found",
            failure_stage="preflight",
            error_code="codex_cli_missing",
            diagnostics={
                "executable_found": False,
                "executable_source": executable_source,
                "env_presence": _codex_env_presence(env),
                "auth_mode": _codex_auth_mode(env),
            },
        )
    messages = build_inspector_messages(snapshot)
    schema_path = resolve_inspector_schema_path()
    prompt = "\n\n".join(
        f"{message['role'].upper()}:\n{message['content']}"
        for message in messages
    )
    argv = [
        codex,
        "exec",
        "--sandbox",
        "read-only",
        "--ephemeral",
        "--skip-git-repo-check",
        "--output-schema",
        str(schema_path),
        "--output-last-message",
        "",
        "-",
    ]
    with tempfile.NamedTemporaryFile("r+", encoding="utf-8", suffix=".json") as out:
        argv[-2] = out.name
        try:
            proc = subprocess.run(
                argv,
                input=prompt,
                text=True,
                capture_output=True,
                timeout=timeout,
                check=False,
                env=env,
            )
        except subprocess.TimeoutExpired as exc:
            raise InspectorError(
                "codex exec timed out",
                failure_stage="timeout",
                error_code="codex_timeout",
                diagnostics={
                    "timeout_sec": timeout,
                    "stdout_len": len(exc.stdout or ""),
                    "stderr_len": len(exc.stderr or ""),
                    "command_shape": _codex_command_shape(timeout),
                    "executable_found": True,
                    "executable_source": executable_source,
                    "env_presence": _codex_env_presence(env),
                    "auth_mode": _codex_auth_mode(env),
                },
            ) from exc
        out.seek(0)
        last_message = out.read()
    stdout = proc.stdout or ""
    stderr = proc.stderr or ""
    diagnostics = {
        "exit_code": proc.returncode,
        "stdout_len": len(stdout),
        "stderr_len": len(stderr),
        "last_message_len": len(last_message or ""),
        "stderr_error_class": _classify_stderr(stderr),
        "command_shape": _codex_command_shape(timeout),
        "executable_found": True,
        "executable_source": executable_source,
        "env_presence": _codex_env_presence(env),
        "auth_mode": _codex_auth_mode(env),
    }
    if proc.returncode != 0:
        code = "codex_auth_failed" if diagnostics["stderr_error_class"] == "auth" else "codex_nonzero_exit"
        raise InspectorError(
            "codex exec exited nonzero",
            failure_stage="codex_exec",
            error_code=code,
            exit_code=proc.returncode,
            diagnostics=diagnostics,
        )
    combined = "\n".join(part for part in (last_message, stdout) if part)
    diagnostics.update(_json_extract_diagnostics(combined, source="output"))
    try:
        content, extract_diag = extract_inspector_json_text(combined)
    except InspectorError as exc:
        exc.diagnostics = {**diagnostics, **exc.diagnostics}
        exc.exit_code = proc.returncode
        raise
    try:
        return parse_codex_inspector_json(content)
    except InspectorError as exc:
        exc.diagnostics = {**diagnostics, **extract_diag, **exc.diagnostics}
        exc.exit_code = proc.returncode
        raise


def call_codex_inspector(snapshot: dict[str, Any]) -> dict[str, Any]:
    """Backward-compatible alias for the auxiliary inspector path."""
    return call_auxiliary_inspector(snapshot)


def call_queue_inspector(snapshot: dict[str, Any], *, provider: str) -> dict[str, Any]:
    provider = (provider or "auxiliary").strip().lower().replace("-", "_")
    if provider == "auxiliary":
        return call_auxiliary_inspector(snapshot)
    if provider == "codex_exec":
        return call_codex_exec_inspector(snapshot)
    if provider == "codex_mcp":
        raise RuntimeError("codex_mcp inspector provider is not implemented")
    raise ValueError(f"unsupported inspector provider: {provider}")


def render_queue_report(result: dict[str, Any]) -> str:
    """Render a concise queue report for CLI, comments, and gateway surfaces."""
    counts = result.get("counts", {}) if isinstance(result, dict) else {}
    current = result.get("current_task") if isinstance(result, dict) else None
    candidate = result.get("dispatch_candidate") if isinstance(result, dict) else None
    scheduled_ready = result.get("scheduled_ready_candidates") if isinstance(result, dict) else []
    inspector_result = result.get("inspector_result") if isinstance(result, dict) else None
    events = result.get("events") if isinstance(result.get("events"), list) else []
    progress = (current or {}).get("progress") if isinstance(current, dict) else None
    next_action = "hold"
    event_by_type = {
        str(event.get("type")): event
        for event in events
        if isinstance(event, dict) and event.get("type")
    }
    if "dispatch_started" in event_by_type:
        next_action = event_by_type["dispatch_started"].get("message") or "dispatch started"
    elif "task_promoted" in event_by_type:
        next_action = event_by_type["task_promoted"].get("message") or "scheduled task promoted"
    elif candidate:
        next_action = f"dispatch candidate: {candidate.get('title') or candidate.get('task_id')}"
    elif result.get("running_count"):
        next_action = "hold: running task exists"
    elif scheduled_ready:
        first = scheduled_ready[0]
        next_action = f"scheduled ready candidate: {first.get('title') or first.get('task_id')}"

    lines = [
        "[Hermes Queue]",
        "",
        f"Total: {result.get('checked_cards', 0)}",
        f"Scheduled: {result.get('scheduled', 0)}",
        f"Triage: {counts.get('triage', 0)}",
        f"Todo/Ready: {counts.get('todo', 0) + counts.get('ready', 0)}",
        f"Running: {result.get('running_count', 0)}",
        f"Blocked: {counts.get('blocked', 0)}",
        f"Done: {counts.get('done', 0)}",
        "",
        "Current task:",
        (current or {}).get("title") or "-",
        f"Progress: {(progress or {}).get('bar') or '-'}",
        f"Status: {'running' if current else '-'}",
        f"Last heartbeat: {(result.get('snapshot', {}).get('running') or [{}])[0].get('last_heartbeat_at') or '-'}",
        f"Next action: {next_action}",
    ]
    if events:
        lines.extend(["", "Events:"])
        for event in filter_reportable_events(events)[:5]:
            lines.append(f"- {event.get('type')}: {_redact_text(event.get('message'), limit=240)}")
    if inspector_result and inspector_result.get("report"):
        lines.extend(["", "Inspector report:", str(inspector_result["report"])[:1000]])
    if result.get("inspector_error"):
        lines.extend(["", "Inspector warning:", str(result["inspector_error"])])
    return "\n".join(lines)


def _format_elapsed(seconds: Optional[int]) -> str:
    if seconds is None or seconds < 0:
        return "-"
    if seconds < 60:
        return f"{seconds}s"
    minutes = seconds // 60
    if minutes < 60:
        return f"{minutes}m"
    hours = minutes // 60
    if hours < 48:
        return f"{hours}h {minutes % 60}m"
    return f"{hours // 24}d {hours % 24}h"


def _recent_log_lines(task_id: str, *, board: str, limit: int = 3) -> list[str]:
    try:
        content = kb.read_worker_log(task_id, tail_bytes=4000, board=board)
    except Exception:
        return []
    if not content:
        return []
    lines: list[str] = []
    for raw in content.splitlines():
        text = raw.strip()
        if not text:
            continue
        if text.startswith(("Query:", "Session:", "Duration:", "Messages:")):
            continue
        if "Resume this session with:" in text:
            continue
        lines.append(_redact_text(text, limit=180))
    return lines[-limit:]


def _task_status_payload(
    conn,
    task: kb.Task,
    *,
    board: str,
    progress_bar_width: int,
    now: int,
    include_log: bool = False,
) -> dict[str, Any]:
    progress = calculate_progress(task.body, width=progress_bar_width)
    active = kb.active_run(conn, task.id)
    latest = kb.latest_run(conn, task.id)
    summary = kb.latest_summary(conn, task.id)
    run = active or latest
    started_at = int(task.started_at or (run.started_at if run else 0) or 0)
    payload = {
        "task_id": task.id,
        "title": task.title,
        "status": task.status,
        "assignee": task.assignee,
        "priority": task.priority,
        "progress": progress,
        "started_at": started_at or None,
        "elapsed": _format_elapsed(now - started_at) if started_at else "-",
        "last_heartbeat_at": task.last_heartbeat_at or (run.last_heartbeat_at if run else None),
        "run_id": run.id if run else None,
        "run_status": run.status if run else None,
        "run_outcome": run.outcome if run else None,
        "latest_summary": _redact_text(summary, limit=500) if summary else None,
    }
    if include_log:
        payload["recent_log"] = _recent_log_lines(task.id, board=board)
    return payload


def build_queue_status_payload(
    *,
    board: Optional[str] = None,
    progress_bar_width: Optional[int] = None,
    include_log: bool = True,
) -> dict[str, Any]:
    """Return a read-only queue status payload for Discord/CLI surfaces."""
    cfg = _queue_config()
    resolved_board = board or kb.get_current_board()
    width = int(progress_bar_width or cfg["progress_bar_width"])
    now = int(time.time())
    with kb.connect(board=resolved_board) as conn:
        tasks = kb.list_tasks(conn, include_archived=False)
        counts: dict[str, int] = {}
        for task in tasks:
            counts[task.status] = counts.get(task.status, 0) + 1
        running = [t for t in tasks if t.status == "running"]
        ready = [t for t in tasks if t.status == "ready" and t.assignee]
        blocked = [t for t in tasks if t.status == "blocked"]
        running.sort(key=lambda t: (-(t.priority or 0), t.created_at or 0))
        ready.sort(key=lambda t: (-(t.priority or 0), t.created_at or 0))
        board_meta = kb.read_board_metadata(resolved_board)
        current = (
            _task_status_payload(
                conn,
                running[0],
                board=resolved_board,
                progress_bar_width=width,
                now=now,
                include_log=include_log,
            )
            if running else None
        )
        next_task = (
            _task_status_payload(
                conn,
                ready[0],
                board=resolved_board,
                progress_bar_width=width,
                now=now,
                include_log=False,
            )
            if ready else None
        )
    return {
        "ok": True,
        "board": resolved_board,
        "board_name": board_meta.get("name") or resolved_board,
        "checked_at": datetime.fromtimestamp(now, tz=timezone.utc).isoformat(),
        "counts": counts,
        "total": sum(counts.values()),
        "running_count": len(running),
        "ready_count": len(ready),
        "blocked_count": len(blocked),
        "current_task": current,
        "next_task": next_task,
    }


def render_queue_status_report(payload: dict[str, Any]) -> str:
    counts = payload.get("counts") or {}
    current = payload.get("current_task")
    next_task = payload.get("next_task")
    lines = [
        "[Hermes Queue Status]",
        "",
        f"보드: {payload.get('board_name')} ({payload.get('board')})",
        (
            f"전체: {payload.get('total', 0)} | 진행 중: {payload.get('running_count', 0)} | "
            f"대기: {payload.get('ready_count', 0)} | 차단: {payload.get('blocked_count', 0)} | "
            f"완료: {counts.get('done', 0)}"
        ),
        "",
        "현재 작업:",
    ]
    if current:
        progress = current.get("progress") or {}
        progress_text = progress.get("bar") or "알 수 없음 (Acceptance Criteria 체크박스 없음)"
        lines.extend([
            f"{current.get('task_id')} — {_redact_text(current.get('title'), limit=140)}",
            f"상태: {current.get('status')} / 담당: {current.get('assignee') or '-'} / 실행 시간: {current.get('elapsed')}",
            f"진행률: {progress_text}",
        ])
        if current.get("latest_summary"):
            lines.append(f"최근 요약: {current.get('latest_summary')}")
        recent = current.get("recent_log") or []
        if recent:
            lines.append("최근 로그:")
            lines.extend(f"- {line}" for line in recent[-3:])
    else:
        lines.append("-")
    lines.extend(["", "다음 작업:"])
    if next_task:
        lines.append(
            f"{next_task.get('task_id')} — {_redact_text(next_task.get('title'), limit=140)}"
        )
    else:
        lines.append("-")
    return "\n".join(lines)


def queue_status_report(
    *,
    board: Optional[str] = None,
    progress_bar_width: Optional[int] = None,
    include_log: bool = True,
) -> str:
    return render_queue_status_report(
        build_queue_status_payload(
            board=board,
            progress_bar_width=progress_bar_width,
            include_log=include_log,
        )
    )


def _watchdog_dry_run_impl(
    *,
    board: Optional[str] = None,
    mode: Optional[str] = None,
    max_running: Optional[int] = None,
    progress_bar_width: Optional[int] = None,
    stale_after: Optional[int] = None,
    max_fail_count: Optional[int] = None,
    codex_inspector: bool = False,
    allow_external_inspector: bool = False,
    inspector_provider: Optional[str] = None,
    inspector_fn=None,
) -> dict[str, Any]:
    cfg = _queue_config()
    board = board or cfg["default_board"]
    mode = mode or cfg["default_mode"]
    max_running = int(max_running if max_running is not None else cfg["max_running"])
    progress_bar_width = int(
        progress_bar_width if progress_bar_width is not None else cfg["progress_bar_width"]
    )
    stale_after = int(stale_after if stale_after is not None else cfg["stale_after"])
    max_fail_count = int(max_fail_count if max_fail_count is not None else cfg["max_fail_count"])
    if mode not in QUEUE_MODES:
        raise ValueError(f"mode must be one of {sorted(QUEUE_MODES)}")
    if max_running < 1:
        raise ValueError("max_running must be >= 1")

    with kb.connect(board=board) as conn:
        tasks = kb.list_tasks(conn, include_archived=False)
        dispatch_result = kb.dispatch_once(conn, dry_run=True, max_spawn=max_running, board=board)

    snapshot = build_kanban_snapshot(
        tasks,
        board=board,
        mode=mode,
        progress_bar_width=progress_bar_width,
        stale_after=stale_after,
    )
    running = [t for t in tasks if t.status == "running"]
    ready = [t for t in tasks if t.status == "ready" and t.assignee and _due_from_body(t.body)]
    dispatch_candidate = None
    if not running and ready:
        first = sorted(ready, key=lambda t: (-t.priority, t.created_at))[0]
        dispatch_candidate = {"task_id": first.id, "title": first.title, "assignee": first.assignee}

    current = running[0] if running else None
    current_progress = calculate_progress(current.body, width=progress_bar_width) if current else None
    actions_planned: list[dict[str, Any]] = []
    if dispatch_candidate:
        actions_planned.append({"action": "dispatch_candidate", **dispatch_candidate})
    if running:
        actions_planned.append({"action": "hold_dispatch", "reason": "running task exists"})
    scheduled_ready_candidates = snapshot["scheduled_ready"]
    for item in scheduled_ready_candidates:
        actions_planned.append(
            {
                "action": "scheduled_ready_candidate",
                "task_id": item["task_id"],
                "title": item["title"],
                "status": item["status"],
                "schedule": item["schedule"],
            }
        )
    for item in snapshot["stale"]:
        actions_planned.append(
            {
                "action": "stale_detected",
                "task_id": item["task_id"],
                "title": item["title"],
                "last_heartbeat_at": item["last_heartbeat_at"],
            }
        )
    for item in snapshot["tasks"]:
        if int(item.get("consecutive_failures") or 0) >= max_fail_count:
            actions_planned.append(
                {
                    "action": "needs_user",
                    "reason": "failure count threshold reached",
                    "task_id": item["task_id"],
                    "fail_count": item["consecutive_failures"],
                }
            )

    needs_user: list[dict[str, Any]] = []
    prompt_path = str(resolve_inspector_prompt_path())
    schema_path = str(resolve_inspector_schema_path())
    provider = (
        inspector_provider
        or cfg.get("codex_inspector_provider")
        or "auxiliary"
    )
    provider = str(provider).strip().lower().replace("-", "_")
    inspector = _inspector_status(
        enabled=codex_inspector,
        provider=(provider if codex_inspector else "none"),
        external_call_allowed=allow_external_inspector,
        prompt_path=prompt_path if codex_inspector else None,
        schema_path=schema_path if codex_inspector else None,
        schema_enforced=bool(codex_inspector and allow_external_inspector and provider == "codex_exec"),
        command_shape=(_codex_command_shape(120.0) if codex_inspector and provider == "codex_exec" else None),
    )
    inspector_result = None
    inspector_error = None
    if codex_inspector:
        if not allow_external_inspector:
            inspector["provider"] = "none"
            inspector["error"] = "external inspector call not allowed; pass --allow-external-inspector"
        else:
            try:
                fn = inspector_fn or (lambda snap: call_queue_inspector(snap, provider=provider))
                inspector_result = validate_inspector_response_schema(fn(snapshot))
                inspector["provider"] = provider
                inspector["actual_codex_invoked"] = provider == "codex_exec"
                inspector["response_parsed"] = True
                inspector["response_validated"] = True
                inspector["failure_stage"] = "none"
                inspector["error_code"] = "none"
            except Exception as exc:
                inspector_error = _safe_error(exc)
                inspector["provider"] = provider
                inspector["actual_codex_invoked"] = provider == "codex_exec" and bool(
                    _find_codex_executable(_codex_subprocess_env())[0]
                )
                inspector["failure_stage"] = _safe_failure_stage(exc)
                inspector["error_code"] = _safe_error_code(exc)
                inspector["exit_code"] = _safe_exit_code(exc)
                inspector["sanitized_diagnostics"] = _safe_diagnostics(exc)
                if inspector["failure_stage"] == "schema_validation":
                    inspector["response_parsed"] = True
                inspector["error"] = inspector_error
                needs_user.append(
                    {
                        "reason": "inspector failed",
                        "detail": inspector_error,
                    }
                )

    result = {
        "board": board,
        "mode": mode,
        "checked_cards": len(tasks),
        "counts": snapshot["counts"],
        "scheduled": snapshot["scheduled"],
        "running_count": len(running),
        "max_running": max_running,
        "current_task": (
            {"task_id": current.id, "title": current.title, "progress": current_progress}
            if current else None
        ),
        "actions_planned": actions_planned,
        "actions_applied": [],
        "dispatch_candidate": dispatch_candidate,
        "scheduled_ready_candidates": scheduled_ready_candidates,
        "inspector": inspector,
        "inspector_result": inspector_result,
        "inspector_error": inspector_error,
        "snapshot": snapshot,
        "dispatch_dry_run": {
            "spawned": [
                {"task_id": tid, "assignee": who, "workspace": ws}
                for tid, who, ws in dispatch_result.spawned
            ],
            "promoted": dispatch_result.promoted,
            "reclaimed": dispatch_result.reclaimed,
            "auto_blocked": dispatch_result.auto_blocked,
        },
        "needs_user": needs_user,
        "summary": "dry-run only; no Kanban state changes, dispatch, or Discord reports were applied",
    }
    result["events"] = build_queue_events(result)
    result["report_text"] = render_queue_report(result)
    _refresh_queue_report(result, dry_run=True)
    return result


def watchdog_dry_run(
    *,
    board: Optional[str] = None,
    mode: Optional[str] = None,
    max_running: Optional[int] = None,
    progress_bar_width: Optional[int] = None,
    stale_after: Optional[int] = None,
    max_fail_count: Optional[int] = None,
    codex_inspector: bool = False,
    allow_external_inspector: bool = False,
    inspector_provider: Optional[str] = None,
    inspector_fn=None,
    lock_enabled: Optional[bool] = None,
    lock_timeout: Optional[float] = None,
    stale_lock_after: Optional[int] = None,
    report_state_lock_timeout: Optional[float] = None,
) -> dict[str, Any]:
    return _run_with_watchdog_lock(
        lambda: _watchdog_dry_run_impl(
            board=board,
            mode=mode,
            max_running=max_running,
            progress_bar_width=progress_bar_width,
            stale_after=stale_after,
            max_fail_count=max_fail_count,
            codex_inspector=codex_inspector,
            allow_external_inspector=allow_external_inspector,
            inspector_provider=inspector_provider,
            inspector_fn=inspector_fn,
        ),
        board=board,
        mode=mode,
        dry_run=True,
        lock_enabled=lock_enabled,
        lock_timeout=lock_timeout,
        stale_lock_after=stale_lock_after,
        report_state_lock_timeout=report_state_lock_timeout,
    )


def _watchdog_safe_report_impl(
    *,
    board: Optional[str] = None,
    mode: Optional[str] = None,
    max_running: Optional[int] = None,
    progress_bar_width: Optional[int] = None,
    stale_after: Optional[int] = None,
    max_fail_count: Optional[int] = None,
    codex_inspector: bool = False,
    allow_external_inspector: bool = False,
    inspector_provider: Optional[str] = None,
    inspector_fn=None,
    notify_discord: bool = False,
    discord_sender=None,
) -> dict[str, Any]:
    """Apply the safe-mode report surface only.

    This intentionally does not dispatch, promote, block, unblock, complete, or
    archive tasks. It only appends a comment to the currently running task when
    one exists.
    """
    result = _watchdog_dry_run_impl(
        board=board,
        mode=mode or DEFAULT_MODE,
        max_running=max_running,
        progress_bar_width=progress_bar_width,
        stale_after=stale_after,
        max_fail_count=max_fail_count,
        codex_inspector=codex_inspector,
        allow_external_inspector=allow_external_inspector,
        inspector_provider=inspector_provider,
        inspector_fn=inspector_fn,
    )
    if result["mode"] != "safe":
        raise ValueError("safe report can only run with mode=safe")
    _refresh_queue_report(result, dry_run=False)
    throttle_meta = result.get("report", {}).get("persistent_throttle", {})
    if isinstance(throttle_meta, dict) and throttle_meta.get("lock_error"):
        result["summary"] = "safe report skipped; queue reporter throttle state is locked"
        result["actions_applied"] = []
        result["report"]["sent_discord"] = False
        result["report"]["state_updated"] = False
        result["report"]["comment_added"] = False
        return result
    sent_discord = _maybe_notify_discord(
        result,
        notify_discord=notify_discord,
        dry_run=False,
        sender=discord_sender,
    )
    current = result.get("current_task")
    if not current:
        result["summary"] = "safe report generated; no running task was available for a Kanban comment"
        if sent_discord:
            _mark_queue_report_state_updated(result)
        else:
            result["report"]["state_updated"] = False
        result["report"]["comment_added"] = False
        return result

    task_id = current["task_id"]
    comment_added = False
    with kb.connect(board=result["board"]) as conn:
        prior_comments = kb.list_comments(conn, task_id)
        latest_watchdog = next(
            (
                comment for comment in reversed(prior_comments)
                if comment.author == "queue-watchdog"
            ),
            None,
        )
        report_text = result.get("report_text") or render_queue_report(result)
        if latest_watchdog and latest_watchdog.body.strip() == report_text.strip():
            result["actions_planned"].append(
                {
                    "action": "suppress_duplicate_report",
                    "task_id": task_id,
                    "reason": "latest queue-watchdog comment already matches this report",
                }
            )
            result["summary"] = "safe report unchanged; duplicate Kanban comment suppressed"
            if sent_discord:
                _mark_queue_report_state_updated(result)
            else:
                result["report"]["state_updated"] = False
            result["report"]["comment_added"] = False
            return result
        kb.add_comment(conn, task_id, "queue-watchdog", report_text)
        comment_added = True
    result["actions_applied"] = [{"action": "comment", "task_id": task_id}]
    result["summary"] = "safe report comment applied; no state changes or dispatch were performed"
    result["report"]["comment_added"] = comment_added
    if comment_added or sent_discord:
        _mark_queue_report_state_updated(result)
    else:
        result["report"]["state_updated"] = False
    return result


def watchdog_safe_report(
    *,
    board: Optional[str] = None,
    mode: Optional[str] = None,
    max_running: Optional[int] = None,
    progress_bar_width: Optional[int] = None,
    stale_after: Optional[int] = None,
    max_fail_count: Optional[int] = None,
    codex_inspector: bool = False,
    allow_external_inspector: bool = False,
    inspector_provider: Optional[str] = None,
    inspector_fn=None,
    notify_discord: bool = False,
    discord_sender=None,
    lock_enabled: Optional[bool] = None,
    lock_timeout: Optional[float] = None,
    stale_lock_after: Optional[int] = None,
    report_state_lock_timeout: Optional[float] = None,
) -> dict[str, Any]:
    return _run_with_watchdog_lock(
        lambda: _watchdog_safe_report_impl(
            board=board,
            mode=mode,
            max_running=max_running,
            progress_bar_width=progress_bar_width,
            stale_after=stale_after,
            max_fail_count=max_fail_count,
            codex_inspector=codex_inspector,
            allow_external_inspector=allow_external_inspector,
            inspector_provider=inspector_provider,
            inspector_fn=inspector_fn,
            notify_discord=notify_discord,
            discord_sender=discord_sender,
        ),
        board=board,
        mode=mode,
        dry_run=False,
        lock_enabled=lock_enabled,
        lock_timeout=lock_timeout,
        stale_lock_after=stale_lock_after,
        report_state_lock_timeout=report_state_lock_timeout,
    )


def _watchdog_managed_apply_impl(
    *,
    board: Optional[str] = None,
    mode: Optional[str] = "managed",
    max_running: Optional[int] = None,
    progress_bar_width: Optional[int] = None,
    stale_after: Optional[int] = None,
    max_fail_count: Optional[int] = None,
    codex_inspector: bool = False,
    allow_external_inspector: bool = False,
    inspector_provider: Optional[str] = None,
    inspector_fn=None,
    spawn_fn=None,
    notify_discord: bool = False,
    discord_sender=None,
) -> dict[str, Any]:
    """Apply one conservative managed action.

    Current scope: promote at most one due scheduled triage task into the normal
    Kanban flow. It does not dispatch workers or perform destructive actions.
    """
    result = _watchdog_dry_run_impl(
        board=board,
        mode=mode or "managed",
        max_running=max_running,
        progress_bar_width=progress_bar_width,
        stale_after=stale_after,
        max_fail_count=max_fail_count,
        codex_inspector=codex_inspector,
        allow_external_inspector=allow_external_inspector,
        inspector_provider=inspector_provider,
        inspector_fn=inspector_fn,
    )
    if result["mode"] != "managed":
        raise ValueError("managed apply can only run with mode=managed")
    if result["running_count"]:
        result["summary"] = "managed apply held; running task exists"
        return result

    candidate = next(
        (
            item for item in result.get("scheduled_ready_candidates", [])
            if item.get("status") == "triage"
        ),
        None,
    )
    if not candidate:
        return _watchdog_managed_dispatch_impl(
            board=board,
            mode=mode,
            max_running=max_running,
            progress_bar_width=progress_bar_width,
            stale_after=stale_after,
            max_fail_count=max_fail_count,
            codex_inspector=codex_inspector,
            allow_external_inspector=allow_external_inspector,
            inspector_provider=inspector_provider,
            inspector_fn=inspector_fn,
            spawn_fn=spawn_fn,
            notify_discord=notify_discord,
            discord_sender=discord_sender,
        )

    task_id = candidate["task_id"]
    with kb.connect(board=result["board"]) as conn:
        promoted = kb.specify_triage_task(conn, task_id, author="queue-watchdog")
        ready_count = kb.recompute_ready(conn) if promoted else 0
        task = kb.get_task(conn, task_id)
        if promoted:
            kb.add_comment(
                conn,
                task_id,
                "queue-watchdog",
                "Scheduled queue item became due and was promoted into the normal Kanban flow.",
            )
    if promoted:
        result["actions_applied"] = [
            {
                "action": "promote_scheduled_due",
                "task_id": task_id,
                "status": task.status if task else "unknown",
                "ready_promoted": ready_count,
            }
        ]
        result["summary"] = "managed apply promoted one due scheduled task; no dispatch was performed"
    else:
        result["summary"] = "managed apply candidate was no longer promotable"
    result["events"] = build_queue_events(result)
    result["report_text"] = render_queue_report(result)
    _refresh_queue_report(result, dry_run=False)
    throttle_meta = result.get("report", {}).get("persistent_throttle", {})
    if isinstance(throttle_meta, dict) and throttle_meta.get("lock_error"):
        result["summary"] = "managed apply skipped reporting; queue reporter throttle state is locked"
        result["report"]["sent_discord"] = False
        result["report"]["state_updated"] = False
        return result
    sent_discord = _maybe_notify_discord(
        result,
        notify_discord=notify_discord,
        dry_run=False,
        sender=discord_sender,
    )
    if result["actions_applied"] or sent_discord:
        _mark_queue_report_state_updated(result)
    else:
        result["report"]["state_updated"] = False
    return result


def watchdog_managed_apply(
    *,
    board: Optional[str] = None,
    mode: Optional[str] = "managed",
    max_running: Optional[int] = None,
    progress_bar_width: Optional[int] = None,
    stale_after: Optional[int] = None,
    max_fail_count: Optional[int] = None,
    codex_inspector: bool = False,
    allow_external_inspector: bool = False,
    inspector_provider: Optional[str] = None,
    inspector_fn=None,
    spawn_fn=None,
    notify_discord: bool = False,
    discord_sender=None,
    lock_enabled: Optional[bool] = None,
    lock_timeout: Optional[float] = None,
    stale_lock_after: Optional[int] = None,
    report_state_lock_timeout: Optional[float] = None,
) -> dict[str, Any]:
    return _run_with_watchdog_lock(
        lambda: _watchdog_managed_apply_impl(
            board=board,
            mode=mode,
            max_running=max_running,
            progress_bar_width=progress_bar_width,
            stale_after=stale_after,
            max_fail_count=max_fail_count,
            codex_inspector=codex_inspector,
            allow_external_inspector=allow_external_inspector,
            inspector_provider=inspector_provider,
            inspector_fn=inspector_fn,
            spawn_fn=spawn_fn,
            notify_discord=notify_discord,
            discord_sender=discord_sender,
        ),
        board=board,
        mode=mode,
        dry_run=False,
        lock_enabled=lock_enabled,
        lock_timeout=lock_timeout,
        stale_lock_after=stale_lock_after,
        report_state_lock_timeout=report_state_lock_timeout,
    )


def _watchdog_managed_dispatch_impl(
    *,
    board: Optional[str] = None,
    mode: Optional[str] = "managed",
    max_running: Optional[int] = None,
    progress_bar_width: Optional[int] = None,
    stale_after: Optional[int] = None,
    max_fail_count: Optional[int] = None,
    codex_inspector: bool = False,
    allow_external_inspector: bool = False,
    inspector_provider: Optional[str] = None,
    inspector_fn=None,
    spawn_fn=None,
    notify_discord: bool = False,
    discord_sender=None,
) -> dict[str, Any]:
    """Dispatch at most one ready task in managed mode."""
    result = _watchdog_dry_run_impl(
        board=board,
        mode=mode or "managed",
        max_running=max_running,
        progress_bar_width=progress_bar_width,
        stale_after=stale_after,
        max_fail_count=max_fail_count,
        codex_inspector=codex_inspector,
        allow_external_inspector=allow_external_inspector,
        inspector_provider=inspector_provider,
        inspector_fn=inspector_fn,
    )
    if result["mode"] != "managed":
        raise ValueError("managed dispatch can only run with mode=managed")
    if result["running_count"]:
        result["summary"] = "managed dispatch held; running task exists"
        return result
    if result.get("scheduled_ready_candidates"):
        result["summary"] = "managed dispatch held; due scheduled task should be promoted first"
        return result
    if not result.get("dispatch_candidate"):
        result["summary"] = "managed dispatch found no ready dispatch candidate"
        return result

    max_spawn = min(int(max_running if max_running is not None else result["max_running"]), 1)
    with kb.connect(board=result["board"]) as conn:
        current = kb.list_tasks(conn, status="running", include_archived=False)
        if current:
            result["summary"] = "managed dispatch held after recheck; running task exists"
            return result
        dispatch_result = kb.dispatch_once(
            conn,
            spawn_fn=spawn_fn,
            max_spawn=max_spawn,
            failure_limit=int(max_fail_count or _queue_config()["max_fail_count"]),
            board=result["board"],
        )
    result["actions_applied"] = [
        {"action": "dispatch", "task_id": tid, "assignee": who, "workspace": ws}
        for tid, who, ws in dispatch_result.spawned[:1]
    ]
    result["dispatch_applied"] = {
        "spawned": [
            {"task_id": tid, "assignee": who, "workspace": ws}
            for tid, who, ws in dispatch_result.spawned
        ],
        "promoted": dispatch_result.promoted,
        "reclaimed": dispatch_result.reclaimed,
        "auto_blocked": dispatch_result.auto_blocked,
    }
    if result["actions_applied"]:
        result["summary"] = "managed dispatch spawned one task"
    else:
        result["summary"] = "managed dispatch applied no spawn"
    result["events"] = build_queue_events(result)
    result["report_text"] = render_queue_report(result)
    _refresh_queue_report(result, dry_run=False)
    throttle_meta = result.get("report", {}).get("persistent_throttle", {})
    if isinstance(throttle_meta, dict) and throttle_meta.get("lock_error"):
        result["summary"] = "managed dispatch skipped reporting; queue reporter throttle state is locked"
        result["report"]["sent_discord"] = False
        result["report"]["state_updated"] = False
        return result
    sent_discord = _maybe_notify_discord(
        result,
        notify_discord=notify_discord,
        dry_run=False,
        sender=discord_sender,
    )
    if result["actions_applied"] or sent_discord:
        _mark_queue_report_state_updated(result)
    else:
        result["report"]["state_updated"] = False
    return result


def watchdog_managed_dispatch(
    *,
    board: Optional[str] = None,
    mode: Optional[str] = "managed",
    max_running: Optional[int] = None,
    progress_bar_width: Optional[int] = None,
    stale_after: Optional[int] = None,
    max_fail_count: Optional[int] = None,
    codex_inspector: bool = False,
    allow_external_inspector: bool = False,
    inspector_provider: Optional[str] = None,
    inspector_fn=None,
    spawn_fn=None,
    notify_discord: bool = False,
    discord_sender=None,
    lock_enabled: Optional[bool] = None,
    lock_timeout: Optional[float] = None,
    stale_lock_after: Optional[int] = None,
    report_state_lock_timeout: Optional[float] = None,
) -> dict[str, Any]:
    return _run_with_watchdog_lock(
        lambda: _watchdog_managed_dispatch_impl(
            board=board,
            mode=mode,
            max_running=max_running,
            progress_bar_width=progress_bar_width,
            stale_after=stale_after,
            max_fail_count=max_fail_count,
            codex_inspector=codex_inspector,
            allow_external_inspector=allow_external_inspector,
            inspector_provider=inspector_provider,
            inspector_fn=inspector_fn,
            spawn_fn=spawn_fn,
            notify_discord=notify_discord,
            discord_sender=discord_sender,
        ),
        board=board,
        mode=mode,
        dry_run=False,
        lock_enabled=lock_enabled,
        lock_timeout=lock_timeout,
        stale_lock_after=stale_lock_after,
        report_state_lock_timeout=report_state_lock_timeout,
    )


def run_enqueue_slash(
    text: str,
    *,
    source: str = "unknown",
    requested_by: str = "unknown",
    default_board: Optional[str] = None,
) -> str:
    cfg = _queue_config()
    try:
        result = enqueue_task(
            text,
            source=source,
            requested_by=requested_by,
            default_board=default_board or cfg["default_board"],
        )
    except Exception as exc:
        return f"enqueue: {exc}"
    verb = "Created" if result["created"] else "Existing"
    schedule = f"\nschedule: {result['schedule']}" if result.get("schedule") else ""
    return (
        f"{verb} {result['task_id']} on board {result['board']} "
        f"({result['status']}, priority={result['priority']})\n"
        f"title: {result['title']}{schedule}"
    )


def _parse_queue_status_board(text: str) -> Optional[str]:
    raw = (text or "").strip()
    if raw.startswith("/"):
        raw = raw.lstrip("/")
    if raw.startswith("queue-status"):
        raw = raw[len("queue-status"):].lstrip()
    if not raw:
        return None
    try:
        tokens = shlex.split(raw)
    except ValueError:
        tokens = raw.split()
    i = 0
    while i < len(tokens):
        token = tokens[i]
        if token in {"--board", "-b"} and i + 1 < len(tokens):
            return tokens[i + 1]
        if token.startswith("--board="):
            return token.split("=", 1)[1]
        if token.lower().startswith("board:"):
            return token.split(":", 1)[1]
        if not token.startswith("-"):
            return token
        i += 1
    return None


def run_queue_status_slash(text: str = "") -> str:
    try:
        board = _parse_queue_status_board(text)
        return queue_status_report(board=board)
    except Exception as exc:
        return f"queue-status: {exc}"


def _queue_watchdog_script_name(kind: str) -> str:
    return f"queue-watchdog-{kind}.py"


def _write_queue_watchdog_scheduler_script(*, kind: str, argv: list[str]) -> str:
    from hermes_constants import get_hermes_home

    scripts_dir = get_hermes_home() / "scripts"
    scripts_dir.mkdir(parents=True, exist_ok=True)
    script_path = scripts_dir / _queue_watchdog_script_name(kind)
    payload = (
        "from hermes_cli.kanban_queue import run_watchdog_cli\n\n"
        "if __name__ == '__main__':\n"
        f"    print(run_watchdog_cli({argv!r}))\n"
    )
    script_path.write_text(payload, encoding="utf-8")
    try:
        os.chmod(script_path, 0o700)
    except OSError:
        pass
    return script_path.name


def queue_watchdog_scheduler_args(
    *,
    managed: bool = False,
    board: Optional[str] = None,
    interval_minutes: Optional[int] = None,
    notify_discord: Optional[bool] = None,
) -> dict[str, Any]:
    """Return existing cron.create_job kwargs for a safe queue watchdog job."""
    cfg = _queue_config()
    board = board or cfg["default_board"]
    interval = int(interval_minutes or cfg["scheduler_interval"] or DEFAULT_SCHEDULER_INTERVAL)
    interval = max(interval, 1)
    notify = cfg["scheduler_notify_discord"] if notify_discord is None else bool(notify_discord)
    inspector_enabled = bool(cfg.get("codex_inspector_enabled"))
    inspector_provider = str(cfg.get("codex_inspector_provider") or "auxiliary").strip().lower().replace("-", "_")
    inspector_allow_external = bool(cfg.get("codex_inspector_allow_external"))
    if managed:
        argv = [
            "--managed-apply",
            "--mode",
            "managed",
            "--board",
            board,
            "--max-running",
            str(cfg["max_running"]),
        ]
        name = "queue-watchdog-managed"
    else:
        argv = [
            "--safe-report",
            "--mode",
            "safe",
            "--board",
            board,
            "--max-running",
            str(cfg["max_running"]),
        ]
        name = "queue-watchdog-safe"
    if inspector_enabled:
        argv.append("--codex-inspector")
        if inspector_allow_external:
            argv.append("--allow-external-inspector")
        if inspector_provider:
            argv.extend(["--inspector-provider", inspector_provider])
    if notify:
        argv.append("--notify-discord")
    script = _write_queue_watchdog_scheduler_script(kind="managed" if managed else "safe", argv=argv)
    return {
        "prompt": None,
        "name": name,
        "schedule": f"every {interval}m",
        "deliver": "local",
        "script": script,
        "no_agent": True,
    }


def create_queue_watchdog_scheduler_job(
    *,
    managed: bool = False,
    board: Optional[str] = None,
    interval_minutes: Optional[int] = None,
    notify_discord: Optional[bool] = None,
) -> dict[str, Any]:
    """Create a cron no-agent job using the existing Hermes scheduler store."""
    if managed and _queue_config()["scheduler_default_mode"] != "managed":
        raise ValueError("managed scheduler job requires queue.scheduler_default_mode=managed")
    from cron.jobs import create_job

    return create_job(**queue_watchdog_scheduler_args(
        managed=managed,
        board=board,
        interval_minutes=interval_minutes,
        notify_discord=notify_discord,
    ))


def run_watchdog_cli(argv: list[str]) -> str:
    global _REPORT_STATE_LOCK_TIMEOUT_OVERRIDE
    cfg = _queue_config()
    parser = argparse.ArgumentParser(prog="kanban queue-watchdog")
    parser.add_argument("--board", default=cfg["default_board"])
    parser.add_argument("--mode", default=cfg["default_mode"], choices=sorted(QUEUE_MODES))
    parser.add_argument("--max-running", type=int, default=cfg["max_running"])
    parser.add_argument("--progress-bar-width", type=int, default=cfg["progress_bar_width"])
    parser.add_argument("--stale-after", type=int, default=cfg["stale_after"])
    parser.add_argument("--max-fail-count", type=int, default=cfg["max_fail_count"])
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--safe-report", action="store_true")
    parser.add_argument("--managed-apply", action="store_true")
    parser.add_argument("--notify-discord", action="store_true")
    parser.add_argument("--codex-inspector", action="store_true")
    parser.add_argument("--allow-external-inspector", action="store_true")
    parser.add_argument("--inspector-provider", choices=["auxiliary", "codex_exec", "codex_mcp"],
                        default=cfg.get("codex_inspector_provider", "auxiliary"))
    parser.add_argument("--lock", dest="lock_enabled", action="store_true", default=cfg["watchdog_lock_enabled"])
    parser.add_argument("--no-lock", dest="lock_enabled", action="store_false")
    parser.add_argument("--lock-timeout", type=float, default=cfg["watchdog_lock_timeout"])
    parser.add_argument("--stale-lock-after", type=int, default=cfg["watchdog_stale_lock_after"])
    parser.add_argument("--report-state-lock-timeout", type=float, default=cfg["report_state_lock_timeout"])
    parser.add_argument("--scheduler-safe-defaults", action="store_true")
    parser.add_argument("--scheduler-managed-defaults", action="store_true")
    args = parser.parse_args(argv)
    previous_report_lock_timeout = _REPORT_STATE_LOCK_TIMEOUT_OVERRIDE
    _REPORT_STATE_LOCK_TIMEOUT_OVERRIDE = args.report_state_lock_timeout
    if args.scheduler_safe_defaults or args.scheduler_managed_defaults:
        try:
            result = {
                "scheduler_job": create_queue_watchdog_scheduler_job(
                    managed=bool(args.scheduler_managed_defaults),
                    board=args.board,
                    notify_discord=args.notify_discord if args.notify_discord else None,
                ),
                "managed": bool(args.scheduler_managed_defaults),
                "safe_defaults": bool(args.scheduler_safe_defaults),
            }
        finally:
            _REPORT_STATE_LOCK_TIMEOUT_OVERRIDE = previous_report_lock_timeout
        return json.dumps(result, indent=2, ensure_ascii=False)
    try:
        if args.dry_run:
            result = watchdog_dry_run(
                board=args.board,
                mode=args.mode,
                max_running=args.max_running,
                progress_bar_width=args.progress_bar_width,
                stale_after=args.stale_after,
                max_fail_count=args.max_fail_count,
                codex_inspector=args.codex_inspector,
                allow_external_inspector=args.allow_external_inspector,
                inspector_provider=args.inspector_provider,
                lock_enabled=args.lock_enabled,
                lock_timeout=args.lock_timeout,
                stale_lock_after=args.stale_lock_after,
            )
        elif args.safe_report:
            result = watchdog_safe_report(
                board=args.board,
                mode=args.mode,
                max_running=args.max_running,
                progress_bar_width=args.progress_bar_width,
                stale_after=args.stale_after,
                max_fail_count=args.max_fail_count,
                codex_inspector=args.codex_inspector,
                allow_external_inspector=args.allow_external_inspector,
                inspector_provider=args.inspector_provider,
                notify_discord=args.notify_discord,
                lock_enabled=args.lock_enabled,
                lock_timeout=args.lock_timeout,
                stale_lock_after=args.stale_lock_after,
            )
        elif args.managed_apply:
            result = watchdog_managed_apply(
                board=args.board,
                mode=args.mode,
                max_running=args.max_running,
                progress_bar_width=args.progress_bar_width,
                stale_after=args.stale_after,
                max_fail_count=args.max_fail_count,
                codex_inspector=args.codex_inspector,
                allow_external_inspector=args.allow_external_inspector,
                inspector_provider=args.inspector_provider,
                notify_discord=args.notify_discord,
                lock_enabled=args.lock_enabled,
                lock_timeout=args.lock_timeout,
                stale_lock_after=args.stale_lock_after,
            )
        else:
            raise ValueError("queue-watchdog requires --dry-run, --safe-report, or --managed-apply")
        return json.dumps(result, indent=2, ensure_ascii=False)
    finally:
        _REPORT_STATE_LOCK_TIMEOUT_OVERRIDE = previous_report_lock_timeout


def run_watchdog_slash(rest: str) -> str:
    tokens = shlex.split(rest) if rest.strip() else []
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        try:
            return run_watchdog_cli(tokens)
        except SystemExit:
            return buf.getvalue().strip() or "queue-watchdog usage error"
