from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from plugins.google_calendar_bridge import (
    _on_pre_gateway_dispatch,
    _is_allowed_channel,
    _is_day_level_plan_event,
    _is_delete_request,
    _is_duplicate_or_range_event,
    _is_add_request,
    parse_calendar_request,
    parse_calendar_requests,
)


def _discord_event(text: str, *, chat_id: str = "1495967201763655845", parent_id: str = ""):
    return SimpleNamespace(
        text=text,
        source=SimpleNamespace(
            chat_id=chat_id,
            thread_id=chat_id,
            user_id="100",
            user_id_alt="",
            platform=SimpleNamespace(value="discord"),
        ),
        raw_message=SimpleNamespace(
            channel_id=chat_id,
            channel=SimpleNamespace(parent_id=parent_id),
        ),
    )


def test_slash_commands_are_not_intercepted_by_calendar_bridge(monkeypatch):
    monkeypatch.setenv("GOOGLE_CALENDAR_ALLOWED_USER_IDS", "100")
    event = SimpleNamespace(
        text="/goal Google Calendar 추가 로직을 점검해라",
        source=SimpleNamespace(
            user_id="100",
            user_id_alt="",
            platform=SimpleNamespace(value="discord"),
        ),
    )

    assert _on_pre_gateway_dispatch(event) is None


def test_distant_calendar_and_add_words_do_not_trigger_bridge(monkeypatch):
    monkeypatch.setenv("GOOGLE_CALENDAR_ALLOWED_USER_IDS", "100")
    text = (
        "Goal: add a memory based growth loop and profile cleanup. "
        + ("Keep working within the official Hermes docs. " * 4)
        + "Preserve existing Discord, Google Calendar, and workout behavior."
    )
    event = SimpleNamespace(
        text=text,
        source=SimpleNamespace(
            user_id="100",
            user_id_alt="",
            platform=SimpleNamespace(value="discord"),
        ),
    )

    assert _is_add_request("Google Calendar add 2026-05-24 13:00 meeting")
    assert not _is_add_request(text)
    assert _on_pre_gateway_dispatch(event) is None


def test_calendar_bridge_can_be_limited_to_specific_channel(monkeypatch):
    monkeypatch.setenv("GOOGLE_CALENDAR_ALLOWED_CHANNEL_IDS", "1495967201763655845")

    assert _is_allowed_channel(_discord_event("Google Calendar add 2026-05-24 13:00 meeting"))
    assert not _is_allowed_channel(
        _discord_event("Google Calendar add 2026-05-24 13:00 meeting", chat_id="1491259887148204053")
    )
    assert _is_allowed_channel(
        _discord_event(
            "Google Calendar add 2026-05-24 13:00 meeting",
            chat_id="1500000000000000000",
            parent_id="1495967201763655845",
        )
    )


def test_calendar_bridge_does_not_skip_when_add_like_text_is_unparsable(monkeypatch):
    monkeypatch.setenv("GOOGLE_CALENDAR_ALLOWED_USER_IDS", "100")
    monkeypatch.setenv("GOOGLE_CALENDAR_ALLOWED_CHANNEL_IDS", "1495967201763655845")
    event = _discord_event("Google Calendar add 성장 구조를 추가한다")

    assert _is_add_request(event.text)
    assert parse_calendar_requests(event.text) == []
    assert _on_pre_gateway_dispatch(event) is None


