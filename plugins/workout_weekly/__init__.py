"""Discord confirmation hook for weekly workout automation."""

from __future__ import annotations

import logging
import os
from typing import Any

from cron.workout import (
    PendingWorkoutConfirmation,
    WorkoutSheetAppendStateStore,
    WeeklyWorkoutStateStore,
    apply_confirmed_plan,
    append_inbody_log_entry,
    append_workout_log_entries,
    build_google_service,
    clear_last_sheet_append,
    draft_from_json,
    draft_to_plan,
    get_workout_config,
    load_workout_log_rows,
    parse_inbody_log_entry,
    parse_workout_data_command,
    parse_workout_decision,
    parse_workout_log_entries,
    post_discord_message,
    render_discord_draft,
    render_workout_log_summary,
    revise_weekly_draft,
)
from hermes_constants import get_hermes_home

logger = logging.getLogger(__name__)


def _state_store() -> WeeklyWorkoutStateStore:
    return WeeklyWorkoutStateStore(get_hermes_home() / "cron" / "workout_weekly_state.json")


def _append_state_store() -> WorkoutSheetAppendStateStore:
    return WorkoutSheetAppendStateStore(get_hermes_home() / "cron" / "workout_sheet_append_state.json")


def _allowed_user_ids() -> set[str]:
    raw = os.getenv("WORKOUT_DISCORD_ALLOWED_USER_IDS") or os.getenv("DISCORD_ALLOWED_USER_IDS") or ""
    env_allowed = {part.strip() for part in raw.split(",") if part.strip()}
    try:
        configured = set(get_workout_config().discord_allowed_user_ids)
    except Exception:
        configured = set()
    return configured or env_allowed


def _is_allowed_user(event: Any) -> bool:
    allowed = _allowed_user_ids()
    if not allowed:
        return False
    source = getattr(event, "source", None)
    candidates = {
        str(getattr(source, "user_id", "") or ""),
        str(getattr(source, "user_id_alt", "") or ""),
    }
    return "*" in allowed or bool(allowed.intersection(candidates))


def _is_target_discord_channel(event: Any) -> bool:
    source = getattr(event, "source", None)
    platform = getattr(getattr(source, "platform", None), "value", None)
    if platform != "discord":
        return False
    chat_id = str(getattr(source, "chat_id", "") or "")
    thread_id = str(getattr(source, "thread_id", "") or "")
    parent_chat_id = str(getattr(source, "parent_chat_id", "") or "")

    configured = (os.getenv("WORKOUT_DISCORD_CHANNEL_ID") or os.getenv("DISCORD_WORKOUT_CHANNEL_ID") or "").strip()
    if not configured:
        try:
            configured = (get_workout_config().discord_channel_id or "").strip()
        except Exception:
            configured = ""
    if configured and configured in {chat_id, parent_chat_id}:
        return True

    pending = _state_store().latest_pending_week()
    pending_thread_id = str((pending or {}).get("discord_thread_id") or "")
    if pending_thread_id:
        return pending_thread_id in {chat_id, thread_id}
    return False


def _reply(event: Any, text: str) -> None:
    source = getattr(event, "source", None)
    channel_id = str(getattr(source, "chat_id", "") or "")
    if not channel_id:
        return
    try:
        post_discord_message(channel_id, text)
    except Exception:
        logger.exception("Failed to post workout confirmation reply to Discord")


def _workout_help() -> str:
    return (
        "운동 기록 명령어:\n"
        "- /workout log\\n날짜: 2026-05-19\\n등\\n바벨로우 30kg 8회 4세트\n"
        "- /workout inbody\\n체중: 78.1kg\\n골격근량: 30.5kg\\n체지방률: 30.7%\\n메모: 인바디 사진 입력\n"
        "- /workout today\n"
        "- /workout recent\n"
        "- /workout undo\n"
        "- slash 없이: workout log / workout inbody / workout today / workout recent / workout undo / workout help"
    )



