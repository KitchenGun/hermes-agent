from __future__ import annotations

import os
import subprocess
import sys
from dataclasses import dataclass
from types import SimpleNamespace

import pytest

from cron.workout import (
    BodyMetricRow,
    CalendarConflictError,
    CalendarUpserter,
    InBodyLogEntry,
    PendingWorkoutConfirmation,
    PendingWorkoutStore,
    SheetGidResolutionError,
    WorkoutSheetAppendStateStore,
    WeeklyWorkoutStateStore,
    WorkoutConfig,
    WorkoutDayPlan,
    WorkoutEvent,
    WorkoutExercise,
    WorkoutLogEntry,
    WorkoutPlan,
    WeeklyWorkoutDraft,
    append_inbody_log_entry,
    append_workout_log_entries,
    append_weekly_draft_rows,
    apply_confirmed_plan,
    body_metric_rows_from_values,
    clear_last_sheet_append,
    draft_from_json,
    draft_to_json,
    draft_to_plan,
    generate_weekly_draft,
    get_workout_config,
    load_google_workout_context,
    next_week_range,
    parse_inbody_log_entry,
    parse_sheets_url,
    parse_workout_data_command,
    parse_workout_log_entries,
    parse_workout_command,
    parse_workout_decision,
    post_weekly_draft_to_discord,
    resolve_gid_to_range,
    rows_from_values,
    render_discord_draft,
    revise_weekly_draft,
)


VALID_TOKEN = "abcdefghijklmnopqrstuv"
OTHER_VALID_TOKEN = "zyxwvutsrqponmlkjihgfe"


class FakeCall:
    def __init__(self, value=None, error=None):
        self.value = value
        self.error = error

    def execute(self):
        if self.error:
            raise self.error
        return self.value


class FakeResp:
    def __init__(self, status):
        self.status = status


class FakeHttpError(Exception):
    def __init__(self, status):
        super().__init__(f"http {status}")
        self.resp = FakeResp(status)


class FakeEvents:
    def __init__(self, existing=None, get_error=None):
        self.existing = existing
        self.get_error = get_error
        self.insert_calls = []
        self.update_calls = []
        self.get_calls = []

    def get(self, **kwargs):
        self.get_calls.append(kwargs)
        if self.get_error is not None:
            return FakeCall(error=self.get_error)
        return FakeCall(self.existing)

    def insert(self, **kwargs):
        self.insert_calls.append(kwargs)
        return FakeCall({"status": "inserted", **kwargs["body"]})

    def update(self, **kwargs):
        self.update_calls.append(kwargs)
        return FakeCall({"status": "updated", **kwargs["body"]})


class FakeCalendarService:
    def __init__(self, events):
        self._events = events

    def events(self):
        return self._events


class FakeSheetsGet:
    def __init__(self, metadata):
        self.metadata = metadata
        self.kwargs = None

    def get(self, **kwargs):
        self.kwargs = kwargs
        return FakeCall(self.metadata)


class FakeSheetsService:
    def __init__(self, metadata):
        self._spreadsheets = FakeSheetsGet(metadata)

    def spreadsheets(self):
        return self._spreadsheets


class FakeSheetValues:
    def __init__(self):
        self.append_calls = []
        self.clear_calls = []

    def append(self, **kwargs):
        self.append_calls.append(kwargs)
        return FakeCall({"updates": {"updatedRange": kwargs["range"]}})

    def clear(self, **kwargs):
        self.clear_calls.append(kwargs)
        return FakeCall({"clearedRange": kwargs["range"]})


class FakeSheetValuesWithReads(FakeSheetValues):
    def __init__(self, values_by_range):
        super().__init__()
        self.values_by_range = values_by_range
        self.get_calls = []

    def get(self, **kwargs):
        self.get_calls.append(kwargs)
        return FakeCall({"values": self.values_by_range.get(kwargs["range"], [])})


class FakeSheetsWithValues(FakeSheetsService):
    def __init__(self, metadata):
        super().__init__(metadata)
        self._values = FakeSheetValues()

    def spreadsheets(self):
        parent = super().spreadsheets()
        parent.values = lambda: self._values
        return parent


class FakeSheetsWithReadValues(FakeSheetsService):
    def __init__(self, metadata, values_by_range):
        super().__init__(metadata)
        self._values = FakeSheetValuesWithReads(values_by_range)

    def spreadsheets(self):
        parent = super().spreadsheets()
        parent.values = lambda: self._values
        return parent


@pytest.fixture
def workout_event():
    return WorkoutEvent(
        summary="운동 - 등",
        start="2026-05-18T18:00:00",
        end="2026-05-18T21:00:00",
        description="데드리프트 4세트",
        identity_key="2026-05-18-back",
    )


def test_parse_workout_command_requires_token_command():
    assert parse_workout_command("확정") is None
    assert parse_workout_command("이대로 확정") is None
    assert parse_workout_command("/workout confirm short") is None

    parsed = parse_workout_command(f"/workout confirm {VALID_TOKEN}")

    assert parsed is not None
    assert parsed.action == "confirm"
    assert parsed.token == VALID_TOKEN


def test_parse_workout_decision_accepts_clear_korean_confirmation():
    parsed = parse_workout_decision("이대로 확정")

    assert parsed is not None
    assert parsed.action == "confirm"
    assert parsed.token is None


def test_parse_workout_deny_command():
    parsed = parse_workout_command(f" /workout deny {OTHER_VALID_TOKEN} ")

    assert parsed is not None
    assert parsed.action == "deny"
    assert parsed.token == OTHER_VALID_TOKEN


def test_parse_workout_data_command_detects_log_and_inbody():
    assert parse_workout_data_command("/workout log\n등").action == "log"
    assert parse_workout_data_command("/workout inbody\n체중: 78.1kg").action == "inbody"
    assert parse_workout_data_command("/workout").action == "help"
    assert parse_workout_data_command("운동 기록해줘") is None


