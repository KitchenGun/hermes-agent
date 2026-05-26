"""Discord Google Calendar bridge for explicit schedule add requests."""

from __future__ import annotations

import hashlib
import logging
import os
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any, Mapping
from zoneinfo import ZoneInfo

from cron.workout import build_google_service, get_workout_config, post_discord_message

logger = logging.getLogger(__name__)
_TIMEZONE = "Asia/Seoul"
_KST = ZoneInfo(_TIMEZONE)
_WEEKDAY_RE = re.compile(
    r"(?:월요일|화요일|수요일|목요일|금요일|토요일|일요일|(?<![가-힣])(?:월|화|수|목|금|토|일)(?![가-힣]))"
)
_DATE_RE = re.compile(
    r"(?:(20\d{2}|\d{2})\s*[.\-/년]\s*)?(\d{1,2})\s*[.\-/월]\s*(\d{1,2})\s*(?:일(?!요일))?"
)
_DATE_RANGE_RE = re.compile(
    r"(?:(20\d{2}|\d{2})\s*[.\-/년]\s*)?"
    r"(\d{1,2})\s*[.\-/월]\s*(\d{1,2})\s*(?:일(?!요일))?"
    r"\s*(?:~|〜|-|–|—|부터|에서)\s*"
    r"(?:(?:(20\d{2}|\d{2})\s*[.\-/년]\s*)?(\d{1,2})\s*[.\-/월]\s*)?"
    r"(\d{1,2})\s*(?:일(?!요일))?"
)
_TIME_RE = re.compile(r"(?:(오전|오후)\s*)?(\d{1,2})(?::(\d{2})|\s*시(?:\s*(\d{1,2})\s*분)?)")
_ADD_RE = re.compile(r"(?:구글\s*)?캘린더|calendar", re.IGNORECASE)
_ADD_VERB_RE = re.compile(r"추가|등록|넣어|만들어|create|add", re.IGNORECASE)
_DELETE_VERB_RE = re.compile(r"삭제|제거|지워|없애|정리|delete|remove", re.IGNORECASE)
_SCHEDULE_RE = re.compile(r"일정|캘린더|calendar", re.IGNORECASE)
_ALLOWED_RE = re.compile(r"[^\w가-힣\s/&+()\-:.]", re.UNICODE)
_SUMMARY_STOP_RE = re.compile(r"^(?:현재|내용|일정으로|확정|수정|Google Calendar|Access Google)", re.IGNORECASE)
_REQUEST_SUFFIX_RE = re.compile(
    r"\s*(?:추가(?:해줘|해|요|해라|해줘라)?|등록(?:해줘|해|요|해라|해줘라)?|넣어(?:줘|라)?|만들어(?:줘|라)?)\s*$",
    re.IGNORECASE,
)
_DATED_ITEM_RE = re.compile(
    r"^\s*(?:\d+\.\s*)?"
    r"("
    r"(?:(?:20\d{2}|\d{2})\s*[.\-/년]\s*)?\d{1,2}\s*[.\-/월]\s*\d{1,2}\s*(?:일(?!요일))?"
    r"(?:\s*(?:~|〜|-|–|—|부터|에서)\s*(?:(?:(?:20\d{2}|\d{2})\s*[.\-/년]\s*)?\d{1,2}\s*[.\-/월]\s*)?\d{1,2}\s*(?:일(?!요일))?)?"
    r")"
    r"(?:\s*\([^)]*\))?\s*[:：]\s*(.+?)\s*$"
)
_PHASE_RANGE_RE = re.compile(r"^\s*(Phase\s*\d+.+?)\s*\(([^)]*\d{1,2}\s*[.\-/월]\s*\d{1,2}[^)]*)\)")
_SUPERCENT_DAY_EVENT_RE = re.compile(
    r"Unity Lifecycle|GC/메모리|ScriptableObject|Event-driven|State Machine|MVC/MVVM/ECS|퍼즐 Grid|자료구조/알고리즘|과제 리뷰|AI 활용|전체 모의면접",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class ParsedCalendarRequest:
    summary: str
    start: datetime
    end: datetime
    all_day: bool = False


def _allowed_user_ids() -> set[str]:
    raw = os.getenv("GOOGLE_CALENDAR_ALLOWED_USER_IDS") or os.getenv("DISCORD_ALLOWED_USER_IDS") or os.getenv("WORKOUT_DISCORD_ALLOWED_USER_IDS") or ""
    return {part.strip() for part in raw.split(",") if part.strip()}


def _allowed_channel_ids() -> set[str]:
    raw = os.getenv("GOOGLE_CALENDAR_ALLOWED_CHANNEL_IDS") or os.getenv("DISCORD_CALENDAR_CHANNEL_IDS") or ""
    return {part.strip() for part in raw.split(",") if part.strip()}


def _is_allowed_user(event: Any) -> bool:
    allowed = _allowed_user_ids()
    if not allowed:
        return False
    source = getattr(event, "source", None)
    user_id = str(getattr(source, "user_id", "") or "")
    alt = str(getattr(source, "user_id_alt", "") or "")
    return "*" in allowed or user_id in allowed or alt in allowed


def _is_allowed_channel(event: Any) -> bool:
    allowed = _allowed_channel_ids()
    if not allowed:
        return True
    source = getattr(event, "source", None)
    chat_id = str(getattr(source, "chat_id", "") or "")
    thread_id = str(getattr(source, "thread_id", "") or "")
    raw = getattr(event, "raw_message", None)
    channel_id = str(getattr(raw, "channel_id", "") or "")
    parent_id = str(getattr(getattr(raw, "channel", None), "parent_id", "") or "")
    return bool({"*", chat_id, thread_id, channel_id, parent_id} & allowed)


def _is_discord(event: Any) -> bool:
    source = getattr(event, "source", None)
    return getattr(getattr(source, "platform", None), "value", None) == "discord"


def _is_add_request(text: str) -> bool:
    text = text or ""
    calendar_matches = list(_ADD_RE.finditer(text))
    verb_matches = list(_ADD_VERB_RE.finditer(text))
    if not calendar_matches or not verb_matches:
        return False
    return any(
        abs(calendar_match.start() - verb_match.start()) <= 80
        for calendar_match in calendar_matches
        for verb_match in verb_matches
    )


def _is_delete_request(text: str) -> bool:
    text = text or ""
    return bool(_DELETE_VERB_RE.search(text) and _SCHEDULE_RE.search(text))


def _context_text(event: Any) -> str:
    parts = [str(getattr(event, "text", "") or "")]
    reply = getattr(event, "reply_to_text", None)
    if reply:
        parts.append(str(reply))
    source = getattr(event, "source", None)
    chat_name = getattr(source, "chat_name", None)
    if chat_name:
        parts.append(str(chat_name))
    raw = getattr(event, "raw_message", None)
    channel = getattr(raw, "channel", None)
    channel_name = getattr(channel, "name", None)
    if channel_name:
        parts.append(str(channel_name))
    return "\n".join(parts)


def _parse_date(text: str, now: datetime | None = None) -> tuple[datetime.date, str] | None:
    now = now or datetime.now(_KST)
    for match in _DATE_RE.finditer(text):
        year_raw, month_raw, day_raw = match.group(1), match.group(2), match.group(3)
        month = int(month_raw)
        day = int(day_raw)
        if year_raw:
            year = int(year_raw)
            if year < 100:
                year += 2000
        else:
            year = now.year
        try:
            return datetime(year, month, day, tzinfo=_KST).date(), match.group(0)
        except ValueError:
            continue
    return None


def _coerce_year(year_raw: str | None, fallback: int) -> int:
    if not year_raw:
        return fallback
    year = int(year_raw)
    return year + 2000 if year < 100 else year


def _parse_date_range(text: str, now: datetime | None = None) -> tuple[date, date, str] | None:
    now = now or datetime.now(_KST)
    for match in _DATE_RANGE_RE.finditer(text):
        start_year_raw, start_month_raw, start_day_raw = match.group(1), match.group(2), match.group(3)
        end_year_raw, end_month_raw, end_day_raw = match.group(4), match.group(5), match.group(6)
        start_year = _coerce_year(start_year_raw, now.year)
        start_month = int(start_month_raw)
        start_day = int(start_day_raw)
        end_year = _coerce_year(end_year_raw, start_year)
        end_month = int(end_month_raw) if end_month_raw else start_month
        end_day = int(end_day_raw)
        try:
            start = date(start_year, start_month, start_day)
            end = date(end_year, end_month, end_day)
        except ValueError:
            continue
        if end < start:
            continue
        return start, end, match.group(0)
    return None


def _parse_time(text: str) -> tuple[int, int, str] | None:
    for match in _TIME_RE.finditer(text):
        meridiem, hour_raw, minute_a, minute_b = match.group(1), match.group(2), match.group(3), match.group(4)
        hour = int(hour_raw)
        minute = int(minute_a or minute_b or 0)
        if minute >= 60:
            continue
        if meridiem == "오후" and hour < 12:
            hour += 12
        elif meridiem == "오전" and hour == 12:
            hour = 0
        if 0 <= hour <= 23:
            return hour, minute, match.group(0)
    return None


def _clean_summary(text: str, date_text: str, time_text: str = "") -> str:
    def clean_line(line: str) -> str:
        summary = re.sub(r"Thread created by Hermes:\s*", " ", line, flags=re.IGNORECASE)
        summary = re.sub(r"구글\s*캘린더.*", " ", summary)
        summary = re.sub(r"Google Calendar.*", " ", summary, flags=re.IGNORECASE)
        if date_text:
            summary = summary.replace(date_text, " ")
        if time_text:
            summary = summary.replace(time_text, " ")
        summary = _DATE_RANGE_RE.sub(" ", summary)
        summary = _DATE_RE.sub(" ", summary)
        summary = _TIME_RE.sub(" ", summary)
        summary = _WEEKDAY_RE.sub(" ", summary)
        summary = re.sub(r"(?:^|\s)(?:일정|schedule)\s*$", " ", summary, flags=re.IGNORECASE)
        summary = _REQUEST_SUFFIX_RE.sub(" ", summary)
        summary = _ALLOWED_RE.sub(" ", summary)
        summary = re.sub(r"\(\s*\)", " ", summary)
        return re.sub(r"\s+", " ", summary).strip(" -:.")

    lines = [line.strip() for line in text.splitlines() if line.strip()]
    candidates: list[str] = []
    for index, line in enumerate(lines):
        has_event_anchor = "Thread created by Hermes:" in line or _DATE_RANGE_RE.search(line) or (_DATE_RE.search(line) and _TIME_RE.search(line))
        if not has_event_anchor:
            continue
        same_line = clean_line(line)
        if same_line and not _SUMMARY_STOP_RE.search(same_line):
            candidates.append(same_line)
        following: list[str] = []
        for next_line in lines[index + 1 : index + 4]:
            if _DATE_RE.search(next_line) or _TIME_RE.search(next_line) or _is_add_request(next_line):
                break
            if _SUMMARY_STOP_RE.search(next_line):
                break
            cleaned = clean_line(next_line)
            if cleaned:
                following.append(cleaned)
        if following:
            candidates.append(" ".join(following))
    if candidates:
        return candidates[-1][:120]
    return clean_line(text)[:120]


def parse_calendar_request(text: str, now: datetime | None = None) -> ParsedCalendarRequest | None:
    range_part = _parse_date_range(text, now=now)
    date_part = _parse_date(text, now=now)
    time_part = _parse_time(text)
    if range_part and not time_part:
        start_day, end_day, range_text = range_part
        start = datetime(start_day.year, start_day.month, start_day.day, tzinfo=_KST)
        end_exclusive = end_day + timedelta(days=1)
        end = datetime(end_exclusive.year, end_exclusive.month, end_exclusive.day, tzinfo=_KST)
        summary = _clean_summary(text, range_text)
        if not summary:
            return None
        return ParsedCalendarRequest(summary=summary, start=start, end=end, all_day=True)
    if not date_part or not time_part:
        return None
    day, date_text = date_part
    hour, minute, time_text = time_part
    start = datetime(day.year, day.month, day.day, hour, minute, tzinfo=_KST)
    end = start + timedelta(hours=1)
    summary = _clean_summary(text, date_text, time_text)
    if not summary:
        return None
    return ParsedCalendarRequest(summary=summary, start=start, end=end)


def _clean_item_summary(text: str) -> str:
    text = re.sub(r"Thread created by Hermes:\s*", " ", text, flags=re.IGNORECASE)
    text = re.sub(r"구글\s*캘린더.*", " ", text)
    text = re.sub(r"Google Calendar.*", " ", text, flags=re.IGNORECASE)
    text = _REQUEST_SUFFIX_RE.sub(" ", text)
    text = _ALLOWED_RE.sub(" ", text)
    return re.sub(r"\s+", " ", text).strip(" -:.")[:120]


def _extract_plan_title(lines: list[str]) -> str:
    for line in lines[:3]:
        if _DATE_RANGE_RE.search(line):
            continue
        if re.search(r"플랜|계획|plan", line, re.IGNORECASE) and _DATE_RE.search(line):
            cleaned = _clean_summary(line, "")
            cleaned = re.sub(r"\([^)]*\)", " ", cleaned)
            cleaned = re.sub(r"\bD\s*-?\s*\d+\b", " ", cleaned, flags=re.IGNORECASE)
            cleaned = re.sub(r"면접\s*$", " ", cleaned).strip()
            return re.sub(r"\s+", " ", cleaned).strip(" -:.")
    return ""


def _all_day_request(summary: str, start_day: date, end_day_inclusive: date) -> ParsedCalendarRequest | None:
    cleaned = _clean_item_summary(summary)
    if not cleaned:
        return None
    start = datetime(start_day.year, start_day.month, start_day.day, tzinfo=_KST)
    end_exclusive = end_day_inclusive + timedelta(days=1)
    end = datetime(end_exclusive.year, end_exclusive.month, end_exclusive.day, tzinfo=_KST)
    return ParsedCalendarRequest(summary=cleaned, start=start, end=end, all_day=True)


def parse_calendar_requests(text: str, now: datetime | None = None) -> list[ParsedCalendarRequest]:
    now = now or datetime.now(_KST)
    parsed: list[ParsedCalendarRequest] = []
    seen: set[tuple[str, str, str, bool]] = set()
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    plan_title = _extract_plan_title(lines)
    has_phase_ranges = any(_PHASE_RANGE_RE.search(line) for line in lines)

    def add(item: ParsedCalendarRequest | None) -> None:
        if item is None:
            return
        key = (item.summary, item.start.isoformat(), item.end.isoformat(), item.all_day)
        if key in seen:
            return
        seen.add(key)
        parsed.append(item)

    for line in lines:
        if not line or _is_add_request(line) or _SUMMARY_STOP_RE.search(line):
            continue

        phase_match = _PHASE_RANGE_RE.search(line)
        if phase_match:
            range_part = _parse_date_range(phase_match.group(2), now=now)
            if range_part:
                start_day, end_day, _range_text = range_part
                summary = phase_match.group(1)
                if plan_title and not summary.startswith(plan_title):
                    summary = f"{plan_title} {summary}"
                add(_all_day_request(summary, start_day, end_day))
                continue

        if has_phase_ranges:
            continue

        dated_match = _DATED_ITEM_RE.search(line)
        if dated_match:
            date_text, summary = dated_match.group(1), dated_match.group(2)
            range_part = _parse_date_range(date_text, now=now)
            if range_part:
                start_day, end_day, _range_text = range_part
                add(_all_day_request(summary, start_day, end_day))
                continue
            date_part = _parse_date(date_text, now=now)
            if date_part:
                start_day, _date_text = date_part
                add(_all_day_request(summary, start_day, start_day))
                continue

        single = parse_calendar_request(line, now=now)
        if single is not None:
            add(single)

    if not parsed:
        add(parse_calendar_request(text, now=now))
    return parsed


def _calendar_id() -> str:
    return os.getenv("GOOGLE_CALENDAR_ID") or get_workout_config().calendar_id or "primary"


def _event_id(parsed: ParsedCalendarRequest) -> str:
    raw = f"{parsed.summary}|{parsed.start.isoformat()}|{parsed.end.isoformat()}"
    return "hermescal" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


def _upsert_event(parsed: ParsedCalendarRequest) -> dict[str, Any]:
    service = build_google_service("calendar", "v3", ["https://www.googleapis.com/auth/calendar"])
    event_id = _event_id(parsed)
    body = {
        "id": event_id,
        "status": "confirmed",
        "summary": parsed.summary,
        "description": "source: Hermes Discord calendar bridge",
        "extendedProperties": {"private": {"hermes_marker": "google-calendar-bridge"}},
    }
    if parsed.all_day:
        body["start"] = {"date": parsed.start.date().isoformat()}
        body["end"] = {"date": parsed.end.date().isoformat()}
    else:
        body["start"] = {"dateTime": parsed.start.isoformat(), "timeZone": _TIMEZONE}
        body["end"] = {"dateTime": parsed.end.isoformat(), "timeZone": _TIMEZONE}
    events = service.events()
    calendar_id = _calendar_id()
    try:
        existing = events.get(calendarId=calendar_id, eventId=event_id).execute()
    except Exception as exc:
        status = getattr(getattr(exc, "resp", None), "status", None)
        if int(status or 0) != 404:
            raise
        return events.insert(calendarId=calendar_id, body=body).execute()
    return events.update(calendarId=calendar_id, eventId=event_id, body={**existing, **body}).execute()


def _event_marker(event: Mapping[str, Any]) -> str:
    private = ((event.get("extendedProperties") or {}).get("private") or {})
    return str(private.get("hermes_marker") or "")


def _is_duplicate_or_range_event(event: Mapping[str, Any]) -> bool:
    summary = str(event.get("summary") or "")
    start = event.get("start") or {}
    end = event.get("end") or {}
    if _event_marker(event) != "google-calendar-bridge":
        return False
    if summary.startswith("슈퍼센트 면접 대비 플랜 Phase"):
        return True
    if summary.startswith("ViSekEr님의 서버 / 일정 / 슈퍼센트"):
        return True
    if summary == "과제 리뷰 아키텍처 방어 (승객 탑승 로직 왜 이렇게 설계했나 )":
        return True
    if "Phase" in summary and "슈퍼센트" in summary:
        return True
    start_date = start.get("date")
    end_date = end.get("date")
    if start_date and end_date and summary.startswith("슈퍼센트"):
        try:
            return (date.fromisoformat(end_date) - date.fromisoformat(start_date)).days > 1
        except ValueError:
            return False
    return False


def _is_day_level_plan_event(event: Mapping[str, Any]) -> bool:
    summary = str(event.get("summary") or "")
    start = event.get("start") or {}
    end = event.get("end") or {}
    if _event_marker(event) != "google-calendar-bridge":
        return False
    start_date = start.get("date")
    end_date = end.get("date")
    if not start_date or not end_date:
        return False
    try:
        duration_days = (date.fromisoformat(end_date) - date.fromisoformat(start_date)).days
    except ValueError:
        return False
    if duration_days < 1 or duration_days > 2:
        return False
    return bool(_SUPERCENT_DAY_EVENT_RE.search(summary))


def _list_bridge_events() -> list[dict[str, Any]]:
    service = build_google_service("calendar", "v3", ["https://www.googleapis.com/auth/calendar"])
    calendar_id = _calendar_id()
    return service.events().list(
        calendarId=calendar_id,
        timeMin="2026-05-01T00:00:00+09:00",
        timeMax="2026-07-01T00:00:00+09:00",
        singleEvents=True,
        orderBy="startTime",
        maxResults=250,
    ).execute().get("items", [])


def _delete_events(events_to_delete: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if not events_to_delete:
        return []
    service = build_google_service("calendar", "v3", ["https://www.googleapis.com/auth/calendar"])
    calendar_id = _calendar_id()
    deleted: list[dict[str, Any]] = []
    for event in events_to_delete:
        service.events().delete(calendarId=calendar_id, eventId=str(event["id"])).execute()
        deleted.append(event)
    return deleted


def delete_duplicate_calendar_events(keyword: str = "슈퍼센트") -> list[dict[str, Any]]:
    items = _list_bridge_events()
    matched: list[dict[str, Any]] = []
    for event in items:
        summary = str(event.get("summary") or "")
        if keyword and keyword not in summary and not (keyword == "슈퍼센트" and "ViSekEr님의 서버 / 일정 / 슈퍼센트" in summary):
            continue
        if not _is_duplicate_or_range_event(event):
            continue
        matched.append(event)
    return _delete_events(matched)


def delete_day_level_calendar_events() -> list[dict[str, Any]]:
    return _delete_events([event for event in _list_bridge_events() if _is_day_level_plan_event(event)])


def _format_when(parsed: ParsedCalendarRequest) -> str:
    if parsed.all_day:
        end_inclusive = (parsed.end.date() - timedelta(days=1)).isoformat()
        if parsed.start.date() == parsed.end.date() - timedelta(days=1):
            return f"{parsed.start.date().isoformat()} 종일"
        return f"{parsed.start.date().isoformat()}~{end_inclusive} 종일"
    return f"{parsed.start.strftime('%Y-%m-%d %H:%M')}~{parsed.end.strftime('%H:%M')}"


def _reply(event: Any, text: str) -> None:
    source = getattr(event, "source", None)
    channel_id = str(getattr(source, "chat_id", "") or "")
    if not channel_id:
        return
    post_discord_message(channel_id, text)


def _on_pre_gateway_dispatch(event: Any, **_: Any) -> dict[str, str] | None:
    if not _is_discord(event) or not _is_allowed_user(event) or not _is_allowed_channel(event):
        return None
    text = str(getattr(event, "text", "") or "")
    if text.lstrip().startswith("/"):
        return None
    if _is_delete_request(text) and not _is_add_request(text):
        try:
            if re.search(r"일\s*단위|일단위|기존", text):
                deleted = delete_day_level_calendar_events()
            else:
                deleted = delete_duplicate_calendar_events()
            if deleted:
                lines = [f"Google Calendar 중복 일정 {len(deleted)}개 삭제했습니다."]
                for item in deleted[:8]:
                    lines.append(f"- {item.get('summary')}")
                if len(deleted) > 8:
                    lines.append(f"- 외 {len(deleted) - 8}개")
                _reply(event, "\n".join(lines))
            else:
                _reply(event, "삭제할 Hermes 생성 중복 일정을 찾지 못했습니다.")
            return {"action": "skip", "reason": "google-calendar-duplicates-deleted"}
        except Exception as exc:
            logger.exception("Google calendar duplicate deletion failed")
            _reply(event, f"Google Calendar 중복 일정 삭제 실패: {exc}")
            return {"action": "skip", "reason": "google-calendar-delete-error"}
    if not _is_add_request(text):
        return None
    context = _context_text(event)
    parsed_items = parse_calendar_requests(context)
    if not parsed_items:
        logger.info("Google calendar bridge ignored unparsable add-like message")
        return None
    try:
        deleted_day_events: list[dict[str, Any]] = []
        if _is_delete_request(text) and re.search(r"일\s*단위|일단위|기존", text):
            deleted_day_events = delete_day_level_calendar_events()
        results = [_upsert_event(parsed) for parsed in parsed_items]
        lines = [f"Google Calendar에 {len(results)}개 일정 추가/갱신했습니다."]
        if deleted_day_events:
            lines.append(f"기존 일단위 일정 {len(deleted_day_events)}개 삭제했습니다.")
        for parsed in parsed_items[:8]:
            lines.append(f"- {_format_when(parsed)} {parsed.summary}")
        if len(parsed_items) > 8:
            lines.append(f"- 외 {len(parsed_items) - 8}개")
        _reply(event, "\n".join(lines))
        logger.info("Google calendar bridge upserted %d event(s)", len(results))
        return {"action": "skip", "reason": "google-calendar-created"}
    except Exception as exc:
        logger.exception("Google calendar bridge failed")
        _reply(event, f"Google Calendar 추가 실패: {exc}")
        return {"action": "skip", "reason": "google-calendar-error"}


def register(ctx) -> None:
    ctx.register_hook("pre_gateway_dispatch", _on_pre_gateway_dispatch)
