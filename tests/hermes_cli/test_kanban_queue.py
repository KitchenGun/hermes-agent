from __future__ import annotations

import argparse
import json
import os
import time
from pathlib import Path

import pytest

from hermes_cli import kanban as kc
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_queue as kq


@pytest.fixture
def kanban_home(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    return home


def test_enqueue_parser_extracts_options_and_title():
    req = kq.parse_enqueue_text(
        "/enqueue priority:high repo:hermes Codex MCP heartbeat 안정화",
        source="cli",
        requested_by="user",
    )

    assert req.board == "default"
    assert req.priority == "high"
    assert req.priority_value > 0
    assert req.repo == "hermes"
    assert req.workspace == "hermes"
    assert req.title == "Codex MCP heartbeat 안정화"
    assert req.idempotency_key.startswith("queue:")


def test_task_body_and_progress_parser():
    req = kq.parse_enqueue_text("/enqueue write tests", source="cli")
    body = kq.build_task_body(req)

    assert "# Original Request" in body
    assert "# Acceptance Criteria" in body
    assert kq.calculate_progress(body) == {
        "completed": 0,
        "total": 5,
        "percent": 0,
        "bar": "[░░░░░░░░░░] 0%",
        "source": "acceptance_criteria",
    }

    checked = body.replace("- [ ] 요구사항 확인", "- [x] 요구사항 확인")
    progress = kq.calculate_progress(checked)
    assert progress["completed"] == 1
    assert progress["total"] == 5
    assert progress["percent"] == 20
    assert progress["bar"] == "[██░░░░░░░░] 20%"


def test_enqueue_is_idempotent(kanban_home):
    first = kq.enqueue_task("/enqueue priority:high ship queue", source="cli")
    second = kq.enqueue_task("/enqueue priority:high ship queue", source="cli")

    assert first["created"] is True
    assert second["created"] is False
    assert second["task_id"] == first["task_id"]
    with kb.connect() as conn:
        tasks = kb.list_tasks(conn, include_archived=False)
        comments = kb.list_comments(conn, first["task_id"])
    assert len(tasks) == 1
    assert any("Duplicate enqueue request" in c.body for c in comments)


def test_watchdog_dry_run_does_not_dispatch_when_running_exists(kanban_home):
    with kb.connect() as conn:
        running = kb.create_task(conn, title="running", assignee="alice")
        ready = kb.create_task(conn, title="ready", assignee="alice")
        assert kb.claim_task(conn, running) is not None

    result = kq.watchdog_dry_run(board="default", max_running=1)

    assert result["running_count"] == 1
    assert result["dispatch_candidate"] is None
    assert result["actions_applied"] == []
    assert any(a["action"] == "hold_dispatch" for a in result["actions_planned"])
    with kb.connect() as conn:
        assert kb.get_task(conn, ready).status == "ready"


def test_watchdog_lock_acquired_success(kanban_home):
    result = kq.watchdog_dry_run(board="default")

    assert result["lock_acquired"] is True
    assert result["locked"] is False
    assert result["actions_applied"] == []


def test_watchdog_lock_failure_returns_locked_result(kanban_home):
    lock_path = kanban_home / "cache" / "queue-watchdog.lock"
    with kq.QueueFileLock(lock_path, timeout=0.1):
        result = kq.watchdog_dry_run(board="default", lock_timeout=0)

    assert result["locked"] is True
    assert result["lock_acquired"] is False
    assert result["reason"] == "queue-watchdog already running"
    assert result["actions_applied"] == []


def test_watchdog_stale_lock_owner_is_reclaimed(kanban_home):
    lock_path = kanban_home / "cache" / "queue-watchdog.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path.write_text('{"pid": 1, "purpose": "queue-watchdog"}\n', encoding="utf-8")
    old = time.time() - 100
    os.utime(lock_path, (old, old))

    result = kq.watchdog_dry_run(board="default", stale_lock_after=1)

    assert result["lock_acquired"] is True
    assert result["locked"] is False


def test_watchdog_does_not_reclaim_active_stale_lock(kanban_home):
    lock_path = kanban_home / "cache" / "queue-watchdog.lock"
    with kq.QueueFileLock(lock_path, timeout=0.1):
        old = time.time() - 100
        os.utime(lock_path, (old, old))

        result = kq.watchdog_dry_run(board="default", lock_timeout=0, stale_lock_after=1)

    assert result["locked"] is True
    assert result["lock_acquired"] is False
    assert result["actions_applied"] == []


def test_watchdog_dry_run_recommends_one_ready_task(kanban_home):
    with kb.connect() as conn:
        first = kb.create_task(conn, title="first", assignee="alice", priority=10)
        kb.create_task(conn, title="second", assignee="alice", priority=0)

    result = kq.watchdog_dry_run(board="default", max_running=1)

    assert result["running_count"] == 0
    assert result["dispatch_candidate"]["task_id"] == first
    assert len([a for a in result["actions_planned"] if a["action"] == "dispatch_candidate"]) == 1
    assert result["actions_applied"] == []


def test_watchdog_dry_run_reports_scheduled_and_stale(kanban_home):
    scheduled_body = "# Schedule\n2099-01-01 09:00\n\n# Acceptance Criteria\n- [ ] wait\n"
    with kb.connect() as conn:
        running = kb.create_task(conn, title="old running", assignee="alice")
        kb.claim_task(conn, running)
        kb.create_task(conn, title="scheduled", body=scheduled_body, assignee="alice")
        old = int(time.time()) - 100
        conn.execute(
            "UPDATE tasks SET last_heartbeat_at = ?, started_at = ? WHERE id = ?",
            (old, old, running),
        )
        conn.commit()

    result = kq.watchdog_dry_run(board="default", stale_after=1)

    assert result["scheduled"] == 1
    assert any(a["action"] == "stale_detected" and a["task_id"] == running for a in result["actions_planned"])
    assert result["snapshot"]["stale"][0]["task_id"] == running


def test_watchdog_dry_run_reports_due_scheduled_candidate(kanban_home):
    due_body = "# Schedule\n2000-01-01 09:00\n\n# Acceptance Criteria\n- [ ] wait\n"
    future_body = "# Schedule\n2099-01-01 09:00\n\n# Acceptance Criteria\n- [ ] wait\n"
    with kb.connect() as conn:
        due = kb.create_task(conn, title="due scheduled", body=due_body, assignee="alice", triage=True)
        future = kb.create_task(conn, title="future scheduled", body=future_body, assignee="alice", triage=True)

    result = kq.watchdog_dry_run(board="default")

    assert result["scheduled"] == 1
    assert result["scheduled_ready_candidates"][0]["task_id"] == due
    assert all(item["task_id"] != future for item in result["scheduled_ready_candidates"])
    assert any(
        a["action"] == "scheduled_ready_candidate" and a["task_id"] == due
        for a in result["actions_planned"]
    )
    with kb.connect() as conn:
        assert kb.get_task(conn, due).status == "triage"
        assert kb.get_task(conn, future).status == "triage"


def test_parse_codex_inspector_json_validates_required_fields():
    payload = {
        "inspector": "codex-kanban-heartbeat-inspector",
        "actual_codex_invoked": False,
        "board": "default",
        "mode": "safe",
        "checked_at": "2026-05-21T00:00:00+00:00",
        "summary": "ok",
        "queue_status": {
            "total": 0,
            "scheduled": 0,
            "triage": 0,
            "todo_ready": 0,
            "running": 0,
            "blocked": 0,
            "done": 0,
        },
        "current_task": None,
        "actions_planned": [],
        "dispatch_recommendation": {"should_dispatch": False, "task_id": None, "reason": ""},
        "needs_user": [],
        "report": "ok",
    }

    assert kq.parse_codex_inspector_json(json.dumps(payload))["summary"] == "ok"
    with pytest.raises(kq.InspectorError, match="missing"):
        kq.parse_codex_inspector_json('{"inspector":"x"}')
    with pytest.raises(kq.InspectorError, match="invalid inspector JSON"):
        kq.parse_codex_inspector_json("not json")


def test_inspector_schema_file_is_valid_json():
    schema = kq.load_inspector_schema()

    assert schema["type"] == "object"
    assert "actual_codex_invoked" in schema["required"]


def test_validate_inspector_response_schema_accepts_valid_payload():
    payload = {
        "inspector": "codex-kanban-heartbeat-inspector",
        "actual_codex_invoked": True,
        "board": "default",
        "mode": "safe",
        "checked_at": "2026-05-21T00:00:00+00:00",
        "summary": "ok",
        "queue_status": {
            "total": 0,
            "scheduled": 0,
            "triage": 0,
            "todo_ready": 0,
            "running": 0,
            "blocked": 0,
            "done": 0,
        },
        "current_task": None,
        "actions_planned": [],
        "dispatch_recommendation": {"should_dispatch": False, "task_id": None, "reason": ""},
        "needs_user": [],
        "report": "ok",
    }

    assert kq.validate_inspector_response_schema(payload) == payload


def test_validate_inspector_response_schema_rejects_missing_required_field():
    payload = {
        "inspector": "codex-kanban-heartbeat-inspector",
        "actual_codex_invoked": False,
        "board": "default",
    }

    with pytest.raises(kq.InspectorError, match="schema validation"):
        kq.validate_inspector_response_schema(payload)


def test_watchdog_dry_run_can_attach_inspector_result(kanban_home):
    payload = {
        "inspector": "codex-kanban-heartbeat-inspector",
        "actual_codex_invoked": False,
        "board": "default",
        "mode": "safe",
        "checked_at": "2026-05-21T00:00:00+00:00",
        "summary": "inspected",
        "queue_status": {
            "total": 0,
            "scheduled": 0,
            "triage": 0,
            "todo_ready": 0,
            "running": 0,
            "blocked": 0,
            "done": 0,
        },
        "current_task": None,
        "actions_planned": [],
        "dispatch_recommendation": {"should_dispatch": False, "task_id": None, "reason": ""},
        "needs_user": [],
        "report": "ok",
    }

    def fake_inspector(snapshot):
        assert snapshot["board"] == "default"
        return payload

    result = kq.watchdog_dry_run(
        board="default",
        codex_inspector=True,
        allow_external_inspector=True,
        inspector_fn=fake_inspector,
    )

    assert result["inspector"]["enabled"] is True
    assert result["inspector"]["provider"] == "auxiliary"
    assert result["inspector"]["actual_codex_invoked"] is False
    assert result["inspector"]["external_call_allowed"] is True
    assert result["inspector"]["response_parsed"] is True
    assert result["inspector"]["schema_path"].endswith("codex-kanban-heartbeat-inspector.schema.json")
    assert result["inspector"]["schema_enforced"] is False
    assert result["inspector"]["response_validated"] is True
    assert result["inspector"]["error"] is None
    assert result["inspector_result"]["summary"] == "inspected"
    assert result["inspector_error"] is None
    assert result["actions_applied"] == []


def test_watchdog_dry_run_codex_inspector_without_allow_skips_external_call(kanban_home):
    called = False

    def fake_inspector(_snapshot):
        nonlocal called
        called = True
        return {}

    result = kq.watchdog_dry_run(
        board="default",
        codex_inspector=True,
        inspector_fn=fake_inspector,
    )

    assert called is False
    assert result["inspector"]["enabled"] is True
    assert result["inspector"]["provider"] == "none"
    assert result["inspector"]["actual_codex_invoked"] is False
    assert result["inspector"]["external_call_allowed"] is False
    assert result["inspector"]["response_parsed"] is False
    assert result["inspector"]["response_validated"] is False
    assert "--allow-external-inspector" in result["inspector"]["error"]
    assert result["inspector_error"] is None
    assert result["inspector_result"] is None


def test_watchdog_dry_run_marks_codex_exec_actual_invocation(kanban_home):
    payload = {
        "inspector": "codex-kanban-heartbeat-inspector",
        "actual_codex_invoked": True,
        "board": "default",
        "mode": "safe",
        "checked_at": "2026-05-21T00:00:00+00:00",
        "summary": "codex inspected",
        "queue_status": {
            "total": 0,
            "scheduled": 0,
            "triage": 0,
            "todo_ready": 0,
            "running": 0,
            "blocked": 0,
            "done": 0,
        },
        "current_task": None,
        "actions_planned": [],
        "dispatch_recommendation": {"should_dispatch": False, "task_id": None, "reason": ""},
        "needs_user": [],
        "report": "ok",
    }

    result = kq.watchdog_dry_run(
        board="default",
        codex_inspector=True,
        allow_external_inspector=True,
        inspector_provider="codex_exec",
        inspector_fn=lambda _snapshot: payload,
    )

    assert result["inspector"]["provider"] == "codex_exec"
    assert result["inspector"]["actual_codex_invoked"] is True
    assert result["inspector"]["schema_enforced"] is True
    assert result["inspector"]["response_parsed"] is True
    assert result["inspector"]["response_validated"] is True
    assert result["inspector_result"]["summary"] == "codex inspected"


def test_codex_exec_inspector_passes_output_schema(monkeypatch, tmp_path):
    output = tmp_path / "last.json"
    payload = {
        "inspector": "codex-kanban-heartbeat-inspector",
        "actual_codex_invoked": True,
        "board": "default",
        "mode": "safe",
        "checked_at": "2026-05-21T00:00:00+00:00",
        "summary": "ok",
        "queue_status": {
            "total": 0,
            "scheduled": 0,
            "triage": 0,
            "todo_ready": 0,
            "running": 0,
            "blocked": 0,
            "done": 0,
        },
        "current_task": None,
        "actions_planned": [],
        "dispatch_recommendation": {"should_dispatch": False, "task_id": None, "reason": ""},
        "needs_user": [],
        "report": "ok",
    }
    captured = {}

    def fake_named_file(*_args, **_kwargs):
        return output.open("r+", encoding="utf-8")

    def fake_run(argv, **kwargs):
        captured["argv"] = argv
        captured["env"] = kwargs.get("env") or {}
        output.write_text(json.dumps(payload), encoding="utf-8")
        return type("Proc", (), {"returncode": 0, "stdout": "", "stderr": ""})()

    output.write_text("", encoding="utf-8")
    node_bin = tmp_path / "node" / "bin"
    node_bin.mkdir(parents=True)
    monkeypatch.setattr(kq, "_hermes_home", lambda: tmp_path)
    monkeypatch.setattr(kq.shutil, "which", lambda name, path=None: "/usr/bin/codex" if name == "codex" else None)
    monkeypatch.setattr(kq.tempfile, "NamedTemporaryFile", fake_named_file)
    monkeypatch.setattr(kq.subprocess, "run", fake_run)

    result = kq.call_codex_exec_inspector({"board": "default", "mode": "safe"})

    assert result["summary"] == "ok"
    assert "--output-schema" in captured["argv"]
    schema_arg = captured["argv"][captured["argv"].index("--output-schema") + 1]
    assert schema_arg.endswith("codex-kanban-heartbeat-inspector.schema.json")
    assert str(node_bin) in captured["env"]["PATH"].split(os.pathsep)


def test_codex_exec_inspector_classifies_auth_failure(monkeypatch, tmp_path):
    output = tmp_path / "last.json"

    def fake_named_file(*_args, **_kwargs):
        return output.open("r+", encoding="utf-8")

    def fake_run(_argv, **_kwargs):
        return type("Proc", (), {"returncode": 1, "stdout": "", "stderr": "not authenticated"})()

    output.write_text("", encoding="utf-8")
    monkeypatch.setattr(kq.shutil, "which", lambda name, path=None: "/usr/bin/codex" if name == "codex" else None)
    monkeypatch.setattr(kq.tempfile, "NamedTemporaryFile", fake_named_file)
    monkeypatch.setattr(kq.subprocess, "run", fake_run)

    with pytest.raises(kq.InspectorError) as err:
        kq.call_codex_exec_inspector({"board": "default", "mode": "safe"})

    assert err.value.failure_stage == "codex_exec"
    assert err.value.error_code == "codex_auth_failed"
    assert err.value.diagnostics["env_presence"]["HOME_present"] in {True, False}
    assert err.value.diagnostics["executable_found"] is True


def test_codex_exec_inspector_classifies_non_auth_nonzero(monkeypatch, tmp_path):
    output = tmp_path / "last.json"

    def fake_named_file(*_args, **_kwargs):
        return output.open("r+", encoding="utf-8")

    def fake_run(_argv, **_kwargs):
        return type("Proc", (), {"returncode": 2, "stdout": "", "stderr": "usage error"})()

    output.write_text("", encoding="utf-8")
    monkeypatch.setattr(kq.shutil, "which", lambda name, path=None: "/usr/bin/codex" if name == "codex" else None)
    monkeypatch.setattr(kq.tempfile, "NamedTemporaryFile", fake_named_file)
    monkeypatch.setattr(kq.subprocess, "run", fake_run)

    with pytest.raises(kq.InspectorError) as err:
        kq.call_codex_exec_inspector({"board": "default", "mode": "safe"})

    assert err.value.failure_stage == "codex_exec"
    assert err.value.error_code == "codex_nonzero_exit"


def test_codex_exec_inspector_empty_stdout_is_distinct(monkeypatch, tmp_path):
    output = tmp_path / "last.json"

    def fake_named_file(*_args, **_kwargs):
        return output.open("r+", encoding="utf-8")

    def fake_run(_argv, **_kwargs):
        return type("Proc", (), {"returncode": 0, "stdout": "", "stderr": ""})()

    output.write_text("", encoding="utf-8")
    monkeypatch.setattr(kq.shutil, "which", lambda name, path=None: "/usr/bin/codex" if name == "codex" else None)
    monkeypatch.setattr(kq.tempfile, "NamedTemporaryFile", fake_named_file)
    monkeypatch.setattr(kq.subprocess, "run", fake_run)

    with pytest.raises(kq.InspectorError) as err:
        kq.call_codex_exec_inspector({"board": "default", "mode": "safe"})

    assert err.value.failure_stage == "empty_output"
    assert err.value.error_code == "codex_empty_stdout"


def test_codex_exec_inspector_classifies_timeout(monkeypatch, tmp_path):
    output = tmp_path / "last.json"

    def fake_named_file(*_args, **_kwargs):
        return output.open("r+", encoding="utf-8")

    def fake_run(argv, **_kwargs):
        raise kq.subprocess.TimeoutExpired(argv, timeout=1, output="", stderr="")

    output.write_text("", encoding="utf-8")
    monkeypatch.setattr(kq.shutil, "which", lambda name, path=None: "/usr/bin/codex" if name == "codex" else None)
    monkeypatch.setattr(kq.tempfile, "NamedTemporaryFile", fake_named_file)
    monkeypatch.setattr(kq.subprocess, "run", fake_run)

    with pytest.raises(kq.InspectorError) as err:
        kq.call_codex_exec_inspector({"board": "default", "mode": "safe"}, timeout=1)

    assert err.value.failure_stage == "timeout"
    assert err.value.error_code == "codex_timeout"


def _valid_inspector_payload(**overrides):
    payload = {
        "inspector": "codex-kanban-heartbeat-inspector",
        "actual_codex_invoked": True,
        "board": "default",
        "mode": "safe",
        "checked_at": "2026-05-21T00:00:00+00:00",
        "summary": "ok",
        "queue_status": {
            "total": 0,
            "scheduled": 0,
            "triage": 0,
            "todo_ready": 0,
            "running": 0,
            "blocked": 0,
            "done": 0,
        },
        "current_task": None,
        "actions_planned": [],
        "dispatch_recommendation": {"should_dispatch": False, "task_id": None, "reason": ""},
        "needs_user": [],
        "report": "ok",
    }
    payload.update(overrides)
    return payload


def test_extract_inspector_json_accepts_whole_json():
    text = json.dumps(_valid_inspector_payload())

    extracted, diagnostics = kq.extract_inspector_json_text(text)

    assert json.loads(extracted)["inspector"] == "codex-kanban-heartbeat-inspector"
    assert diagnostics["json_candidate_source"] == "whole_output"


def test_extract_inspector_json_accepts_markdown_fence():
    text = "Here:\n```json\n" + json.dumps(_valid_inspector_payload()) + "\n```"

    extracted, diagnostics = kq.extract_inspector_json_text(text)

    assert json.loads(extracted)["summary"] == "ok"
    assert diagnostics["json_candidate_found"] is True


def test_extract_inspector_json_accepts_text_wrapped_object():
    text = "prefix " + json.dumps(_valid_inspector_payload(summary="wrapped")) + " suffix"

    extracted, _diagnostics = kq.extract_inspector_json_text(text)

    assert json.loads(extracted)["summary"] == "wrapped"


def test_extract_inspector_json_prefers_inspector_object():
    other = json.dumps({"status": "noise"})
    inspector = json.dumps(_valid_inspector_payload(summary="selected"))

    extracted, _diagnostics = kq.extract_inspector_json_text(f"{other}\n{inspector}")

    assert json.loads(extracted)["summary"] == "selected"


def test_extract_inspector_json_reports_missing_candidate():
    with pytest.raises(kq.InspectorError) as err:
        kq.extract_inspector_json_text("no json here")

    assert err.value.failure_stage == "json_extract"
    assert err.value.error_code == "codex_json_not_found"


def test_extract_inspector_json_reports_malformed_candidate():
    with pytest.raises(kq.InspectorError) as err:
        kq.extract_inspector_json_text('{"inspector": ')

    assert err.value.failure_stage == "json_parse"
    assert err.value.error_code == "codex_json_parse_failed"


def test_parse_inspector_json_reports_schema_validation_stage():
    payload = _valid_inspector_payload()
    del payload["queue_status"]["running"]

    with pytest.raises(kq.InspectorError) as err:
        kq.parse_codex_inspector_json(json.dumps(payload))

    assert err.value.failure_stage == "schema_validation"
    assert err.value.error_code == "codex_schema_validation_failed"
    assert err.value.diagnostics["schema_error_path"] == "$.queue_status"
    assert err.value.diagnostics["schema_error_kind"] == "missing_required"


def test_parse_inspector_json_accepts_external_heartbeat_prompt_shape():
    payload = {
        "inspector": "codex-kanban-heartbeat",
        "board": "personal-queue",
        "mode": "safe",
        "checked_at": "2026-05-22T00:00:00+00:00",
        "summary": "대기 중인 작업이 있습니다.",
        "queue_status": {
            "total": 3,
            "scheduled": 0,
            "triage": 0,
            "todo": 1,
            "ready": 1,
            "running": 0,
            "blocked": 1,
            "done": 0,
            "archived": 0,
        },
        "current_task": {
            "id": "task-1",
            "title": "sample",
            "status": "ready",
            "progress": {
                "completed": 0,
                "total": 5,
                "percent": 0,
                "bar": "[░░░░░░░░░░] 0%",
                "source": "acceptance_criteria",
            },
            "last_heartbeat": "",
            "stale": False,
            "blocker": "",
            "next_action": "wait",
        },
        "actions_planned": [
            {
                "task_id": "task-1",
                "action": "dispatch_candidate",
                "reason": "ready",
                "safe_to_apply": False,
                "kanban_comment": "",
                "requires_user": False,
            }
        ],
        "dispatch_recommendation": {
            "safe_to_dispatch": True,
            "task_id": "task-1",
            "title": "sample",
            "reason": "ready",
        },
        "needs_user": [
            {
                "task_id": "task-2",
                "title": "blocked",
                "question": "확인이 필요합니다.",
                "reason": "blocked",
            }
        ],
        "report": {"should_notify_discord": False, "message": "요약"},
    }

    result = kq.parse_codex_inspector_json(json.dumps(payload, ensure_ascii=False))

    assert result["inspector"] == "codex-kanban-heartbeat-inspector"
    assert result["actual_codex_invoked"] is False
    assert result["queue_status"]["todo_ready"] == 2
    assert result["current_task"]["task_id"] == "task-1"
    assert result["dispatch_recommendation"]["should_dispatch"] is True
    assert result["report"] == "요약"


def test_sanitized_diagnostics_drops_raw_sensitive_fields():
    diagnostics = kq._sanitize_diagnostics({
        "stdout": "token abc",
        "stderr": "secret abc",
        "stdout_len": 10,
        "stderr_error_class": "auth",
        "schema_error_message_sanitized": "token abc",
    })

    assert "stdout" not in diagnostics
    assert "stderr" not in diagnostics
    assert diagnostics["stdout_len"] == 10
    assert diagnostics["stderr_error_class"] == "auth"
    assert diagnostics["schema_error_message_sanitized"] == "[REDACTED]"


def test_watchdog_dry_run_renders_queue_report(kanban_home):
    result = kq.watchdog_dry_run(board="default")

    assert "[Hermes Queue]" in result["report_text"]
    assert "Total: 0" in result["report_text"]
    assert "discord_preview" in result["report"]
    assert result["actions_applied"] == []


def test_queue_status_report_shows_running_progress(kanban_home):
    body = "# Acceptance Criteria\n- [x] first\n- [ ] second\n"
    with kb.connect() as conn:
        running = kb.create_task(conn, title="running task", body=body, assignee="alice")
        kb.claim_task(conn, running)
        kb.create_task(conn, title="next task", assignee="alice")

    report = kq.run_queue_status_slash("/queue-status --board default")

    assert "[Hermes Queue Status]" in report
    assert "running task" in report
    assert "next task" in report
    assert "진행률:" in report
    assert "50%" in report


def test_kanban_queue_status_slash_subcommand(kanban_home):
    with kb.connect() as conn:
        running = kb.create_task(
            conn,
            title="slash running task",
            body="# Acceptance Criteria\n- [x] done\n- [ ] left\n",
            assignee="alice",
        )
        kb.claim_task(conn, running)

    report = kc.run_slash("queue-status default --no-log")

    assert "[Hermes Queue Status]" in report
    assert "slash running task" in report
    assert "50%" in report


def test_enqueue_result_includes_task_enqueued_event(kanban_home):
    result = kq.enqueue_task("/enqueue priority:high ship event", source="cli")

    assert result["events"][0]["type"] == "task_enqueued"
    assert result["events"][0]["task_id"] == result["task_id"]
    assert result["events"][0]["board"] == "default"


def test_queue_events_include_progress_changed(kanban_home):
    with kb.connect() as conn:
        running = kb.create_task(
            conn,
            title="running",
            body="# Acceptance Criteria\n- [x] one\n- [ ] two\n",
            assignee="alice",
        )
        kb.claim_task(conn, running)

    result = kq.watchdog_dry_run(board="default")
    event = next(e for e in result["events"] if e["type"] == "progress_changed")

    assert event["task_id"] == running
    assert event["progress"]["percent"] == 50
    assert event["dedupe_key"].endswith(":50")


def test_queue_events_include_stale_detected(kanban_home):
    with kb.connect() as conn:
        running = kb.create_task(conn, title="old running", assignee="alice")
        kb.claim_task(conn, running)
        old = int(time.time()) - 100
        conn.execute(
            "UPDATE tasks SET last_heartbeat_at = ?, started_at = ? WHERE id = ?",
            (old, old, running),
        )
        conn.commit()

    result = kq.watchdog_dry_run(board="default", stale_after=1)
    event = next(e for e in result["events"] if e["type"] == "stale_detected")

    assert event["severity"] == "warning"
    assert event["requires_user"] is True
    assert event["task_id"] == running


def test_queue_events_include_scheduled_due(kanban_home):
    due_body = "# Schedule\n2000-01-01 09:00\n\n# Acceptance Criteria\n- [ ] wait\n"
    with kb.connect() as conn:
        due = kb.create_task(conn, title="due scheduled", body=due_body, assignee="alice", triage=True)

    result = kq.watchdog_dry_run(board="default")
    event = next(e for e in result["events"] if e["type"] == "scheduled_due")

    assert event["task_id"] == due
    assert event["status"] == "triage"


def test_queue_events_include_dispatch_candidate(kanban_home):
    with kb.connect() as conn:
        ready = kb.create_task(conn, title="ready", assignee="alice")

    result = kq.watchdog_dry_run(board="default")
    event = next(e for e in result["events"] if e["type"] == "dispatch_candidate")

    assert event["task_id"] == ready
    assert event["status"] == "ready"


def test_queue_events_include_dispatch_started(kanban_home, all_assignees_spawnable):
    with kb.connect() as conn:
        ready = kb.create_task(conn, title="ready", assignee="alice")

    result = kq.watchdog_managed_apply(
        board="default",
        mode="managed",
        spawn_fn=lambda task, workspace, board=None: 1234,
    )
    event = next(e for e in result["events"] if e["type"] == "dispatch_started")

    assert event["task_id"] == ready
    assert event["status"] == "running"


def test_queue_event_dedupe_key_is_stable_for_same_state(kanban_home):
    with kb.connect() as conn:
        ready = kb.create_task(conn, title="ready", assignee="alice")

    first = kq.watchdog_dry_run(board="default")
    second = kq.watchdog_dry_run(board="default")
    first_event = next(e for e in first["events"] if e["task_id"] == ready)
    second_event = next(e for e in second["events"] if e["task_id"] == ready)

    assert first_event["dedupe_key"] == second_event["dedupe_key"]


def test_kanban_queue_watchdog_dry_run_result_includes_events(kanban_home):
    out = kc.run_slash("queue-watchdog --dry-run")
    data = json.loads(out)

    assert "events" in data
    assert isinstance(data["events"], list)
    assert "discord_preview" in data["report"]


def test_filter_reportable_events_includes_warning_error_and_requires_user():
    events = [
        {
            "type": "dispatch_candidate",
            "severity": "info",
            "board": "default",
            "task_id": "a",
            "title": "candidate",
            "status": "ready",
            "progress": {"completed": 0, "total": 0, "percent": 0, "bar": ""},
            "message": "candidate",
            "requires_user": False,
            "created_at": "now",
            "dedupe_key": "candidate",
        },
        {
            "type": "custom",
            "severity": "warning",
            "board": "default",
            "task_id": "b",
            "title": "warn",
            "status": "running",
            "progress": {"completed": 0, "total": 0, "percent": 0, "bar": ""},
            "message": "warn",
            "requires_user": False,
            "created_at": "now",
            "dedupe_key": "warn",
        },
        {
            "type": "custom",
            "severity": "info",
            "board": "default",
            "task_id": "c",
            "title": "need",
            "status": "blocked",
            "progress": {"completed": 0, "total": 0, "percent": 0, "bar": ""},
            "message": "need",
            "requires_user": True,
            "created_at": "now",
            "dedupe_key": "need",
        },
    ]

    filtered = kq.filter_reportable_events(events)

    assert [event["dedupe_key"] for event in filtered] == ["warn", "need"]


def test_filter_reportable_events_dedupes_same_key():
    event = {
        "type": "stale_detected",
        "severity": "warning",
        "board": "default",
        "task_id": "a",
        "title": "stale",
        "status": "running",
        "progress": {"completed": 0, "total": 0, "percent": 0, "bar": ""},
        "message": "stale",
        "requires_user": True,
        "created_at": "now",
        "dedupe_key": "same",
    }

    assert len(kq.filter_reportable_events([event, dict(event)])) == 1


def _report_event(**overrides):
    event = {
        "type": "stale_detected",
        "severity": "warning",
        "board": "default",
        "task_id": "a",
        "title": "stale",
        "status": "running",
        "progress": {"completed": 0, "total": 2, "percent": 0, "bar": ""},
        "message": "stale",
        "requires_user": True,
        "created_at": "now",
        "dedupe_key": "stale:a",
    }
    event.update(overrides)
    return event


def test_filter_throttled_events_allows_without_state():
    allowed, throttled = kq.filter_throttled_events([_report_event()], state={"events": {}}, now=1000)

    assert len(allowed) == 1
    assert throttled == []


def test_filter_throttled_events_suppresses_within_window():
    event = _report_event()
    state = kq.update_queue_report_state({"events": {}}, [event], now=1000)

    allowed, throttled = kq.filter_throttled_events([event], state=state, now=1100)

    assert allowed == []
    assert throttled[0]["dedupe_key"] == event["dedupe_key"]
    assert throttled[0]["throttle"]["suppressed"] is True


def test_filter_throttled_events_allows_after_window():
    event = _report_event()
    state = kq.update_queue_report_state({"events": {}}, [event], now=1000)

    allowed, throttled = kq.filter_throttled_events([event], state=state, now=5000)

    assert len(allowed) == 1
    assert throttled == []


def test_filter_throttled_events_allows_progress_percent_change():
    event = _report_event(
        type="progress_changed",
        severity="info",
        requires_user=False,
        progress={"completed": 1, "total": 2, "percent": 50, "bar": "[x] 50%"},
        dedupe_key="progress:a",
    )
    state = kq.update_queue_report_state({"events": {}}, [event], now=1000)
    changed = dict(event)
    changed["progress"] = {"completed": 2, "total": 2, "percent": 100, "bar": "[x] 100%"}

    allowed, throttled = kq.filter_throttled_events([changed], state=state, now=1100)

    assert len(allowed) == 1
    assert throttled == []


def test_dry_run_report_reads_but_does_not_write_throttle_state(kanban_home):
    with kb.connect() as conn:
        running = kb.create_task(conn, title="running", assignee="alice")
        kb.claim_task(conn, running)

    result = kq.watchdog_dry_run(board="default")
    state_path = Path(result["report"]["persistent_throttle"]["state_path"])

    assert result["report"]["persistent_throttle"]["write_enabled"] is False
    assert not state_path.exists()


def test_dry_run_execution_lock_does_not_write_owner_state(kanban_home):
    kq.watchdog_dry_run(board="default")
    lock_path = kanban_home / "cache" / "queue-watchdog.lock"

    assert lock_path.exists()
    assert lock_path.read_text(encoding="utf-8") == ""


def test_safe_report_success_updates_throttle_state(kanban_home):
    with kb.connect() as conn:
        running = kb.create_task(conn, title="running", assignee="alice")
        kb.claim_task(conn, running)

    result = kq.watchdog_safe_report(board="default")
    state_path = Path(result["report"]["persistent_throttle"]["state_path"])

    assert result["report"]["state_updated"] is True
    assert state_path.exists()
    data = json.loads(state_path.read_text(encoding="utf-8"))
    assert data["events"]


def test_reporter_throttle_state_update_uses_lock(kanban_home, monkeypatch):
    event = _report_event()
    acquired = []
    original = kq.QueueFileLock

    class RecordingLock(original):
        def __enter__(self):
            if str(self.path).endswith(".queue-reporter-throttle.json.lock"):
                acquired.append(self.path.name)
            return super().__enter__()

    monkeypatch.setattr(kq, "QueueFileLock", RecordingLock)

    result = {
        "board": "default",
        "events": [event],
        "report": {
            "events": [event],
            "persistent_throttle": {
                "state_path": str(kanban_home / "cache" / "queue-reporter-throttle.json")
            },
        },
    }
    assert kq._mark_queue_report_state_updated(result) is True

    assert acquired == [".queue-reporter-throttle.json.lock"]


def test_reporter_lock_failure_skips_discord_send(kanban_home, monkeypatch):
    with kb.connect() as conn:
        running = kb.create_task(conn, title="running", assignee="alice")
        kb.claim_task(conn, running)
    calls = []
    original = kq.QueueFileLock

    class FailingReportLock(original):
        def __enter__(self):
            if str(self.path).endswith(".queue-reporter-throttle.json.lock"):
                raise kq.QueueLockError("busy")
            return super().__enter__()

    monkeypatch.setattr(kq, "QueueFileLock", FailingReportLock)

    result = kq.watchdog_safe_report(
        board="default",
        notify_discord=True,
        discord_sender=lambda message: calls.append(message),
    )

    assert calls == []
    assert result["actions_applied"] == []
    assert result["report"]["state_updated"] is False
    assert result["report"]["sent_discord"] is False


def test_notify_discord_not_called_without_flag(kanban_home):
    with kb.connect() as conn:
        running = kb.create_task(conn, title="running", assignee="alice")
        kb.claim_task(conn, running)
    calls = []

    result = kq.watchdog_safe_report(board="default", discord_sender=lambda message: calls.append(message))

    assert calls == []
    assert result["report"]["sent_discord"] is False


def test_notify_discord_calls_injected_sender(kanban_home):
    with kb.connect() as conn:
        running = kb.create_task(conn, title="running", assignee="alice")
        kb.claim_task(conn, running)
    calls = []

    def sender(message):
        calls.append(message)
        return {"success": True}

    result = kq.watchdog_safe_report(board="default", notify_discord=True, discord_sender=sender)

    assert len(calls) == 1
    assert result["report"]["sent_discord"] is True


def test_notify_discord_failure_does_not_fail_watchdog(kanban_home):
    with kb.connect() as conn:
        running = kb.create_task(conn, title="running", assignee="alice")
        kb.claim_task(conn, running)

    result = kq.watchdog_safe_report(
        board="default",
        notify_discord=True,
        discord_sender=lambda message: {"success": False, "error": "token abc123 failed"},
    )

    assert result["actions_applied"] == [{"action": "comment", "task_id": running}]
    assert result["report"]["sent_discord"] is False
    assert result["report"]["discord_error"] == "[REDACTED]"


def test_progress_changed_dedupe_key_is_percent_sensitive(kanban_home):
    with kb.connect() as conn:
        running = kb.create_task(
            conn,
            title="running",
            body="# Acceptance Criteria\n- [ ] one\n- [ ] two\n",
            assignee="alice",
        )
        kb.claim_task(conn, running)

    first = kq.watchdog_dry_run(board="default")
    with kb.connect() as conn:
        conn.execute(
            "UPDATE tasks SET body = ? WHERE id = ?",
            ("# Acceptance Criteria\n- [x] one\n- [ ] two\n", running),
        )
        conn.commit()
    second = kq.watchdog_dry_run(board="default")

    first_progress = next(e for e in first["events"] if e["type"] == "progress_changed")
    second_progress = next(e for e in second["events"] if e["type"] == "progress_changed")
    assert first_progress["dedupe_key"] != second_progress["dedupe_key"]


def test_render_discord_queue_events_creates_preview_and_redacts():
    events = [
        {
            "type": "needs_user",
            "severity": "warning",
            "board": "default",
            "task_id": "t1",
            "title": "Check token",
            "status": "blocked",
            "progress": {"completed": 0, "total": 1, "percent": 0, "bar": "[░] 0%"},
            "message": "token: abc123 needs review",
            "requires_user": True,
            "created_at": "now",
            "dedupe_key": "need",
        }
    ]

    preview = kq.render_discord_queue_events(events)

    assert "[Hermes Queue]" in preview
    assert "needs_user" in preview
    assert "abc123" not in preview
    assert "[REDACTED]" in preview


def test_render_dashboard_queue_events_payload():
    events = [
        {
            "type": "stale_detected",
            "severity": "warning",
            "board": "default",
            "task_id": "t1",
            "title": "stale",
            "status": "running",
            "progress": {"completed": 0, "total": 0, "percent": 0, "bar": ""},
            "message": "stale",
            "requires_user": True,
            "created_at": "now",
            "dedupe_key": "stale",
        }
    ]

    payload = kq.render_dashboard_queue_events(events)

    assert payload["type"] == "hermes_queue_events"
    assert payload["summary"]["total_events"] == 1
    assert payload["summary"]["warnings"] == 1
    assert payload["summary"]["requires_user"] == 1


def test_watchdog_safe_report_comments_on_running_task_only(kanban_home):
    with kb.connect() as conn:
        running = kb.create_task(
            conn,
            title="running",
            body="# Acceptance Criteria\n- [x] one\n- [ ] two\n",
            assignee="alice",
        )
        ready = kb.create_task(conn, title="ready", assignee="alice")
        kb.claim_task(conn, running)

    result = kq.watchdog_safe_report(board="default")

    assert result["actions_applied"] == [{"action": "comment", "task_id": running}]
    with kb.connect() as conn:
        comments = kb.list_comments(conn, running)
        assert kb.get_task(conn, ready).status == "ready"
    assert any("[Hermes Queue]" in c.body and "Progress: [█████░░░░░] 50%" in c.body for c in comments)


def test_watchdog_safe_report_suppresses_duplicate_comment(kanban_home):
    with kb.connect() as conn:
        running = kb.create_task(
            conn,
            title="running",
            body="# Acceptance Criteria\n- [ ] one\n",
            assignee="alice",
        )
        kb.claim_task(conn, running)

    first = kq.watchdog_safe_report(board="default")
    second = kq.watchdog_safe_report(board="default")

    assert first["actions_applied"] == [{"action": "comment", "task_id": running}]
    assert second["actions_applied"] == []
    assert any(a["action"] == "suppress_duplicate_report" for a in second["actions_planned"])
    with kb.connect() as conn:
        comments = kb.list_comments(conn, running)
    assert len([c for c in comments if c.author == "queue-watchdog"]) == 1


def test_watchdog_safe_report_comments_when_progress_changes(kanban_home):
    body = "# Acceptance Criteria\n- [ ] one\n- [ ] two\n"
    with kb.connect() as conn:
        running = kb.create_task(conn, title="running", body=body, assignee="alice")
        kb.claim_task(conn, running)

    kq.watchdog_safe_report(board="default")
    with kb.connect() as conn:
        conn.execute(
            "UPDATE tasks SET body = ? WHERE id = ?",
            (body.replace("- [ ] one", "- [x] one"), running),
        )
        conn.commit()

    result = kq.watchdog_safe_report(board="default")

    assert result["actions_applied"] == [{"action": "comment", "task_id": running}]
    with kb.connect() as conn:
        comments = kb.list_comments(conn, running)
    assert len([c for c in comments if c.author == "queue-watchdog"]) == 2


def test_watchdog_safe_report_rejects_non_safe_mode(kanban_home):
    with pytest.raises(ValueError, match="mode=safe"):
        kq.watchdog_safe_report(board="default", mode="managed")


def test_watchdog_managed_apply_promotes_one_due_scheduled_task(kanban_home):
    due_body = "# Schedule\n2000-01-01 09:00\n\n# Acceptance Criteria\n- [ ] wait\n"
    with kb.connect() as conn:
        first = kb.create_task(conn, title="first due", body=due_body, assignee="alice", triage=True)
        second = kb.create_task(conn, title="second due", body=due_body, assignee="alice", triage=True)

    result = kq.watchdog_managed_apply(board="default", mode="managed")

    assert result["actions_applied"][0]["action"] == "promote_scheduled_due"
    assert result["actions_applied"][0]["task_id"] == first
    with kb.connect() as conn:
        assert kb.get_task(conn, first).status == "ready"
        assert kb.get_task(conn, second).status == "triage"
        comments = kb.list_comments(conn, first)
    assert any("became due" in c.body for c in comments)


def test_watchdog_managed_apply_holds_when_running_exists(kanban_home):
    due_body = "# Schedule\n2000-01-01 09:00\n\n# Acceptance Criteria\n- [ ] wait\n"
    with kb.connect() as conn:
        running = kb.create_task(conn, title="running", assignee="alice")
        due = kb.create_task(conn, title="due", body=due_body, assignee="alice", triage=True)
        kb.claim_task(conn, running)

    result = kq.watchdog_managed_apply(board="default", mode="managed")

    assert result["actions_applied"] == []
    assert "running task exists" in result["summary"]
    with kb.connect() as conn:
        assert kb.get_task(conn, due).status == "triage"


def test_watchdog_managed_apply_rejects_non_managed_mode(kanban_home):
    with pytest.raises(ValueError, match="mode=managed"):
        kq.watchdog_managed_apply(board="default", mode="safe")


def test_watchdog_managed_apply_dispatches_one_ready_task(kanban_home, all_assignees_spawnable):
    spawned = []

    def fake_spawn(task, workspace, board=None):
        spawned.append((task.id, workspace, board))
        return 4321

    with kb.connect() as conn:
        first = kb.create_task(conn, title="first ready", assignee="alice", priority=10)
        second = kb.create_task(conn, title="second ready", assignee="alice", priority=0)

    result = kq.watchdog_managed_apply(
        board="default",
        mode="managed",
        spawn_fn=fake_spawn,
    )

    assert result["actions_applied"] == [
        {"action": "dispatch", "task_id": first, "assignee": "alice", "workspace": spawned[0][1]}
    ]
    assert len(spawned) == 1
    with kb.connect() as conn:
        assert kb.get_task(conn, first).status == "running"
        assert kb.get_task(conn, second).status == "ready"


def test_watchdog_managed_apply_dispatch_rechecks_running(kanban_home, all_assignees_spawnable):
    with kb.connect() as conn:
        running = kb.create_task(conn, title="running", assignee="alice")
        ready = kb.create_task(conn, title="ready", assignee="alice")
        kb.claim_task(conn, running)

    result = kq.watchdog_managed_apply(board="default", mode="managed", spawn_fn=lambda task, ws: 1)

    assert result["actions_applied"] == []
    assert "running task exists" in result["summary"]
    with kb.connect() as conn:
        assert kb.get_task(conn, ready).status == "ready"


def test_watchdog_dry_run_reports_inspector_failure_without_secrets(kanban_home):
    def fake_inspector(_snapshot):
        raise RuntimeError("token abc failed")

    result = kq.watchdog_dry_run(
        board="default",
        codex_inspector=True,
        allow_external_inspector=True,
        inspector_fn=fake_inspector,
    )

    assert result["inspector"]["error"] == "[REDACTED]"
    assert result["inspector"]["response_parsed"] is False
    assert result["inspector_result"] is None
    assert result["inspector_error"] == "[REDACTED]"
    assert result["needs_user"][0]["reason"] == "inspector failed"
    assert any(e["type"] == "watchdog_error" and e["severity"] == "warning" for e in result["events"])
    assert result["actions_applied"] == []


def test_watchdog_dry_run_reports_schema_validation_failure_as_warning(kanban_home):
    invalid_payload = {
        "inspector": "codex-kanban-heartbeat-inspector",
        "actual_codex_invoked": True,
        "board": "default",
    }

    result = kq.watchdog_dry_run(
        board="default",
        codex_inspector=True,
        allow_external_inspector=True,
        inspector_provider="codex_exec",
        inspector_fn=lambda _snapshot: kq.validate_inspector_response_schema(invalid_payload),
    )

    assert result["inspector"]["provider"] == "codex_exec"
    assert result["inspector"]["schema_enforced"] is True
    assert result["inspector"]["response_parsed"] is True
    assert result["inspector"]["response_validated"] is False
    assert result["inspector"]["failure_stage"] == "schema_validation"
    assert result["inspector"]["error_code"] == "codex_schema_validation_failed"
    assert result["inspector"]["sanitized_diagnostics"]["schema_error_kind"] == "missing_required"
    assert result["inspector_error"]
    assert any(e["type"] == "watchdog_error" and e["severity"] == "warning" for e in result["events"])


def test_kanban_queue_watchdog_slash_outputs_json(kanban_home):
    out = kc.run_slash("queue-watchdog --dry-run")
    data = json.loads(out)

    assert data["board"] == "default"
    assert data["mode"] == "safe"
    assert data["actions_applied"] == []


def _queue_watchdog_args(**overrides):
    values = {
        "scheduler_safe_defaults": False,
        "scheduler_managed_defaults": False,
        "dry_run": False,
        "safe_report": False,
        "managed_apply": False,
        "notify_discord": False,
        "board": "default",
        "mode": "safe",
        "max_running": 1,
        "progress_bar_width": 10,
        "stale_after": None,
        "max_fail_count": None,
        "codex_inspector": False,
        "allow_external_inspector": False,
        "inspector_provider": None,
        "lock_enabled": True,
        "lock_timeout": None,
        "stale_lock_after": None,
        "report_state_lock_timeout": None,
    }
    values.update(overrides)
    return argparse.Namespace(**values)


def test_queue_watchdog_dry_run_prints_korean_summary_to_stderr(kanban_home, capsys):
    assert kc._cmd_queue_watchdog(_queue_watchdog_args(dry_run=True)) == 0
    captured = capsys.readouterr()
    data = json.loads(captured.out)

    assert data["actions_applied"] == []
    assert "Queue Watchdog dry-run 결과" in captured.err
    assert "Throttle state 쓰기: 비활성화" in captured.err
    assert "dry-run 모드에서는 Kanban 상태 변경" in captured.err


def test_scheduler_safe_defaults_prints_korean_summary_to_stderr(kanban_home, capsys):
    assert kc._cmd_queue_watchdog(_queue_watchdog_args(scheduler_safe_defaults=True)) == 0
    captured = capsys.readouterr()
    data = json.loads(captured.out)

    assert data["scheduler_job"]["name"] == "queue-watchdog-safe"
    assert "Queue Watchdog 안전 스케줄러가 생성되었습니다." in captured.err
    assert "작업 이름: queue-watchdog-safe" in captured.err
    assert "Managed apply: 비활성화" in captured.err


def test_scheduler_managed_defaults_prints_korean_warning(kanban_home, monkeypatch, capsys):
    original_config = kq._queue_config
    monkeypatch.setattr(
        kq,
        "_queue_config",
        lambda: {**original_config(), "scheduler_default_mode": "managed"},
    )

    assert kc._cmd_queue_watchdog(_queue_watchdog_args(scheduler_managed_defaults=True)) == 0
    captured = capsys.readouterr()
    data = json.loads(captured.out)

    assert data["scheduler_job"]["name"] == "queue-watchdog-managed"
    assert "Managed 스케줄러는 ready 상태의 Kanban 작업을 실제로 dispatch할 수 있습니다." in captured.err
    assert "queue.scheduler_default_mode 값이 managed여야 합니다." in captured.err
    assert "Managed apply: 활성화" in captured.err


def test_enqueue_command_registered():
    from hermes_cli.commands import resolve_command, should_bypass_active_session

    cmd = resolve_command("enqueue")
    assert cmd is not None
    assert cmd.name == "enqueue"
    assert should_bypass_active_session("enqueue")


def test_scheduler_safe_job_defaults_to_safe_no_dispatch(kanban_home):
    job_args = kq.queue_watchdog_scheduler_args(board="default")
    script_path = kanban_home / "scripts" / job_args["script"]
    script_text = script_path.read_text(encoding="utf-8")

    assert job_args["name"] == "queue-watchdog-safe"
    assert job_args["schedule"] == "every 5m"
    assert job_args["no_agent"] is True
    assert "--safe-report" in script_text
    assert "--managed-apply" not in script_text
    assert "--notify-discord" not in script_text


def test_scheduler_safe_job_can_enable_codex_exec_inspector_from_config(kanban_home, monkeypatch):
    original_config = kq._queue_config
    monkeypatch.setattr(
        kq,
        "_queue_config",
        lambda: {
            **original_config(),
            "codex_inspector_enabled": True,
            "codex_inspector_provider": "codex_exec",
            "codex_inspector_allow_external": True,
        },
    )

    job_args = kq.queue_watchdog_scheduler_args(board="default")
    script_text = (kanban_home / "scripts" / job_args["script"]).read_text(encoding="utf-8")

    assert "--safe-report" in script_text
    assert "--codex-inspector" in script_text
    assert "--allow-external-inspector" in script_text
    assert "--inspector-provider', 'codex_exec" in script_text
    assert "--managed-apply" not in script_text


def test_scheduler_managed_job_requires_explicit_config(kanban_home):
    with pytest.raises(ValueError, match="scheduler_default_mode=managed"):
        kq.create_queue_watchdog_scheduler_job(managed=True, board="default")


def test_scheduler_managed_job_args_are_explicit(kanban_home):
    job_args = kq.queue_watchdog_scheduler_args(managed=True, board="default", notify_discord=True)
    script_text = (kanban_home / "scripts" / job_args["script"]).read_text(encoding="utf-8")

    assert job_args["name"] == "queue-watchdog-managed"
    assert "--managed-apply" in script_text
    assert "--mode', 'managed" in script_text
    assert "--notify-discord" in script_text


def test_queue_e2e_smoke_safe_scheduler_and_no_agent_path(kanban_home):
    enqueue_out = kq.run_enqueue_slash(
        "/enqueue priority:high assignee:alice repo:hermes E2E queue smoke",
        source="cli",
        requested_by="tester",
    )
    assert enqueue_out.startswith("Created ")

    with kb.connect() as conn:
        tasks = kb.list_tasks(conn, include_archived=False)
        assert len(tasks) == 1
        task = tasks[0]
        assert task.status == "triage"
        assert "# Original Request" in task.body
        assert "# Acceptance Criteria" in task.body
        assert kq.calculate_progress(task.body)["percent"] == 0
        assert kb.specify_triage_task(conn, task.id, author="tester") is True
        assert kb.claim_task(conn, task.id) is not None

    dry_run = kq.watchdog_dry_run(board="default")
    state_path = Path(dry_run["report"]["persistent_throttle"]["state_path"])
    assert dry_run["actions_applied"] == []
    assert dry_run["running_count"] == 1
    assert dry_run["report"]["persistent_throttle"]["write_enabled"] is False
    assert not state_path.exists()

    discord_calls = []
    safe_report = kq.watchdog_safe_report(
        board="default",
        mode="safe",
        discord_sender=lambda message: discord_calls.append(message),
    )
    assert safe_report["actions_applied"] == [{"action": "comment", "task_id": task.id}]
    assert safe_report["report"]["comment_added"] is True
    assert safe_report["report"]["state_updated"] is True
    assert safe_report["report"]["sent_discord"] is False
    assert discord_calls == []
    assert state_path.exists()

    duplicate = kq.watchdog_safe_report(board="default", mode="safe")
    assert duplicate["actions_applied"] == []
    assert any(a["action"] == "suppress_duplicate_report" for a in duplicate["actions_planned"])
    with kb.connect() as conn:
        comments = kb.list_comments(conn, task.id)
    assert len([c for c in comments if c.author == "queue-watchdog"]) == 1

    scheduler_payload = json.loads(
        kq.run_watchdog_cli(["--scheduler-safe-defaults", "--board", "default"])
    )
    job = scheduler_payload["scheduler_job"]
    script_text = (kanban_home / "scripts" / job["script"]).read_text(encoding="utf-8")
    assert job["name"] == "queue-watchdog-safe"
    assert job["no_agent"] is True
    assert "--safe-report" in script_text
    assert "--mode', 'safe" in script_text
    assert "--managed-apply" not in script_text
    assert "--notify-discord" not in script_text

    from cron.scheduler import run_job

    success, doc, final_response, error = run_job(job)
    assert success is True
    assert error is None
    assert "**Mode:** no_agent (script)" in doc
    cron_result = json.loads(final_response)
    assert cron_result["mode"] == "safe"
    assert cron_result["report"]["sent_discord"] is False
    assert cron_result["actions_applied"] == []


def test_queue_e2e_smoke_managed_dispatch_uses_test_board_and_mock_spawn(
    kanban_home, all_assignees_spawnable
):
    held_board = "managed-smoke-held"
    with kb.connect(board=held_board) as conn:
        running = kb.create_task(conn, title="running", assignee="alice")
        ready = kb.create_task(conn, title="ready", assignee="alice")
        assert kb.claim_task(conn, running) is not None

    spawned = []
    held = kq.watchdog_managed_apply(
        board=held_board,
        mode="managed",
        spawn_fn=lambda task, workspace, board=None: spawned.append((task.id, workspace, board)) or 1,
    )
    assert held["actions_applied"] == []
    assert spawned == []
    with kb.connect(board=held_board) as conn:
        assert kb.get_task(conn, ready).status == "ready"

    dispatch_board = "managed-smoke-dispatch"
    with kb.connect(board=dispatch_board) as conn:
        first = kb.create_task(conn, title="first ready", assignee="alice", priority=10)
        second = kb.create_task(conn, title="second ready", assignee="alice", priority=0)

    dispatched = kq.watchdog_managed_apply(
        board=dispatch_board,
        mode="managed",
        spawn_fn=lambda task, workspace, board=None: spawned.append((task.id, workspace, board)) or 4321,
    )
    assert dispatched["actions_applied"] == [
        {"action": "dispatch", "task_id": first, "assignee": "alice", "workspace": spawned[-1][1]}
    ]
    assert [item[0] for item in spawned] == [first]
    with kb.connect(board=dispatch_board) as conn:
        assert kb.get_task(conn, first).status == "running"
        assert kb.get_task(conn, second).status == "ready"