def test_parse_workout_data_command_accepts_bare_workout_commands():
    assert parse_workout_data_command("workout log\n오늘\n- 체스트프레스 머신 30kg 12개회 3세트").action == "log"
    assert parse_workout_data_command("workout inbody\n체중: 78.1kg").action == "inbody"
    assert parse_workout_data_command("workout recent").action == "recent"
    assert parse_workout_data_command("workout today").action == "today"
    assert parse_workout_data_command("workout undo").action == "undo"
    assert parse_workout_data_command("workout help").action == "help"
    assert parse_workout_data_command("운동 기록해줘") is None


def test_workout_help_mentions_bare_workout_commands():
    from plugins.workout_weekly import _workout_help

    help_text = _workout_help()

    assert "slash 없이: workout log" in help_text
    assert "workout inbody" in help_text
    assert "workout recent" in help_text


def test_parse_workout_log_entries_extracts_exercises():
    parsed = parse_workout_log_entries(
        "/workout log\n날짜: 2026-05-19\n등\n바벨로우 30kg 봉 포함 8회 4세트\n렛풀다운 31.8kg 10회 6세트",
        today=__import__("datetime").date(2026, 5, 19),
    )

    assert len(parsed) == 2
    assert parsed[0].date.isoformat() == "2026-05-19"
    assert parsed[0].body_part == "등"
    assert parsed[0].exercise == "바벨로우"
    assert parsed[0].weight == "30kg 봉 포함"
    assert parsed[0].reps == "8회"
    assert parsed[0].sets == "4"


def test_parse_workout_log_entries_strips_bare_workout_log_prefix():
    parsed = parse_workout_log_entries(
        "workout log\n오늘\n- 체스트프레스 머신 30kg 12개회 3세트",
        today=__import__("datetime").date(2026, 5, 25),
    )

    assert len(parsed) == 1
    assert parsed[0].exercise == "체스트프레스 머신"
    assert parsed[0].weight == "30kg"
    assert parsed[0].reps == "12개"
    assert parsed[0].sets == "3"


def test_parse_workout_log_entries_accepts_semicolon_segments_for_slash_args():
    parsed = parse_workout_log_entries(
        "/workout log 날짜: 2026-05-19; 등; 바벨로우 30kg 봉 포함 8회 4세트; 렛풀다운 31.8kg 10회 6세트",
        today=__import__("datetime").date(2026, 5, 19),
    )

    assert [entry.exercise for entry in parsed] == ["바벨로우", "렛풀다운"]
    assert all(entry.body_part == "등" for entry in parsed)


def test_parse_workout_log_entries_infers_back_day_from_discord_text_option():
    parsed = parse_workout_log_entries(
        "/workout log 바벨로우: 30kg, 8회 x 4세트\n"
        "머신 리어 팩덱플라이: 20회 18.1kg x 1세트 11.3kg x 3세트\n"
        "랫풀다운: 31.8kg, 10회 x 6세트\n"
        "원암 덤벨로우: 12kg, 10회 x 3세트",
        today=__import__("datetime").date(2026, 5, 19),
    )

    assert [entry.exercise for entry in parsed] == ["바벨로우", "머신 리어 팩덱플라이", "랫풀다운", "원암 덤벨로우"]
    assert all(entry.body_part == "등" for entry in parsed)
    assert parsed[1].weight == "18.1kg, 11.3kg"
    assert parsed[1].sets == "1, 3"
    assert parsed[1].memo == ""


def test_parse_workout_log_entries_splits_flat_colon_repeated_text():
    parsed = parse_workout_log_entries(
        "/workout log 바벨로우: 30kg, 8회 × 4세트 머신 리어 팩덱플라이: 20회 18.1kg × 1세트 11.3kg × 3세트 렛풀다운: 31.8kg, 10회 × 6세트 원암 덤벨로우: 12kg, 10회 × 3세트",
        today=__import__("datetime").date(2026, 5, 19),
    )

    assert [entry.exercise for entry in parsed] == ["바벨로우", "머신 리어 팩덱플라이", "렛풀다운", "원암 덤벨로우"]
    assert [entry.weight for entry in parsed] == ["30kg", "18.1kg, 11.3kg", "31.8kg", "12kg"]
    assert [entry.sets for entry in parsed] == ["4", "1, 3", "6", "3"]


def test_parse_workout_log_entries_keeps_cardio_and_leg_work_separate():
    parsed = parse_workout_log_entries(
        "/workout action:log text:- 유산소: 스텝밀 또는 러닝머신 30분 중강도(숨이 차지만 짧은 대화 가능) "
        "- 시티드 레그컬 20kg 20개회 3세트 "
        "- 스티프 데드리프트 덤벨 6kg 2개 20개씩회 3세트 "
        "- 힙 쓰러스트 양쪽 10kg씩 12개회 3세트",
        today=__import__("datetime").date(2026, 5, 21),
    )

    assert [entry.body_part for entry in parsed] == ["유산소", "하체", "하체", "하체"]
    assert [entry.exercise for entry in parsed] == ["스텝밀 또는 러닝머신", "시티드 레그컬", "스티프 데드리프트", "힙 쓰러스트"]
    assert parsed[0].weight == "중강도(숨이 차지만 짧은 대화 가능)"
    assert parsed[0].reps == "30분"
    assert parsed[0].sets == ""
    assert parsed[2].weight == "덤벨 6kg 2개"
    assert parsed[2].reps == "20개씩"


def test_parse_workout_log_entries_treats_airsoft_as_conditioning_day():
    parsed = parse_workout_log_entries(
        "/workout log 토요일 에어소프트 3시간",
        today=__import__("datetime").date(2026, 5, 23),
    )

    assert len(parsed) == 1
    assert parsed[0].body_part == "유산소"
    assert parsed[0].exercise == "에어소프트"
    assert parsed[0].weight == "중~고강도"
    assert parsed[0].reps == "180분"
    assert parsed[0].memo == "예상 소모 1200~1600kcal"


def test_parse_workout_log_entries_accepts_relative_and_weekday_date_hints():
    parsed = parse_workout_log_entries(
        "/workout log 어제 등; 바벨로우 30kg 8회 4세트",
        today=__import__("datetime").date(2026, 5, 20),
    )

    assert parsed[0].date.isoformat() == "2026-05-19"
    assert parsed[0].body_part == "등"

    parsed = parse_workout_log_entries(
        "/workout log 화요일 운동 진행 바벨로우: 30kg, 8회 x 4세트",
        today=__import__("datetime").date(2026, 5, 21),
    )

    assert parsed[0].date.isoformat() == "2026-05-19"
    assert parsed[0].exercise == "바벨로우"