def _handle_workout_data_command(event: Any, action: str) -> dict[str, str]:
    text = getattr(event, "text", "") or ""
    config = get_workout_config()
    append_store = _append_state_store()

    try:
        if action == "help":
            _reply(event, _workout_help())
            return {"action": "skip", "reason": "workout-help"}

        sheets = build_google_service("sheets", "v4", ["https://www.googleapis.com/auth/spreadsheets"])
        if action == "log":
            entries = parse_workout_log_entries(text, timezone_name=config.timezone)
            result = append_workout_log_entries(sheets, config, entries)
            append_store.record_append(result)
            _reply(event, f"운동기록 시트에 {result.row_count}행 추가했습니다.")
            return {"action": "skip", "reason": "workout-log-appended"}

        if action == "inbody":
            entry = parse_inbody_log_entry(text, timezone_name=config.timezone)
            result = append_inbody_log_entry(sheets, config, entry)
            append_store.record_append(result)
            _reply(event, "인바디 시트에 1행 추가했습니다.")
            return {"action": "skip", "reason": "workout-inbody-appended"}

        if action == "today":
            rows = load_workout_log_rows(sheets, config)
            from cron.workout import _local_today

            _reply(event, render_workout_log_summary(rows, title="오늘 운동기록", target_date=_local_today(config.timezone)))
            return {"action": "skip", "reason": "workout-today"}

        if action == "recent":
            rows = load_workout_log_rows(sheets, config)
            _reply(event, render_workout_log_summary(rows, title="최근 운동기록", limit=10))
            return {"action": "skip", "reason": "workout-recent"}

        if action == "undo":
            clear_last_sheet_append(sheets, append_store)
            _reply(event, "최근 /workout log 또는 /workout inbody 추가 범위를 비웠습니다.")
            return {"action": "skip", "reason": "workout-undo"}

        _reply(event, _workout_help())
        return {"action": "skip", "reason": "workout-help"}
    except Exception as exc:
        logger.exception("Workout data command failed")
        _reply(event, f"운동기록 명령 처리 실패: {exc}")
        return {"action": "skip", "reason": "workout-data-error"}


def _apply_confirmed(token: str) -> int:
    config = get_workout_config()
    store = _state_store()
    data = store.load()
    selected = None
    for week in data.get("weeks", {}).values():
        if week.get("token") == token:
            selected = week
            break
    if selected is None:
        raise KeyError("No workout draft found for token")
    if selected.get("calendar_event_ids"):
        return len(selected["calendar_event_ids"])

    draft = draft_from_json(selected["draft"])
    plan = draft_to_plan(draft, timezone_name=config.timezone)
    pending = PendingWorkoutConfirmation(
        token=token,
        status=str(selected.get("status", "pending")),
        plan_id=plan.plan_id,
    )
    service = build_google_service("calendar", "v3", ["https://www.googleapis.com/auth/calendar"])
    results = apply_confirmed_plan(service, config.calendar_id or "primary", pending, plan)
    store.save_calendar_results(token, results)
    return len(results)