def test_parse_multi_line_interview_plan_into_phase_events_only():
    text = """슈퍼센트 면접 대비 플랜 (D-12, 6/2 면접)
Phase 1 — 기본기 (5/21~5/23)

5/21(오늘): Unity Lifecycle + Update vs Coroutine
5/22: GC/메모리 최적화 ★ + Object Pooling
5/23: ScriptableObject + 복습

Phase 2 — 아키텍처 (5/24~5/27)
4. 5/24: Event-driven Architecture
5. 5/25: State Machine
6. 5/26~5/27: MVC/MVVM/ECS ★ (trade-off 구두 설명 집중)

Phase 3 — 퍼즐 + 코테 축소 (5/28~5/29)
7. 5/28: 퍼즐 Grid 로직 설계 (Match/Sort/레벨)
8. 5/29: 자료구조/알고리즘 (코테 비중↓ → 핵심만 1일)

Phase 4 — 방어·설명·말하기 (5/30~6/1) ← 무게 이동
9. 5/30: 과제 리뷰 아키텍처 방어 ★★ (승객 탑승 로직 누구 왜 이렇게 설계했나)
10. 5/31: AI 활용 경험 ★ + 설계 trade-off 구두 정리
11. 6/1: 전체 모의면접(압박형, 실무·과제·설계 대화 시뮬레이션)
"""

    items = parse_calendar_requests(text, now=datetime(2026, 5, 21, tzinfo=ZoneInfo("Asia/Seoul")))

    assert len(items) == 4
    assert items[0].summary == "슈퍼센트 면접 대비 플랜 Phase 1 기본기"
    assert items[0].start.date().isoformat() == "2026-05-21"
    assert items[0].end.date().isoformat() == "2026-05-24"
    assert items[0].all_day is True
    assert [item.summary for item in items] == [
        "슈퍼센트 면접 대비 플랜 Phase 1 기본기",
        "슈퍼센트 면접 대비 플랜 Phase 2 아키텍처",
        "슈퍼센트 면접 대비 플랜 Phase 3 퍼즐 + 코테 축소",
        "슈퍼센트 면접 대비 플랜 Phase 4 방어 설명 말하기",
    ]
    assert not any(item.summary == "Unity Lifecycle + Update vs Coroutine" for item in items)
    assert items[-1].start.date().isoformat() == "2026-05-30"
    assert items[-1].end.date().isoformat() == "2026-06-02"


def test_parse_single_timed_calendar_request_still_works():
    item = parse_calendar_request(
        "2026년 5월 24일 13:00 가족모임 구글캘린더 추가해줘",
        now=datetime(2026, 5, 21, tzinfo=ZoneInfo("Asia/Seoul")),
    )

    assert item is not None
    assert item.summary == "가족모임"
    assert item.start.isoformat() == "2026-05-24T13:00:00+09:00"
    assert item.all_day is False


def test_delete_request_detection_and_duplicate_filter():
    assert _is_delete_request("슈퍼센트 면접관련일정이 중복으로 생성된것 같다 제거해줘라")
    assert not _is_delete_request("슈퍼센트 일정 구글 캘린더 추가해줘")

    assert _is_duplicate_or_range_event(
        {
            "summary": "슈퍼센트 면접 대비 플랜 Phase 1 기본기",
            "start": {"date": "2026-05-21"},
            "end": {"date": "2026-05-24"},
            "extendedProperties": {"private": {"hermes_marker": "google-calendar-bridge"}},
        }
    )
    assert not _is_duplicate_or_range_event(
        {
            "summary": "Unity Lifecycle + Update vs Coroutine",
            "start": {"date": "2026-05-21"},
            "end": {"date": "2026-05-22"},
            "extendedProperties": {"private": {"hermes_marker": "google-calendar-bridge"}},
        }
    )


def test_combined_add_delete_and_day_level_filter():
    text = "해당 플랜 구글 캘린더에 추가해줘 페이지 기준으로 추가해줘라 기존에 추가한 일단위 일정 삭제해줘라"

    assert _is_add_request(text)
    assert _is_delete_request(text)
    assert _is_day_level_plan_event(
        {
            "summary": "Unity Lifecycle + Update vs Coroutine",
            "start": {"date": "2026-05-21"},
            "end": {"date": "2026-05-22"},
            "extendedProperties": {"private": {"hermes_marker": "google-calendar-bridge"}},
        }
    )
    assert not _is_day_level_plan_event(
        {
            "summary": "슈퍼센트 면접 대비 플랜 Phase 1 기본기",
            "start": {"date": "2026-05-21"},
            "end": {"date": "2026-05-24"},
            "extendedProperties": {"private": {"hermes_marker": "google-calendar-bridge"}},
        }
    )