def test_parse_inbody_log_entry_extracts_core_metrics():
    parsed = parse_inbody_log_entry(
        "/workout inbody\n검사일시: 2026-05-19 20:10\n체중: 78.1kg\n골격근량: 30.5kg\n체지방률: 30.7%\n메모: 사진 입력"
    )

    assert parsed.measured_at == "2026-05-19 20:10"
    assert parsed.weight_kg == "78.1"
    assert parsed.skeletal_muscle_mass_kg == "30.5"
    assert parsed.body_fat_percent == "30.7"
    assert parsed.memo == "사진 입력"


def test_get_workout_config_defaults_timezone():
    config = get_workout_config({})

    assert config.timezone == "Asia/Seoul"


def test_get_workout_config_reads_column_map_json():
    config = get_workout_config({"WORKOUT_COLUMN_MAP_JSON": '{"exercise":"종목"}'})

    assert config.column_map == {"exercise": "종목"}


def test_get_workout_config_accepts_goal_prompt_discord_aliases():
    config = get_workout_config(
        {
            "DISCORD_WORKOUT_CHANNEL_ID": "channel-1",
            "DISCORD_WORKOUT_GUILD_ID": "guild-1",
            "DISCORD_ALLOWED_USER_IDS": "user-1,user-2",
            "GOOGLE_CALENDAR_ID": "calendar-1",
        }
    )

    assert config.discord_channel_id == "channel-1"
    assert config.discord_guild_id == "guild-1"
    assert config.discord_allowed_user_ids == ("user-1", "user-2")
    assert config.calendar_id == "calendar-1"


def test_parse_sheets_url_extracts_id_and_gid():
    parts = parse_sheets_url(
        "https://docs.google.com/spreadsheets/d/abc123/edit?gid=193458085#gid=193458085"
    )

    assert parts.spreadsheet_id == "abc123"
    assert parts.gid == "193458085"


def test_parse_sheets_url_requires_gid():
    with pytest.raises(ValueError, match="gid"):
        parse_sheets_url("https://docs.google.com/spreadsheets/d/abc123/edit")


def test_resolve_gid_to_quoted_a1_range():
    service = FakeSheetsService(
        {
            "sheets": [
                {"properties": {"sheetId": 1, "title": "Other"}},
                {"properties": {"sheetId": 193458085, "title": "운동 기록's"}},
            ]
        }
    )

    result = resolve_gid_to_range(service, "spreadsheet-id", "193458085", default_columns="A:J")

    assert result == "'운동 기록''s'!A:J"
    assert service.spreadsheets().kwargs == {"spreadsheetId": "spreadsheet-id"}


def test_resolve_gid_missing_fails_closed():
    service = FakeSheetsService({"sheets": [{"properties": {"sheetId": 1, "title": "Other"}}]})

    with pytest.raises(SheetGidResolutionError, match="Could not resolve gid"):
        resolve_gid_to_range(service, "spreadsheet-id", "193458085")


def test_append_weekly_draft_rows_resolves_output_gid_and_appends():
    service = FakeSheetsWithValues(
        {"sheets": [{"properties": {"sheetId": 1589747571, "title": "다음주 루틴"}}]}
    )
    draft = generate_weekly_draft(
        rows_from_values([["운동 부위", "운동명"], ["등", "렛풀다운"]]),
        today=__import__("datetime").date(2026, 5, 16),
        token=VALID_TOKEN,
    )
    config = WorkoutConfig(
        draft_spreadsheet_url="https://docs.google.com/spreadsheets/d/sheet-id/edit?gid=1589747571#gid=1589747571"
    )

    result = append_weekly_draft_rows(service, config, draft)

    call = service._values.append_calls[0]
    assert result["updates"]["updatedRange"] == "'다음주 루틴'!A:K"
    assert call["spreadsheetId"] == "sheet-id"
    assert call["range"] == "'다음주 루틴'!A:K"
    assert call["valueInputOption"] == "USER_ENTERED"
    assert len(call["body"]["values"]) == 7
    assert call["body"]["values"][0][0] == "workout-2026-05-18"


def test_append_workout_log_entries_maps_live_headers():
    service = FakeSheetsWithReadValues(
        {"sheets": [{"properties": {"sheetId": 193458085, "title": "운동기록"}}]},
        {
            "'운동기록'!A:Z": [
                ["날짜", "Day", "부위", "운동명", "중량", "반복", "세트", "RPE", "완료여부", "메모"]
            ]
        },
    )
    config = WorkoutConfig(
        workout_log_spreadsheet_url="https://docs.google.com/spreadsheets/d/sheet-id/edit?gid=193458085#gid=193458085"
    )
    entry = WorkoutLogEntry(
        date=__import__("datetime").date(2026, 5, 19),
        body_part="등",
        exercise="바벨로우",
        weight="30kg 봉 포함",
        reps="8회",
        sets="4",
    )

    result = append_workout_log_entries(service, config, [entry])

    call = service._values.append_calls[0]
    assert result.row_count == 1
    assert call["body"]["values"][0] == ["2026-05-19", "2", "등", "바벨로우", "30kg 봉 포함", "8회", "4", "", "O", ""]


def test_append_inbody_log_entry_maps_live_headers():
    headers = [
        "검사일시",
        "측정조건",
        "신장(cm)",
        "나이",
        "성별",
        "체중(kg)",
        "골격근량(kg)",
        "체지방률(%)",
        "체지방량(kg)",
        "BMI",
        "기초대사량(kcal)",
        "인바디점수",
        "복부지방률",
        "내장지방레벨",
        "제지방량(kg)",
        "권장섭취열량(kcal)",
        "적정체중(kg)",
        "체중조절(kg)",
        "지방조절(kg)",
        "근육조절(kg)",
        "메모",
    ]
    service = FakeSheetsWithReadValues(
        {"sheets": [{"properties": {"sheetId": 1437827383, "title": "인바디"}}]},
        {"'인바디'!A:Z": [headers]},
    )
    config = WorkoutConfig(
        inbody_spreadsheet_url="https://docs.google.com/spreadsheets/d/sheet-id/edit?gid=1437827383#gid=1437827383"
    )
    entry = InBodyLogEntry(
        measured_at="2026-05-19 20:10",
        weight_kg="78.1",
        skeletal_muscle_mass_kg="30.5",
        body_fat_percent="30.7",
        memo="사진 입력",
    )

    append_inbody_log_entry(service, config, entry)

    row = service._values.append_calls[0]["body"]["values"][0]
    assert row[0] == "2026-05-19 20:10"
    assert row[5] == "78.1"
    assert row[6] == "30.5"
    assert row[7] == "30.7"
    assert row[20] == "사진 입력"