def _on_pre_gateway_dispatch(event: Any, **_: Any) -> dict[str, str] | None:
    text = getattr(event, "text", "") or ""
    is_workout_command = bool(parse_workout_data_command(text)) or bool(text.strip().lower().startswith(("/workout", "workout")))
    if not _is_target_discord_channel(event):
        if is_workout_command:
            source = getattr(event, "source", None)
            try:
                configured = get_workout_config().discord_channel_id or ""
            except Exception:
                configured = os.getenv("WORKOUT_DISCORD_CHANNEL_ID") or os.getenv("DISCORD_WORKOUT_CHANNEL_ID") or ""
            logger.info(
                "Ignoring workout command outside configured Discord channel: platform=%s chat_id=%s parent_chat_id=%s thread_id=%s configured_channel_set=%s",
                getattr(getattr(source, "platform", None), "value", None),
                str(getattr(source, "chat_id", "") or ""),
                str(getattr(source, "parent_chat_id", "") or ""),
                str(getattr(source, "thread_id", "") or ""),
                bool(str(configured).strip()),
            )
        return None
    if not _is_allowed_user(event):
        source = getattr(event, "source", None)
        allowed = _allowed_user_ids()
        logger.info(
            "Ignoring workout thread message from unauthorized Discord user: user_id=%s user_id_alt=%s allowed_count=%d wildcard_allowed=%s",
            str(getattr(source, "user_id", "") or ""),
            str(getattr(source, "user_id_alt", "") or ""),
            len(allowed),
            "*" in allowed,
        )
        return {"action": "skip", "reason": "workout-unauthorized-user"}
    data_command = parse_workout_data_command(text)
    if data_command is not None:
        return _handle_workout_data_command(event, data_command.action)

    decision = parse_workout_decision(text)
    if decision is None:
        pending = _state_store().latest_pending_week()
        if pending and pending.get("draft") and pending.get("token"):
            draft = draft_from_json(pending["draft"])
            revision = revise_weekly_draft(draft, text)
            if revision is not None:
                revised, note = revision
                try:
                    posted = post_discord_message(
                        str(getattr(getattr(event, "source", None), "chat_id", "") or ""),
                        f"{note}\n\n{render_discord_draft(revised)}",
                    )
                    _state_store().replace_draft(str(pending["token"]), revised, message_id=str(posted.get("id") or ""))
                    return {"action": "skip", "reason": "workout-revised"}
                except Exception as exc:
                    logger.exception("Workout revision hook failed")
                    _reply(event, f"\uc6b4\ub3d9 \ub8e8\ud2f4 \uc218\uc815 \uc2e4\ud328: {exc}")
                    return {"action": "skip", "reason": "workout-revision-error"}
        source = getattr(event, "source", None)
        pending_thread_id = str((pending or {}).get("discord_thread_id") or "")
        chat_id = str(getattr(source, "chat_id", "") or "")
        thread_id = str(getattr(source, "thread_id", "") or "")
        if pending_thread_id and pending_thread_id in {chat_id, thread_id}:
            _reply(
                event,
                "\uc6b4\ub3d9 \ub8e8\ud2f4 \uc218\uc815 \uc758\ub3c4\ub97c \ud574\uc11d\ud558\uc9c0 \ubabb\ud588\uc2b5\ub2c8\ub2e4. \uc608: \ubaa8\ub4e0 \uc77c\uc815 \uc624\ud6c4 6\uc2dc\ub85c \ubcc0\uacbd / \ud654\uc694\uc77c 19:00\uc73c\ub85c \ubcc0\uacbd / \uc218\uc694\uc77c \uc6b4\ub3d9 \uc81c\uc678",
            )
            return {"action": "skip", "reason": "workout-unrecognized-request"}
        return None

    store = _state_store()
    try:
        token = decision.token
        if token is None:
            pending = store.latest_pending_week()
            if pending is None:
                _reply(event, "확정할 pending 운동 루틴 초안을 찾지 못했습니다.")
                return {"action": "skip", "reason": "workout-pending-missing"}
            token = str(pending["token"])

        if decision.action == "deny":
            store.mark_denied(token)
            _reply(event, "운동 루틴 초안을 거절 상태로 저장했습니다.")
            return {"action": "skip", "reason": "workout-denied"}

        week = store.mark_confirmed(token)
        count = _apply_confirmed(token)
        _reply(
            event,
            f"운동 루틴을 확정했습니다: {week.get('week_start')} / Google Calendar 이벤트 {count}개 반영.",
        )
        return {"action": "skip", "reason": "workout-confirmed"}
    except Exception as exc:
        logger.exception("Workout confirmation hook failed")
        _reply(event, f"운동 루틴 처리 실패: {exc}")
        return {"action": "skip", "reason": "workout-error"}


def register(ctx) -> None:
    ctx.register_hook("pre_gateway_dispatch", _on_pre_gateway_dispatch)