def test_clear_last_sheet_append_uses_stored_range(tmp_path):
    service = FakeSheetsWithValues({"sheets": []})
    store = WorkoutSheetAppendStateStore(tmp_path / "append.json")
    store.record_append(
        __import__("cron.workout", fromlist=["SheetAppendResult"]).SheetAppendResult(
            spreadsheet_id="sheet-id",
            sheet_range="'운동기록'!A:Z",
            updated_range="'운동기록'!A47:J47",
            row_count=1,
            rows=(["2026-05-19"],),
            kind="workout_log",
        )
    )

    clear_last_sheet_append(service, store, expected_kind="workout_log")

    assert service._values.clear_calls[0]["spreadsheetId"] == "sheet-id"
    assert service._values.clear_calls[0]["range"] == "'운동기록'!A47:J47"
    assert store.load()["last_append"]["undone"] is True


def test_calendar_payload_uses_asia_seoul_timezone(workout_event):
    payload = CalendarUpserter().build_calendar_payload(workout_event, plan_id="plan-1")

    assert payload["start"]["timeZone"] == "Asia/Seoul"
    assert payload["end"]["timeZone"] == "Asia/Seoul"
    assert payload["extendedProperties"]["private"]["hermes_marker"] == "hermes-workout"
    assert payload["extendedProperties"]["private"]["plan_id"] == "plan-1"


def test_apply_confirmed_plan_refuses_pending_without_calendar_calls(workout_event):
    events = FakeEvents(get_error=FakeHttpError(404))
    service = FakeCalendarService(events)
    pending = PendingWorkoutConfirmation(token=VALID_TOKEN, status="pending")
    plan = WorkoutPlan(token=VALID_TOKEN, events=[workout_event], plan_id="plan-1")

    with pytest.raises(PermissionError, match="explicit confirmation"):
        apply_confirmed_plan(service, "primary", pending, plan)

    assert events.get_calls == []
    assert events.insert_calls == []


def test_apply_confirmed_plan_refuses_mismatched_token_without_calendar_calls(workout_event):
    events = FakeEvents(get_error=FakeHttpError(404))
    service = FakeCalendarService(events)
    pending = PendingWorkoutConfirmation(token=OTHER_VALID_TOKEN, status="confirmed")
    plan = WorkoutPlan(token=VALID_TOKEN, events=[workout_event], plan_id="plan-1")

    with pytest.raises(PermissionError, match="token"):
        apply_confirmed_plan(service, "primary", pending, plan)

    assert events.get_calls == []
    assert events.insert_calls == []


def test_calendar_upsert_inserts_only_on_explicit_404(workout_event):
    events = FakeEvents(get_error=FakeHttpError(404))
    service = FakeCalendarService(events)

    result = CalendarUpserter().upsert_event(service, "primary", workout_event, plan_id="plan-1")

    assert result["status"] == "inserted"
    assert len(events.insert_calls) == 1


def test_calendar_upsert_re_raises_non_404_without_insert(workout_event):
    events = FakeEvents(get_error=FakeHttpError(403))
    service = FakeCalendarService(events)

    with pytest.raises(FakeHttpError):
        CalendarUpserter().upsert_event(service, "primary", workout_event, plan_id="plan-1")

    assert events.insert_calls == []
    assert events.update_calls == []


def test_calendar_upsert_does_not_treat_network_not_found_text_as_404(workout_event):
    events = FakeEvents(get_error=OSError("Name or service not found"))
    service = FakeCalendarService(events)

    with pytest.raises(OSError):
        CalendarUpserter().upsert_event(service, "primary", workout_event, plan_id="plan-1")

    assert events.insert_calls == []
    assert events.update_calls == []


def test_calendar_upsert_returns_existing_when_spec_hash_matches(workout_event):
    upserter = CalendarUpserter()
    existing = upserter.build_calendar_payload(workout_event, plan_id="plan-1")
    existing["status"] = "existing"
    events = FakeEvents(existing=existing)
    service = FakeCalendarService(events)

    result = upserter.upsert_event(service, "primary", workout_event, plan_id="plan-1")

    assert result["status"] == "existing"
    assert events.insert_calls == []
    assert events.update_calls == []


def test_calendar_upsert_updates_same_identity_when_spec_changes(workout_event):
    upserter = CalendarUpserter()
    existing = upserter.build_calendar_payload(workout_event, plan_id="plan-1")
    changed = WorkoutEvent(
        summary="운동 - 등/후면",
        start="2026-05-18T21:00:00",
        end="2026-05-18T22:00:00",
        description="데드리프트 5세트",
        identity_key=workout_event.identity_key,
    )
    assert upserter.deterministic_event_id(workout_event, "plan-1") == upserter.deterministic_event_id(changed, "plan-1")
    assert upserter.canonical_event_hash(workout_event, "plan-1") != upserter.canonical_event_hash(changed, "plan-1")
    events = FakeEvents(existing=existing)
    service = FakeCalendarService(events)

    result = upserter.upsert_event(service, "primary", changed, plan_id="plan-1")

    assert result["status"] == "updated"
    assert events.insert_calls == []
    assert len(events.update_calls) == 1


def test_calendar_upsert_fails_on_non_hermes_event_conflict(workout_event):
    upserter = CalendarUpserter()
    existing = upserter.build_calendar_payload(workout_event, plan_id="plan-1")
    existing["extendedProperties"] = {"private": {}}
    events = FakeEvents(existing=existing)
    service = FakeCalendarService(events)

    with pytest.raises(CalendarConflictError):
        upserter.upsert_event(service, "primary", workout_event, plan_id="plan-1")

    assert events.insert_calls == []
    assert events.update_calls == []


def test_apply_confirmed_plan_does_not_write_token_as_plan_id(workout_event):
    events = FakeEvents(get_error=FakeHttpError(404))
    service = FakeCalendarService(events)
    pending = PendingWorkoutConfirmation(token=VALID_TOKEN, status="confirmed")
    plan = WorkoutPlan(token=VALID_TOKEN, events=[workout_event])

    apply_confirmed_plan(service, "primary", pending, plan)

    private = events.insert_calls[0]["body"]["extendedProperties"]["private"]
    assert "plan_id" not in private
    assert VALID_TOKEN not in str(private)


def test_pending_workout_store_round_trips_mapping():
    mapping = {}
    store = PendingWorkoutStore(mapping=mapping)
    store.put(PendingWorkoutConfirmation(token=VALID_TOKEN, status="confirmed", plan_id="plan-1"))

    loaded = store.get(VALID_TOKEN)

    assert loaded is not None
    assert loaded.status == "confirmed"
    assert loaded.plan_id == "plan-1"


def test_pending_workout_store_uses_private_file_permissions(tmp_path):
    path = tmp_path / "private" / "pending.json"
    store = PendingWorkoutStore(path=path)

    store.put(PendingWorkoutConfirmation(token=VALID_TOKEN, status="pending"))

    assert path.exists()
    assert oct(path.parent.stat().st_mode & 0o777) == "0o700"
    assert oct(path.stat().st_mode & 0o777) == "0o600"


def test_rows_from_values_maps_korean_headers_and_skips_empty_rows():
    rows = rows_from_values(
        [
            ["날짜", "요일", "운동 부위", "운동명", "세트 수", "반복 수", "중량", "메모"],
            ["2026-05-01", "금", "등", "데드리프트", "4", "10", "40kg", ""],
            ["", "", "", "", "", "", "", ""],
        ]
    )

    assert len(rows) == 1
    assert rows[0].exercise == "데드리프트"
    assert rows[0].body_part == "등"


def test_rows_from_values_accepts_configured_header_alias():
    rows = rows_from_values(
        [
            ["종목", "타겟"],
            ["스쿼트", "하체"],
        ],
        {"exercise": "종목", "body_part": "타겟"},
    )

    assert rows[0].exercise == "스쿼트"
    assert rows[0].body_part == "하체"


def test_body_metric_rows_from_values_maps_inbody_headers():
    rows = body_metric_rows_from_values(
        [
            ["측정일", "체중", "골격근량", "체지방률"],
            ["2026-05-01", "80.0", "34.1", "21.5"],
        ]
    )

    assert rows == [BodyMetricRow(date_or_week="2026-05-01", weight="80.0", skeletal_muscle_mass="34.1", body_fat_percent="21.5")]


def test_load_google_workout_context_reads_inbody_log_and_monthly_gids():
    service = FakeSheetsWithReadValues(
        {
            "sheets": [
                {"properties": {"sheetId": 1437827383, "title": "인바디"}},
                {"properties": {"sheetId": 193458085, "title": "운동기록"}},
                {"properties": {"sheetId": 777, "title": "기존한달기록"}},
            ]
        },
        {
            "'인바디'!A:Z": [["측정일", "체중", "골격근량", "체지방률"], ["2026-05-01", "80", "34", "22"]],
            "'운동기록'!A:Z": [["날짜", "운동 부위", "운동명"], ["2026-05-10", "등", "렛풀다운"]],
            "'기존한달기록'!A:Z": [["날짜", "운동 부위", "운동명"], ["2026-04-20", "하체", "레그프레스"]],
        },
    )
    base = "https://docs.google.com/spreadsheets/d/sheet-id/edit?gid=1437827383#gid=1437827383"
    config = WorkoutConfig(
        spreadsheet_url=base,
        monthly_record_spreadsheet_url="https://docs.google.com/spreadsheets/d/sheet-id/edit?gid=777#gid=777",
    )

    workout_rows, body_rows, monthly_rows = load_google_workout_context(service, config)

    assert workout_rows[0].exercise == "렛풀다운"
    assert body_rows[0].body_fat_percent == "22"
    assert monthly_rows[0].exercise == "레그프레스"
    assert [call["range"] for call in service._values.get_calls] == ["'운동기록'!A:Z", "'인바디'!A:Z", "'기존한달기록'!A:Z"]


def test_next_week_range_returns_next_monday_to_sunday():
    start, end = next_week_range(__import__("datetime").date(2026, 5, 16))

    assert start.isoformat() == "2026-05-18"
    assert end.isoformat() == "2026-05-24"


def test_generate_weekly_draft_uses_recent_safe_rows_and_defaults():
    rows = rows_from_values(
        [
            ["운동 부위", "운동명", "세트 수", "반복 수", "중량", "메모"],
            ["등", "렛풀다운", "6", "10", "30kg", ""],
            ["하체", "스쿼트", "4", "8", "40kg", "무릎 통증"],
            ["하체", "레그프레스", "4", "10", "80kg", ""],
            ["가슴", "벤치프레스", "4", "8", "30kg", ""],
            ["어깨", "숄더프레스", "3", "10", "15kg", ""],
        ]
    )

    draft = generate_weekly_draft(
        rows,
        config=WorkoutConfig(default_weekday_time="18:00", default_weekend_time="18:00"),
        today=__import__("datetime").date(2026, 5, 16),
        token=VALID_TOKEN,
    )

    assert draft.week_start.isoformat() == "2026-05-18"
    assert draft.days[0].body_part == "등"
    assert draft.days[0].start_time == "18:00"
    assert draft.days[5].start_time == "18:00"
    assert all(ex.name != "스쿼트" for day in draft.days for ex in day.exercises)


def test_generate_weekly_draft_uses_body_trends_and_recent_records_for_reasons():
    rows = rows_from_values(
        [
            ["날짜", "운동 부위", "운동명", "세트 수", "반복 수", "중량", "메모"],
            ["2026-05-14", "등", "렛풀다운", "4", "10", "35kg", ""],
            ["2026-05-15", "하체", "레그프레스", "4", "10", "90kg", ""],
            ["2026-05-10", "가슴", "벤치프레스", "4", "8", "40kg", ""],
        ]
    )
    body_rows = body_metric_rows_from_values(
        [
            ["측정일", "체중", "골격근량", "체지방률"],
            ["2026-05-01", "80.0", "34.0", "20.0"],
            ["2026-05-15", "81.0", "33.7", "21.0"],
        ]
    )

    draft = generate_weekly_draft(rows, body_metrics=body_rows, today=__import__("datetime").date(2026, 5, 16), token=VALID_TOKEN)
    message = render_discord_draft(draft)

    assert draft.source_summary["body_metric_trends"]["body_fat_percent_delta"] == 1.0
    assert any(day.body_part == "전신 보강" for day in draft.days)
    assert "근거:" in message
    assert "체중 1.0kg, 골격근 -0.3kg, 체지방률 1.0% 반영" in message


def test_generate_weekly_draft_prioritizes_two_gym_days_plus_airsoft_for_three_day_plan():
    rows = rows_from_values(
        [
            ["날짜", "운동 부위", "운동명", "세트 수", "반복 수", "중량", "메모"],
            ["2026-05-14", "등", "렛풀다운", "4", "10", "35kg", ""],
            ["2026-05-15", "하체", "레그프레스", "4", "10", "90kg", ""],
            ["2026-05-10", "가슴", "벤치프레스", "4", "8", "40kg", ""],
        ]
    )

    draft = generate_weekly_draft(rows, today=__import__("datetime").date(2026, 5, 16), token=VALID_TOKEN)
    active_days = [day for day in draft.days if not day.rest]
    message = render_discord_draft(draft)
    plan = draft_to_plan(draft)

    assert len(active_days) == 3
    assert [day.body_part for day in active_days][-1] == "에어소프트/컨디셔닝"
    assert active_days[-1].duration_minutes == 180
    assert active_days[-1].exercises[0].name == "에어소프트"
    assert "헬스 2회 + 에어소프트 1회" in message
    assert "예상 180분 중~고강도, 예상 소모 1200~1600kcal" in message
    assert "근력운동 완전 대체가 아니라" in message
    assert "에어소프트 다음날이라 하체 고강도 운동을 피하고 휴식 또는 가벼운 상체/스트레칭" in message
    assert any(event.summary == "운동 - 에어소프트/컨디셔닝" for event in plan.events)
    assert any("에어소프트: 180분 중~고강도, 예상 소모 1200~1600kcal" in event.description for event in plan.events)


def test_cardio_exercise_renders_duration_and_intensity():
    from datetime import date

    draft = WeeklyWorkoutDraft(
        token=VALID_TOKEN,
        plan_id="workout-2026-05-18",
        week_start=date(2026, 5, 18),
        week_end=date(2026, 5, 24),
        days=(
            WorkoutDayPlan(
                day=date(2026, 5, 19),
                weekday="화요일",
                body_part="하체",
                start_time="18:00",
                exercises=(
                    WorkoutExercise(
                        name="유산소",
                        weight="기록 기준",
                        reps="8~12",
                        sets="3",
                        memo="꼭 하기",
                    ),
                ),
            ),
        ),
    )

    message = render_discord_draft(draft)
    plan = draft_to_plan(draft)

    assert "- 유산소: 스텝밀 또는 러닝머신 30분 중강도" in message
    assert "8~12회 3세트" not in message
    assert "- 유산소: 스텝밀 또는 러닝머신 30분 중강도" in plan.events[0].description


def test_cardio_exercise_uses_recorded_equipment():
    from datetime import date

    draft = WeeklyWorkoutDraft(
        token=VALID_TOKEN,
        plan_id="workout-2026-05-18",
        week_start=date(2026, 5, 18),
        week_end=date(2026, 5, 24),
        days=(
            WorkoutDayPlan(
                day=date(2026, 5, 19),
                weekday="화요일",
                body_part="보조/유산소",
                start_time="18:00",
                exercises=(
                    WorkoutExercise(
                        name="유산소",
                        weight="러닝머신",
                        reps="",
                        sets="",
                        memo="25분 저강도",
                    ),
                ),
            ),
        ),
    )

    assert "- 유산소: 러닝머신 25분 저강도" in render_discord_draft(draft)


def test_cardio_exercise_uses_stepmill_equipment():
    from datetime import date

    draft = WeeklyWorkoutDraft(
        token=VALID_TOKEN,
        plan_id="workout-2026-05-18",
        week_start=date(2026, 5, 18),
        week_end=date(2026, 5, 24),
        days=(
            WorkoutDayPlan(
                day=date(2026, 5, 19),
                weekday="화요일",
                body_part="보조/유산소",
                start_time="18:00",
                exercises=(WorkoutExercise(name="유산소", weight="스텝밀", reps="", sets="", memo="20분 중강도"),),
            ),
        ),
    )

    assert "- 유산소: 스텝밀 20분 중강도" in render_discord_draft(draft)

def test_render_discord_draft_includes_token_command():
    draft = generate_weekly_draft([], today=__import__("datetime").date(2026, 5, 16), token=VALID_TOKEN)
    message = render_discord_draft(draft)

    assert "[다음 주 운동 루틴 초안]" in message
    assert f"/workout confirm {VALID_TOKEN}" in message
    assert "캘린더 등록은" in message


def test_draft_json_round_trip_and_calendar_plan():
    draft = generate_weekly_draft(
        rows_from_values([["운동 부위", "운동명"], ["등", "렛풀다운"]]),
        today=__import__("datetime").date(2026, 5, 16),
        token=VALID_TOKEN,
    )

    loaded = draft_from_json(draft_to_json(draft))
    plan = draft_to_plan(loaded)

    assert loaded.plan_id == "workout-2026-05-18"
    assert plan.token == VALID_TOKEN
    assert any(event.summary == "운동 - 등" for event in plan.events)


def test_revise_weekly_draft_changes_time_excludes_and_moves():
    draft = generate_weekly_draft(
        rows_from_values(
            [
                ["운동 부위", "운동명"],
                ["등", "렛풀다운"],
                ["하체", "레그프레스"],
            ]
        ),
        today=__import__("datetime").date(2026, 5, 16),
        token=VALID_TOKEN,
    )

    revised, _ = revise_weekly_draft(draft, "월요일 21:00으로 변경")
    assert revised.days[0].start_time == "21:00"

    revised, _ = revise_weekly_draft(revised, "수요일 운동 제외")
    assert revised.days[2].rest is True

    revised, _ = revise_weekly_draft(revised, "하체는 금요일로 이동")
    assert "하체" in revised.days[4].body_part


def test_weekly_workout_state_store_is_idempotent_and_private(tmp_path):
    path = tmp_path / "state" / "workouts.json"
    store = WeeklyWorkoutStateStore(path)
    draft = generate_weekly_draft([], today=__import__("datetime").date(2026, 5, 16), token=VALID_TOKEN)

    state = store.upsert_draft(draft, message_id="msg-1", thread_id="thread-1", guild_id="guild-1", channel_id="channel-1")
    state_again = store.upsert_draft(draft)

    assert state["discord_message_id"] == "msg-1"
    assert state["discord_thread_id"] == "thread-1"
    assert state["discord_guild_id"] == "guild-1"
    assert state["discord_channel_id"] == "channel-1"
    assert state["status"] == "waiting_confirmation"
    assert state_again["discord_message_id"] == "msg-1"
    assert store.get_week("2026-05-18")["token"] == VALID_TOKEN
    assert oct(path.parent.stat().st_mode & 0o777) == "0o700"
    assert oct(path.stat().st_mode & 0o777) == "0o600"


def test_weekly_workout_state_store_marks_confirmation_and_calendar_results(tmp_path):
    store = WeeklyWorkoutStateStore(tmp_path / "workouts.json")
    draft = generate_weekly_draft([], today=__import__("datetime").date(2026, 5, 16), token=VALID_TOKEN)
    store.upsert_draft(draft)

    confirmed = store.mark_confirmed(VALID_TOKEN)
    applied = store.save_calendar_results(VALID_TOKEN, [{"id": "event-1"}])

    assert confirmed["status"] == "confirmed"
    assert applied["calendar_event_ids"] == ["event-1"]
    assert applied["status"] == "calendar_registered"


def test_post_weekly_draft_to_discord_creates_thread(monkeypatch):
    import cron.workout as workout

    draft = generate_weekly_draft([], today=__import__("datetime").date(2026, 5, 16), token=VALID_TOKEN)
    calls = []

    def fake_post(channel_id, content):
        calls.append(("post", channel_id, content))
        return {"id": "msg-1"}

    def fake_thread(channel_id, message_id, name):
        calls.append(("thread", channel_id, message_id, name))
        return {"id": "thread-1"}

    monkeypatch.setattr(workout, "post_discord_message", fake_post)
    monkeypatch.setattr(workout, "create_discord_thread", fake_thread)

    result = post_weekly_draft_to_discord("channel-1", draft)

    assert result["message_id"] == "msg-1"
    assert result["thread_id"] == "thread-1"
    assert calls[1] == ("thread", "channel-1", "msg-1", "운동 루틴 확정 2026-05-18 주차")


def test_post_weekly_draft_to_discord_reuses_existing_thread(monkeypatch):
    import cron.workout as workout

    draft = generate_weekly_draft([], today=__import__("datetime").date(2026, 5, 16), token=VALID_TOKEN)
    calls = []
    monkeypatch.setattr(workout, "post_discord_message", lambda channel_id, content: calls.append(channel_id) or {"id": "msg-2"})

    result = post_weekly_draft_to_discord("channel-1", draft, existing_thread_id="thread-1")

    assert result == {"message_id": "msg-2", "thread_id": "thread-1", "reused_thread": "true"}
    assert calls == ["thread-1"]


def test_workout_weekly_plugin_only_targets_configured_discord_channel(monkeypatch):
    from plugins.workout_weekly import _is_target_discord_channel

    monkeypatch.setenv("WORKOUT_DISCORD_CHANNEL_ID", "channel-1")
    event = SimpleNamespace(
        source=SimpleNamespace(
            platform=SimpleNamespace(value="discord"),
            chat_id="thread-1",
            parent_chat_id="channel-1",
        )
    )

    assert _is_target_discord_channel(event) is True


def test_workout_weekly_plugin_ignores_unclear_text(monkeypatch):
    from plugins.workout_weekly import _on_pre_gateway_dispatch

    monkeypatch.setenv("WORKOUT_DISCORD_CHANNEL_ID", "channel-1")
    monkeypatch.setenv("WORKOUT_DISCORD_ALLOWED_USER_IDS", "user-1")
    event = SimpleNamespace(
        text="월요일 20:00으로 변경",
        source=SimpleNamespace(
            platform=SimpleNamespace(value="discord"),
            chat_id="channel-1",
            parent_chat_id=None,
            user_id="user-1",
        ),
    )

    assert _on_pre_gateway_dispatch(event) is None


def test_workout_weekly_plugin_confirms_latest_pending_clear_text(monkeypatch, tmp_path):
    import plugins.workout_weekly as plugin

    monkeypatch.setenv("WORKOUT_DISCORD_CHANNEL_ID", "channel-1")
    monkeypatch.setenv("WORKOUT_DISCORD_ALLOWED_USER_IDS", "user-1")
    store = WeeklyWorkoutStateStore(tmp_path / "workouts.json")
    draft = generate_weekly_draft([], today=__import__("datetime").date(2026, 5, 16), token=VALID_TOKEN)
    store.upsert_draft(draft)
    replies = []
    monkeypatch.setattr(plugin, "_state_store", lambda: store)
    monkeypatch.setattr(plugin, "_apply_confirmed", lambda token: 3)
    monkeypatch.setattr(plugin, "_reply", lambda event, text: replies.append(text))
    event = SimpleNamespace(
        text="확정",
        source=SimpleNamespace(
            platform=SimpleNamespace(value="discord"),
            chat_id="channel-1",
            parent_chat_id=None,
            user_id="user-1",
        ),
    )

    result = plugin._on_pre_gateway_dispatch(event)

    assert result == {"action": "skip", "reason": "workout-confirmed"}
    assert store.get_week("2026-05-18")["status"] == "confirmed"
    assert "Google Calendar 이벤트 3개" in replies[0]


def test_workout_weekly_plugin_revises_pending_draft(monkeypatch, tmp_path):
    import plugins.workout_weekly as plugin

    monkeypatch.setenv("WORKOUT_DISCORD_CHANNEL_ID", "channel-1")
    monkeypatch.setenv("WORKOUT_DISCORD_ALLOWED_USER_IDS", "user-1")
    store = WeeklyWorkoutStateStore(tmp_path / "workouts.json")
    draft = generate_weekly_draft([], today=__import__("datetime").date(2026, 5, 16), token=VALID_TOKEN)
    store.upsert_draft(draft, message_id="msg-1")
    posts = []
    monkeypatch.setattr(plugin, "_state_store", lambda: store)
    monkeypatch.setattr(plugin, "post_discord_message", lambda channel_id, text: posts.append(text) or {"id": "msg-2"})
    event = SimpleNamespace(
        text="월요일 21:00으로 변경",
        source=SimpleNamespace(
            platform=SimpleNamespace(value="discord"),
            chat_id="channel-1",
            parent_chat_id=None,
            user_id="user-1",
        ),
    )

    result = plugin._on_pre_gateway_dispatch(event)

    assert result == {"action": "skip", "reason": "workout-revised"}
    assert store.get_week("2026-05-18")["discord_message_id"] == "msg-2"
    assert "월요일 21:00" in posts[0]


def test_workout_weekly_plugin_requires_allowed_user(monkeypatch, tmp_path):
    import plugins.workout_weekly as plugin

    monkeypatch.setenv("WORKOUT_DISCORD_CHANNEL_ID", "channel-1")
    monkeypatch.setenv("WORKOUT_DISCORD_ALLOWED_USER_IDS", "user-1")
    store = WeeklyWorkoutStateStore(tmp_path / "workouts.json")
    draft = generate_weekly_draft([], today=__import__("datetime").date(2026, 5, 16), token=VALID_TOKEN)
    store.upsert_draft(draft, thread_id="thread-1")
    monkeypatch.setattr(plugin, "_state_store", lambda: store)
    event = SimpleNamespace(
        text="확정",
        source=SimpleNamespace(
            platform=SimpleNamespace(value="discord"),
            chat_id="thread-1",
            thread_id="thread-1",
            parent_chat_id="channel-1",
            user_id="user-2",
        ),
    )

    assert plugin._on_pre_gateway_dispatch(event) == {"action": "skip", "reason": "workout-unauthorized-user"}


def test_workout_weekly_plugin_uses_env_allowed_users_when_config_empty(monkeypatch):
    import plugins.workout_weekly as plugin

    monkeypatch.setenv("DISCORD_ALLOWED_USER_IDS", "user-1")
    monkeypatch.setattr(plugin, "get_workout_config", lambda: WorkoutConfig())
    event = SimpleNamespace(
        source=SimpleNamespace(
            user_id="user-1",
            user_id_alt="",
        )
    )

    assert plugin._is_allowed_user(event) is True


def test_workout_weekly_plugin_handles_bare_workout_log_in_target_channel(monkeypatch, tmp_path):
    import plugins.workout_weekly as plugin

    monkeypatch.setenv("WORKOUT_DISCORD_CHANNEL_ID", "channel-1")
    monkeypatch.setenv("WORKOUT_DISCORD_ALLOWED_USER_IDS", "user-1")
    append_store = WorkoutSheetAppendStateStore(tmp_path / "append.json")
    captured = {}
    replies = []

    def fake_append_workout_log_entries(sheets, config, entries):
        captured["sheets"] = sheets
        captured["config"] = config
        captured["entries"] = entries
        return SimpleNamespace(
            kind="workout_log",
            spreadsheet_id="sheet-1",
            updated_range="Workout!A2:H2",
            row_count=len(entries),
        )

    monkeypatch.setattr(
        plugin,
        "get_workout_config",
        lambda: WorkoutConfig(timezone="Asia/Seoul", discord_allowed_user_ids=("user-1",)),
    )
    monkeypatch.setattr(plugin, "build_google_service", lambda *args, **kwargs: "fake-sheets")
    monkeypatch.setattr(plugin, "append_workout_log_entries", fake_append_workout_log_entries)
    monkeypatch.setattr(plugin, "_append_state_store", lambda: append_store)
    monkeypatch.setattr(plugin, "_reply", lambda event, text: replies.append(text))
    event = SimpleNamespace(
        text="workout log\n오늘\n- 체스트프레스 머신 30kg 12개회 3세트",
        source=SimpleNamespace(
            platform=SimpleNamespace(value="discord"),
            chat_id="channel-1",
            parent_chat_id=None,
            user_id="user-1",
        ),
    )

    result = plugin._on_pre_gateway_dispatch(event)

    assert result == {"action": "skip", "reason": "workout-log-appended"}
    assert captured["sheets"] == "fake-sheets"
    assert len(captured["entries"]) == 1
    assert captured["entries"][0].exercise == "체스트프레스 머신"
    assert captured["entries"][0].weight == "30kg"
    assert captured["entries"][0].reps == "12개"
    assert captured["entries"][0].sets == "3"
    assert replies == ["운동기록 시트에 1행 추가했습니다."]
    assert append_store.load()["last_append"]["kind"] == "workout_log"


def test_install_workout_weekly_cron_copies_import_runtime(monkeypatch, tmp_path):
    import scripts.install_workout_weekly_cron as installer

    hermes_home = tmp_path / ".hermes"
    monkeypatch.setenv("HERMES_HOME", str(hermes_home))
    monkeypatch.setattr(installer, "get_hermes_home", lambda: hermes_home)

    installed = installer._install_script()

    assert installed == hermes_home / "scripts" / "workout_weekly_job.py"
    assert (hermes_home / "scripts" / "workout_runtime" / "cron" / "workout.py").exists()

    result = subprocess.run(
        [sys.executable, str(installed), "--help"],
        capture_output=True,
        cwd=tmp_path,
        text=True,
        check=False,
    )
    assert result.returncode == 0
    assert "Generate and apply weekly workout routines" in result.stdout
