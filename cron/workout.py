"""Risk-first weekly workout automation helpers.

The module keeps external side effects explicit: spreadsheet, Discord, and
calendar clients are injected or built by the caller, and calendar writes are
gated by a deterministic confirmation token.
"""

from __future__ import annotations

import hashlib
import csv
import json
import os
import re
import secrets
from dataclasses import asdict, dataclass, field, replace
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any, Mapping, MutableMapping, Sequence
from urllib.parse import parse_qs, urlparse
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

from hermes_constants import get_hermes_home


WORKOUT_DEFAULT_TIMEZONE = "Asia/Seoul"
WORKOUT_MIN_TOKEN_LENGTH = 22
_WORKOUT_COMMAND_RE = re.compile(
    rf"^\s*/workout\s+(confirm|deny)\s+([A-Za-z0-9_-]{{{WORKOUT_MIN_TOKEN_LENGTH},}})\s*$",
    re.IGNORECASE,
)
_WORKOUT_DATA_ACTIONS = "log|inbody|recent|today|undo|help"
_WORKOUT_DATA_COMMAND_RE = re.compile(rf"^\s*/?workout\s+({_WORKOUT_DATA_ACTIONS})\b", re.IGNORECASE)
_WORKOUT_ACTION_DATA_COMMAND_RE = re.compile(
    rf"^\s*/?workout\s+action\s*[:=]\s*({_WORKOUT_DATA_ACTIONS})\b",
    re.IGNORECASE,
)
_WORKOUT_CONFIRM_RE = re.compile(r"^\s*(확정|이대로\s*확정|캘린더\s*등록|일정\s*등록|등록\s*진행|확인\s*등록(?:\s*진행(?:해줘|해|요)?)?|calendar\s*confirm)\s*[.!。！]*\s*$", re.IGNORECASE)
_WORKOUT_DENY_RE = re.compile(r"^\s*(거절|취소|초안\s*취소|deny|cancel)\s*[.!。！]*\s*$", re.IGNORECASE)
_HERMES_WORKOUT_MARKER = "hermes-workout"


class SheetGidResolutionError(ValueError):
    """Raised when a Google Sheets gid cannot be resolved safely."""


class CalendarConflictError(RuntimeError):
    """Raised when a deterministic event id conflicts with a non-Hermes event."""


@dataclass(frozen=True)
class SheetsUrlParts:
    spreadsheet_id: str
    gid: str


@dataclass(frozen=True)
class WorkoutCommand:
    action: str
    token: str


@dataclass(frozen=True)
class WorkoutDecision:
    action: str
    token: str | None = None


@dataclass(frozen=True)
class WorkoutConfig:
    spreadsheet_url: str | None = None
    sheet_range: str | None = None
    csv_path: str | None = None
    inbody_spreadsheet_url: str | None = None
    inbody_sheet_range: str | None = None
    workout_log_spreadsheet_url: str | None = None
    workout_log_sheet_range: str | None = None
    monthly_record_spreadsheet_url: str | None = None
    monthly_record_sheet_range: str | None = None
    draft_spreadsheet_url: str | None = None
    draft_sheet_range: str | None = None
    discord_channel_id: str | None = None
    discord_guild_id: str | None = None
    discord_allowed_user_ids: tuple[str, ...] = ()
    calendar_id: str | None = None
    timezone: str = WORKOUT_DEFAULT_TIMEZONE
    default_weekday_time: str = "18:00"
    default_weekend_time: str = "18:00"
    duration_minutes: int = 60
    column_map: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class WorkoutEvent:
    summary: str
    start: str
    end: str
    timezone: str = WORKOUT_DEFAULT_TIMEZONE
    description: str = ""
    location: str = ""
    identity_key: str | None = None


@dataclass(frozen=True)
class WorkoutPlan:
    token: str
    events: Sequence[WorkoutEvent]
    plan_id: str | None = None
    metadata: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class WorkoutSourceRow:
    date_or_week: str = ""
    weekday: str = ""
    body_part: str = ""
    exercise: str = ""
    sets: str = ""
    reps: str = ""
    weight: str = ""
    memo: str = ""
    difficulty: str = ""
    recent_record: str = ""


@dataclass(frozen=True)
class BodyMetricRow:
    date_or_week: str = ""
    weight: str = ""
    skeletal_muscle_mass: str = ""
    body_fat_percent: str = ""
    memo: str = ""


@dataclass(frozen=True)
class WorkoutDataCommand:
    action: str


@dataclass(frozen=True)
class WorkoutLogEntry:
    date: date
    body_part: str
    exercise: str
    weight: str = ""
    reps: str = ""
    sets: str = ""
    rpe: str = ""
    status: str = "O"
    memo: str = ""


@dataclass(frozen=True)
class InBodyLogEntry:
    measured_at: str
    condition: str = ""
    height_cm: str = ""
    age: str = ""
    gender: str = ""
    weight_kg: str = ""
    skeletal_muscle_mass_kg: str = ""
    body_fat_percent: str = ""
    body_fat_mass_kg: str = ""
    bmi: str = ""
    basal_metabolic_rate_kcal: str = ""
    inbody_score: str = ""
    waist_hip_ratio: str = ""
    visceral_fat_level: str = ""
    fat_free_mass_kg: str = ""
    recommended_calories_kcal: str = ""
    target_weight_kg: str = ""
    weight_control_kg: str = ""
    fat_control_kg: str = ""
    muscle_control_kg: str = ""
    memo: str = ""


@dataclass(frozen=True)
class SheetAppendResult:
    spreadsheet_id: str
    sheet_range: str
    updated_range: str
    row_count: int
    rows: Sequence[Sequence[Any]]
    kind: str


@dataclass(frozen=True)
class WorkoutExercise:
    name: str
    sets: str
    reps: str
    weight: str
    memo: str = ""


@dataclass(frozen=True)
class WorkoutDayPlan:
    day: date
    weekday: str
    body_part: str
    exercises: Sequence[WorkoutExercise] = field(default_factory=tuple)
    start_time: str | None = None
    duration_minutes: int = 60
    rest: bool = False
    recommendation_reason: str = ""


@dataclass(frozen=True)
class WeeklyWorkoutDraft:
    token: str
    plan_id: str
    week_start: date
    week_end: date
    days: Sequence[WorkoutDayPlan]
    source_summary: Mapping[str, Any] = field(default_factory=dict)


@dataclass
class PendingWorkoutConfirmation:
    token: str
    status: str = "pending"
    plan_id: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)

    @property
    def confirmed(self) -> bool:
        return self.status == "confirmed"


class PendingWorkoutStore:
    """Small JSON-backed token/status store for pending workout plans.

    Confirmation tokens are bearer-like while active. Path-backed stores are
    therefore written with owner-only directory/file permissions.
    """

    def __init__(self, path: str | Path | None = None, mapping: MutableMapping[str, dict[str, Any]] | None = None):
        self.path = Path(path).expanduser() if path is not None else None
        self._mapping = mapping

    def _load(self) -> dict[str, dict[str, Any]]:
        if self._mapping is not None:
            return dict(self._mapping)
        if self.path is None or not self.path.exists():
            return {}
        with self.path.open("r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            raise ValueError("pending workout store must contain a JSON object")
        return data

    def _save(self, data: dict[str, dict[str, Any]]) -> None:
        if self._mapping is not None:
            self._mapping.clear()
            self._mapping.update(data)
            return
        if self.path is None:
            raise ValueError("PendingWorkoutStore requires a path or mapping")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        os.chmod(self.path.parent, 0o700)
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
        fd = os.open(tmp, flags, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2, sort_keys=True)
            os.chmod(tmp, 0o600)
            tmp.replace(self.path)
            os.chmod(self.path, 0o600)
        except Exception:
            try:
                tmp.unlink(missing_ok=True)
            finally:
                raise

    def get(self, token: str) -> PendingWorkoutConfirmation | None:
        raw = self._load().get(token)
        if raw is None:
            return None
        return PendingWorkoutConfirmation(
            token=token,
            status=str(raw.get("status", "pending")),
            plan_id=raw.get("plan_id"),
            metadata=dict(raw.get("metadata") or {}),
        )

    def put(self, pending: PendingWorkoutConfirmation) -> None:
        data = self._load()
        data[pending.token] = {
            "status": pending.status,
            "plan_id": pending.plan_id,
            "metadata": pending.metadata,
        }
        self._save(data)


def get_workout_config(env: Mapping[str, str] | None = None) -> WorkoutConfig:
    cfg: Mapping[str, Any] = {}
    if env is None:
        try:
            from hermes_cli.config import load_config

            loaded = load_config()
            raw = loaded.get("workout", {}) if isinstance(loaded, dict) else {}
            if isinstance(raw, Mapping):
                cfg = raw
        except Exception:
            cfg = {}
        env = os.environ
    else:
        env = env

    def setting(key: str, env_name: str, default: Any = None, *env_aliases: str) -> Any:
        for name in (env_name, *env_aliases):
            value = env.get(name)
            if value not in (None, ""):
                return value
        return cfg.get(key, default)

    def csv_setting(key: str, env_name: str, *env_aliases: str) -> tuple[str, ...]:
        raw = setting(key, env_name, "", *env_aliases)
        if isinstance(raw, str):
            return tuple(part.strip() for part in raw.split(",") if part.strip())
        if isinstance(raw, Sequence) and not isinstance(raw, (bytes, bytearray)):
            return tuple(str(part).strip() for part in raw if str(part).strip())
        return ()

    duration = env.get("WORKOUT_DURATION_MINUTES") or "60"
    column_map: dict[str, str] = {}
    raw_column_map = env.get("WORKOUT_COLUMN_MAP_JSON")
    if raw_column_map:
        try:
            raw = json.loads(raw_column_map)
            if isinstance(raw, dict):
                column_map = {str(k): str(v) for k, v in raw.items()}
        except json.JSONDecodeError as exc:
            raise ValueError("WORKOUT_COLUMN_MAP_JSON must be a JSON object") from exc
    elif isinstance(cfg.get("column_map"), Mapping):
        column_map = {str(k): str(v) for k, v in cfg["column_map"].items()}
    duration = setting("duration_minutes", "WORKOUT_DURATION_MINUTES", 60)
    return WorkoutConfig(
        spreadsheet_url=setting("spreadsheet_url", "WORKOUT_SPREADSHEET_URL"),
        sheet_range=setting("sheet_range", "WORKOUT_SHEET_RANGE"),
        csv_path=setting("csv_path", "WORKOUT_CSV_PATH"),
        inbody_spreadsheet_url=setting("inbody_spreadsheet_url", "WORKOUT_INBODY_SPREADSHEET_URL"),
        inbody_sheet_range=setting("inbody_sheet_range", "WORKOUT_INBODY_SHEET_RANGE"),
        workout_log_spreadsheet_url=setting("workout_log_spreadsheet_url", "WORKOUT_LOG_SPREADSHEET_URL"),
        workout_log_sheet_range=setting("workout_log_sheet_range", "WORKOUT_LOG_SHEET_RANGE"),
        monthly_record_spreadsheet_url=setting("monthly_record_spreadsheet_url", "WORKOUT_MONTHLY_RECORD_SPREADSHEET_URL"),
        monthly_record_sheet_range=setting("monthly_record_sheet_range", "WORKOUT_MONTHLY_RECORD_SHEET_RANGE"),
        draft_spreadsheet_url=setting("draft_spreadsheet_url", "WORKOUT_DRAFT_SPREADSHEET_URL"),
        draft_sheet_range=setting("draft_sheet_range", "WORKOUT_DRAFT_SHEET_RANGE"),
        discord_channel_id=setting("discord_channel_id", "WORKOUT_DISCORD_CHANNEL_ID", None, "DISCORD_WORKOUT_CHANNEL_ID"),
        discord_guild_id=setting("discord_guild_id", "WORKOUT_DISCORD_GUILD_ID", None, "DISCORD_WORKOUT_GUILD_ID"),
        discord_allowed_user_ids=csv_setting("discord_allowed_user_ids", "WORKOUT_DISCORD_ALLOWED_USER_IDS", "DISCORD_ALLOWED_USER_IDS"),
        calendar_id=setting("calendar_id", "WORKOUT_CALENDAR_ID", None, "GOOGLE_CALENDAR_ID"),
        timezone=setting("timezone", "WORKOUT_TIMEZONE", WORKOUT_DEFAULT_TIMEZONE) or WORKOUT_DEFAULT_TIMEZONE,
        default_weekday_time=setting("default_weekday_time", "WORKOUT_DEFAULT_WEEKDAY_TIME", "18:00") or "18:00",
        default_weekend_time=setting("default_weekend_time", "WORKOUT_DEFAULT_WEEKEND_TIME", "18:00") or "18:00",
        duration_minutes=int(duration),
        column_map=column_map,
    )


def parse_workout_command(text: str) -> WorkoutCommand | None:
    """Parse only deterministic workout token commands.

    Normal prose, localized words like "확정", partial commands, and short
    tokens intentionally return None. Tokens should be generated with at least
    128 bits of randomness, e.g. secrets.token_urlsafe(16).
    """

    match = _WORKOUT_COMMAND_RE.match(text or "")
    if not match:
        return None
    return WorkoutCommand(action=match.group(1).lower(), token=match.group(2))


def parse_workout_decision(text: str) -> WorkoutDecision | None:
    command = parse_workout_command(text)
    if command is not None:
        return WorkoutDecision(action=command.action, token=command.token)
    if _WORKOUT_CONFIRM_RE.match(text or ""):
        return WorkoutDecision(action="confirm")
    if _WORKOUT_DENY_RE.match(text or ""):
        return WorkoutDecision(action="deny")
    return None


def parse_workout_data_command(text: str) -> WorkoutDataCommand | None:
    if re.match(r"^\s*/?workout\s*$", text or "", re.IGNORECASE):
        return WorkoutDataCommand(action="help")
    match = _WORKOUT_DATA_COMMAND_RE.match(text or "")
    if not match:
        match = _WORKOUT_ACTION_DATA_COMMAND_RE.match(text or "")
    if not match:
        return None
    return WorkoutDataCommand(action=match.group(1).lower())


def parse_sheets_url(url: str) -> SheetsUrlParts:
    parsed = urlparse(url)
    match = re.search(r"/spreadsheets/d/([^/]+)", parsed.path)
    if not match:
        raise ValueError("Google Sheets URL must include /spreadsheets/d/<spreadsheet_id>")
    qs = parse_qs(parsed.query)
    gid = (qs.get("gid") or [None])[0]
    if gid is None and parsed.fragment:
        gid = (parse_qs(parsed.fragment).get("gid") or [None])[0]
    if gid is None:
        raise ValueError("Google Sheets URL must include an explicit gid")
    return SheetsUrlParts(spreadsheet_id=match.group(1), gid=str(gid))


def _sibling_gid_url(url: str, gid: str) -> str:
    parsed = urlparse(url)
    query = re.sub(r"gid=\d+", f"gid={gid}", parsed.query) if parsed.query else f"gid={gid}"
    fragment = re.sub(r"gid=\d+", f"gid={gid}", parsed.fragment) if parsed.fragment else f"gid={gid}"
    return parsed._replace(query=query, fragment=fragment).geturl()


_DEFAULT_COLUMN_MAP = {
    "date_or_week": "날짜|일자|주차|date|week",
    "weekday": "요일|weekday|day",
    "body_part": "운동 부위|부위|body part|muscle|target",
    "exercise": "운동명|운동|exercise|name",
    "sets": "세트 수|세트|sets",
    "reps": "반복 수|반복|횟수|reps",
    "weight": "중량|무게|weight|kg",
    "memo": "메모|비고|memo|note",
    "difficulty": "난이도|수행 가능 여부|가능 여부|difficulty|status",
    "recent_record": "최근 수행 기록|최근기록|recent record|last",
}
_DEFAULT_BODY_METRIC_COLUMN_MAP = {
    "date_or_week": "날짜|일자|측정일|검사일시|주차|date|week",
    "weight": "체중|체중(kg)|몸무게|weight|body weight",
    "skeletal_muscle_mass": "골격근량|골격근량(kg)|근육량|skeletal muscle mass|smm|muscle",
    "body_fat_percent": "체지방률|체지방률(%)|체지방|body fat percent|body fat|pbf",
    "memo": "메모|비고|측정조건|memo|note",
}
_WEEKDAYS_KO = ("월요일", "화요일", "수요일", "목요일", "금요일", "토요일", "일요일")
_WEEKDAY_ALIASES = {
    "월": 0,
    "월요일": 0,
    "화": 1,
    "화요일": 1,
    "수": 2,
    "수요일": 2,
    "목": 3,
    "목요일": 3,
    "금": 4,
    "금요일": 4,
    "토": 5,
    "토요일": 5,
    "일": 6,
    "일요일": 6,
}
_TARGET_SPLIT = ("등", "가슴/어깨", "하체", "휴식", "등/팔", "하체/코어", "휴식")
_PAIN_RE = re.compile(r"통증|아픔|부상|pain|injur|sore", re.IGNORECASE)
AIRSOFT_BODY_PART = "에어소프트/컨디셔닝"
AIRSOFT_DURATION_MINUTES = 180
AIRSOFT_INTENSITY = "중~고강도"
AIRSOFT_CALORIES = "1200~1600kcal"
_AIRSOFT_RE = re.compile(r"에어\s*소프트|air\s*soft|airsoft", re.IGNORECASE)


def next_week_range(today: date | None = None) -> tuple[date, date]:
    today = today or date.today()
    days_until_next_monday = 7 - today.weekday()
    if days_until_next_monday <= 0:
        days_until_next_monday += 7
    start = today + timedelta(days=days_until_next_monday)
    return start, start + timedelta(days=6)


def _normalize_header(value: str) -> str:
    return re.sub(r"\s+", " ", str(value or "").strip()).casefold()


def _aliases(pattern: str) -> set[str]:
    return {_normalize_header(part) for part in pattern.split("|") if part.strip()}


def _resolve_column_indices(headers: Sequence[str], column_map: Mapping[str, str] | None = None) -> dict[str, int]:
    normalized = [_normalize_header(h) for h in headers]
    merged = {**_DEFAULT_COLUMN_MAP, **(column_map or {})}
    indices: dict[str, int] = {}
    for field_name, pattern in merged.items():
        aliases = _aliases(str(pattern))
        for idx, header in enumerate(normalized):
            if header in aliases:
                indices[field_name] = idx
                break
    return indices


def rows_from_values(values: Sequence[Sequence[Any]], column_map: Mapping[str, str] | None = None) -> list[WorkoutSourceRow]:
    if not values:
        return []
    headers = [str(v) for v in values[0]]
    indices = _resolve_column_indices(headers, column_map)
    rows: list[WorkoutSourceRow] = []
    for raw_row in values[1:]:
        if not any(str(cell).strip() for cell in raw_row):
            continue

        def cell(name: str) -> str:
            idx = indices.get(name)
            if idx is None or idx >= len(raw_row):
                return ""
            return str(raw_row[idx]).strip()

        row = WorkoutSourceRow(
            date_or_week=cell("date_or_week"),
            weekday=cell("weekday"),
            body_part=cell("body_part"),
            exercise=cell("exercise"),
            sets=cell("sets"),
            reps=cell("reps"),
            weight=cell("weight"),
            memo=cell("memo"),
            difficulty=cell("difficulty"),
            recent_record=cell("recent_record"),
        )
        if row.exercise or row.body_part:
            rows.append(row)
    return rows


def body_metric_rows_from_values(
    values: Sequence[Sequence[Any]],
    column_map: Mapping[str, str] | None = None,
) -> list[BodyMetricRow]:
    if not values:
        return []
    headers = [str(v) for v in values[0]]
    indices = _resolve_column_indices(headers, {**_DEFAULT_BODY_METRIC_COLUMN_MAP, **(column_map or {})})
    rows: list[BodyMetricRow] = []
    for raw_row in values[1:]:
        if not any(str(cell).strip() for cell in raw_row):
            continue

        def cell(name: str) -> str:
            idx = indices.get(name)
            if idx is None or idx >= len(raw_row):
                return ""
            return str(raw_row[idx]).strip()

        row = BodyMetricRow(
            date_or_week=cell("date_or_week"),
            weight=cell("weight"),
            skeletal_muscle_mass=cell("skeletal_muscle_mass"),
            body_fat_percent=cell("body_fat_percent"),
            memo=cell("memo"),
        )
        if row.weight or row.skeletal_muscle_mass or row.body_fat_percent:
            rows.append(row)
    return rows


def _local_today(timezone_name: str = WORKOUT_DEFAULT_TIMEZONE) -> date:
    try:
        return datetime.now(ZoneInfo(timezone_name)).date()
    except Exception:
        return datetime.utcnow().date()


def _local_now_text(timezone_name: str = WORKOUT_DEFAULT_TIMEZONE) -> str:
    try:
        now = datetime.now(ZoneInfo(timezone_name))
    except Exception:
        now = datetime.utcnow()
    return f"{now.year:04d}-{now.month:02d}-{now.day:02d} {now.hour}:{now.minute:02d}"


def _strip_data_command(text: str, action: str) -> str:
    text = text or ""
    text = re.sub(
        rf"^\s*/?workout\s+action\s*[:=]\s*{re.escape(action)}\b\s*(?:text\s*[:=]\s*)?",
        "",
        text,
        count=1,
        flags=re.IGNORECASE,
    )
    return re.sub(
        rf"^\s*/?workout\s+{re.escape(action)}\b[:\s-]*(?:text\s*[:=]\s*)?",
        "",
        text,
        count=1,
        flags=re.IGNORECASE,
    ).strip()


def _extract_labeled_date(line: str) -> date | None:
    match = re.search(r"(?:날짜|일자|date|검사일시|측정일)\s*[:=]\s*(.+)$", line, re.IGNORECASE)
    if not match:
        return _parse_source_date(line)
    return _parse_source_date(match.group(1))


def _extract_workout_log_date_hint(text: str, base_date: date) -> date | None:
    if re.search(r"오늘", text):
        return base_date
    if re.search(r"어제", text):
        return base_date - timedelta(days=1)
    if re.search(r"그제", text):
        return base_date - timedelta(days=2)

    explicit = _parse_source_date(text)
    if explicit:
        return explicit

    month_day = re.search(r"(\d{1,2})\s*월\s*(\d{1,2})\s*일", text)
    if month_day:
        try:
            return date(base_date.year, int(month_day.group(1)), int(month_day.group(2)))
        except ValueError:
            return None

    weekday_pattern = r"(월요일|화요일|수요일|목요일|금요일|토요일|일요일)"
    match = re.search(weekday_pattern, text)
    if not match:
        return None
    weekday_idx = _WEEKDAY_ALIASES.get(match.group(1))
    if weekday_idx is None:
        return None
    delta = (base_date.weekday() - weekday_idx) % 7
    return base_date - timedelta(days=delta)


def _remove_workout_log_date_hint(text: str) -> str:
    text = re.sub(r"(?:날짜|일자|date)\s*[:=]\s*\S+", "", text, flags=re.IGNORECASE).strip()
    text = re.sub(r"\b20\d{2}[.\-/]\d{1,2}[.\-/]\d{1,2}\b", "", text).strip()
    text = re.sub(r"\d{1,2}\s*월\s*\d{1,2}\s*일", "", text).strip()
    text = re.sub(r"(오늘|어제|그제|월요일|화요일|수요일|목요일|금요일|토요일|일요일)(?:\s*(?:운동|기록|진행))*", "", text).strip()
    return text


def _extract_body_part(text: str) -> str:
    wanted: list[str] = []
    for label in ("등", "가슴", "어깨", "하체", "팔", "코어", "유산소"):
        if label in text and label not in wanted:
            wanted.append(label)
    if "가슴" in wanted and "어깨" in wanted:
        wanted = ["가슴/어깨", *[label for label in wanted if label not in {"가슴", "어깨"}]]
    return "/".join(wanted)


def _infer_body_part_from_exercises(exercise_names: Sequence[str]) -> str:
    text = " ".join(exercise_names)
    if re.search(r"(스티프|루마니안)\s*데드", text, re.IGNORECASE):
        return "하체"
    scores = {
        "등": len(re.findall(r"로우|랫풀|렛풀|풀다운|데드|리어\s*팩덱|후면", text, re.IGNORECASE)),
        "가슴/어깨": len(re.findall(r"벤치|체스트|플라이|숄더|레터럴|프레스", text, re.IGNORECASE)),
        "하체": len(re.findall(r"스쿼트|레그|런지|힙\s*쓰러스트|컬|익스텐션", text, re.IGNORECASE)),
        "유산소": len(re.findall(r"러닝|런닝|스텝밀|유산소|트레드밀|사이클", text, re.IGNORECASE)),
    }
    best, score = max(scores.items(), key=lambda item: item[1])
    return best if score > 0 else ""


def _clean_exercise_line(line: str) -> str:
    return re.sub(r"^[\s\-*•]+", "", line).strip()


def _workout_log_segments(body: str) -> list[str]:
    def split_bullet_chunk(chunk: str) -> list[str]:
        parts = re.split(r"(?:^|\s+)[\-•]\s+(?=(?:[^\d\s]|\d+\s*층))", chunk.strip())
        return [part.strip() for part in parts if part.strip()]

    def format_segment(label: str, value: str) -> str:
        label = label.strip()
        value = value.strip()
        if not label or not value:
            return ""
        if re.fullmatch(r"날짜|일자|date|메모|memo|비고", label, re.IGNORECASE):
            return f"{label}: {value}"
        return f"{label} {value}"

    def split_colon_chunk(chunk: str) -> list[str]:
        colon_positions = [match.start() for match in re.finditer(r"[:：]", chunk)]
        if not colon_positions:
            return [chunk]
        first_colon = colon_positions[0]
        current_label = chunk[:first_colon].strip()
        current_value_start = first_colon + 1
        pieces: list[str] = []
        for colon_pos in colon_positions[1:]:
            region = chunk[current_value_start:colon_pos]
            split_at = None
            for match in re.finditer(r"\d+(?:\.\d+)?\s*(?:세트|set)", region, re.IGNORECASE):
                split_at = match.end()
            if split_at is None:
                continue
            value = region[:split_at]
            next_label = region[split_at:]
            segment = format_segment(current_label, value)
            if segment:
                pieces.append(segment)
            current_label = next_label.strip()
            current_value_start = colon_pos + 1
        final_segment = format_segment(current_label, chunk[current_value_start:])
        if final_segment:
            pieces.append(final_segment)
        return pieces or [chunk]

    segments: list[str] = []
    for raw_chunk in re.split(r"[\n;]+", body):
        for chunk in split_bullet_chunk(raw_chunk):
            if not chunk:
                continue
            segments.extend(split_colon_chunk(chunk))
    return segments


def _parse_cardio_log_line(line: str) -> tuple[str, str, str, str, str, str] | None:
    raw = _clean_exercise_line(line)
    if not raw:
        return None
    if _AIRSOFT_RE.search(raw):
        duration_match = re.search(r"(\d{1,3})\s*(?:분|min|minutes)|(\d+(?:\.\d+)?)\s*(?:시간|hour|hours|h)\b", raw, re.IGNORECASE)
        minutes = AIRSOFT_DURATION_MINUTES
        if duration_match:
            if duration_match.group(1):
                minutes = int(duration_match.group(1))
            else:
                minutes = int(float(duration_match.group(2)) * 60)
        intensity = AIRSOFT_INTENSITY if minutes >= AIRSOFT_DURATION_MINUTES else "중강도"
        return "에어소프트", intensity, f"{minutes}분", "", "", f"예상 소모 {AIRSOFT_CALORIES}"
    text = re.sub(r"^\s*유산소\s*[:：]?\s*", "", raw).strip()
    if text == raw and not re.search(r"러닝|런닝|스텝밀|트레드밀|러닝머신|런닝머신|사이클|자전거", text, re.IGNORECASE):
        return None
    duration_match = re.search(r"(\d{1,3})\s*(?:분|min|minutes)", text, re.IGNORECASE)
    if not duration_match:
        return None

    equipment = ""
    for pattern, label in (
        (r"스텝밀\s*또는\s*(?:러닝머신|런닝머신|트레드밀)", "스텝밀 또는 러닝머신"),
        (r"스텝밀|천국의\s*계단|stair\s*master|stairmaster", "스텝밀"),
        (r"러닝머신|런닝머신|트레드밀|treadmill", "러닝머신"),
        (r"실내\s*사이클|고정\s*자전거|사이클|자전거|bike|cycle", "실내 사이클"),
    ):
        if re.search(pattern, text, re.IGNORECASE):
            equipment = label
            break
    if not equipment:
        equipment = "유산소"

    intensity = ""
    intensity_match = re.search(
        r"(고강도|중강도|저강도|인터벌|HIIT|Zone\s*2|존\s*2)(?:\s*\([^)]*\))?",
        text,
        re.IGNORECASE,
    )
    if intensity_match:
        intensity = intensity_match.group(0).strip()
    return equipment, intensity, f"{duration_match.group(1)}분", "", "", ""


def _parse_exercise_line(line: str) -> tuple[str, str, str, str, str, str] | None:
    raw = _clean_exercise_line(line)
    if not raw:
        return None
    if re.match(r"^(날짜|일자|date|메모|memo|비고)\s*[:=]", raw, re.IGNORECASE):
        return None
    weight_matches = list(
        re.finditer(
            r"(?:(?:양쪽|덤벨|바벨|봉\s*포함)\s*)?\d+(?:\.\d+)?\s*(?:kg|㎏|장)(?:\s*(?:씩|이상|봉\s*포함|2개|가능\s*무게|가능무게)?)?",
            raw,
            re.IGNORECASE,
        )
    )
    rep_matches = list(
        re.finditer(
            r"(?:\d+\s*(?:~|-|–)\s*\d+|\d+)\s*(?:회|개|번)(?:\s*(?:이상|씩|가능)?)?|최대\s*개수",
            raw,
            re.IGNORECASE,
        )
    )
    rep_matches = [
        match
        for match in rep_matches
        if not any(match.start() < weight.end() and match.end() > weight.start() for weight in weight_matches)
    ]
    set_matches = list(re.finditer(r"\d+(?:\.\d+)?\s*(?:세트|set)", raw, re.IGNORECASE))
    if not (weight_matches or rep_matches or set_matches):
        return None

    first_metric = min(match.start() for match in [*weight_matches, *rep_matches, *set_matches])
    name = raw[:first_metric].strip(" :-")
    if not name:
        return None

    weights = [match.group(0).strip() for match in weight_matches]
    reps = [match.group(0).strip() for match in rep_matches]
    sets = [re.sub(r"\s*(?:세트|set)\s*$", "", match.group(0).strip(), flags=re.IGNORECASE) for match in set_matches]
    rpe_match = re.search(r"\bRPE\s*[:=]?\s*([0-9]+(?:\.[0-9]+)?)", raw, re.IGNORECASE)
    memo = ""
    return (
        name,
        ", ".join(dict.fromkeys(weights)),
        ", ".join(dict.fromkeys(reps)),
        ", ".join(dict.fromkeys(sets)),
        (rpe_match.group(1) if rpe_match else ""),
        memo,
    )


def parse_workout_log_entries(
    text: str,
    timezone_name: str = WORKOUT_DEFAULT_TIMEZONE,
    today: date | None = None,
) -> list[WorkoutLogEntry]:
    command = parse_workout_data_command(text)
    if command is None or command.action != "log":
        raise ValueError("/workout log command is required")

    body = _strip_data_command(text, "log")
    base_date = today or _local_today(timezone_name)
    target_date = base_date
    hinted_date = _extract_workout_log_date_hint(body, base_date)
    if hinted_date:
        target_date = hinted_date
    body_part = ""
    command_memos: list[str] = []
    entries: list[WorkoutLogEntry] = []

    for raw_line in _workout_log_segments(body):
        line = _clean_exercise_line(raw_line)
        if not line:
            continue
        parsed_date = _extract_workout_log_date_hint(line, base_date)
        if parsed_date and not _parse_exercise_line(line):
            target_date = parsed_date
            line = _remove_workout_log_date_hint(line)
            if not line:
                continue
        if parsed_date:
            target_date = parsed_date
            line = _remove_workout_log_date_hint(line)
            if not line:
                continue
        memo_match = re.match(r"^(?:메모|memo|비고)\s*[:=]\s*(.+)$", line, re.IGNORECASE)
        if memo_match:
            command_memos.append(memo_match.group(1).strip())
            continue
        cardio = _parse_cardio_log_line(line)
        if cardio is not None:
            name, weight, reps, sets, rpe, exercise_memo = cardio
            memo_parts = [part for part in [exercise_memo, *command_memos] if part]
            entries.append(
                WorkoutLogEntry(
                    date=target_date,
                    body_part="유산소",
                    exercise=name,
                    weight=weight,
                    reps=reps,
                    sets=sets,
                    rpe=rpe,
                    memo=" / ".join(memo_parts),
                )
            )
            continue
        exercise = _parse_exercise_line(line)
        if exercise is None:
            detected = _extract_body_part(line)
            if detected:
                body_part = detected
            continue
        name, weight, reps, sets, rpe, exercise_memo = exercise
        memo_parts = [part for part in [exercise_memo, *command_memos] if part]
        entries.append(
            WorkoutLogEntry(
                date=target_date,
                body_part=body_part or _infer_body_part_from_exercises([name]) or "기록",
                exercise=name,
                weight=weight,
                reps=reps,
                sets=sets,
                rpe=rpe,
                memo=" / ".join(memo_parts),
            )
        )

    if not entries:
        raise ValueError("운동 기록으로 추가할 운동 항목을 찾지 못했습니다")
    return entries


def _extract_metric(text: str, aliases: Sequence[str]) -> str:
    for alias in aliases:
        escaped = re.escape(alias)
        match = re.search(rf"{escaped}\s*(?:[:=]|\s)\s*(-?\d+(?:\.\d+)?)", text, re.IGNORECASE)
        if match:
            return match.group(1)
    return ""


def _extract_text_value(text: str, aliases: Sequence[str]) -> str:
    for alias in aliases:
        escaped = re.escape(alias)
        match = re.search(rf"{escaped}\s*[:=]\s*(.+)", text, re.IGNORECASE)
        if match:
            return match.group(1).strip()
    return ""


def parse_inbody_log_entry(
    text: str,
    timezone_name: str = WORKOUT_DEFAULT_TIMEZONE,
) -> InBodyLogEntry:
    command = parse_workout_data_command(text)
    if command is None or command.action != "inbody":
        raise ValueError("/workout inbody command is required")
    body = _strip_data_command(text, "inbody")
    measured_at = _extract_text_value(body, ("검사일시", "측정일시", "날짜", "일자", "date")) or _local_now_text(timezone_name)
    parsed_date = _parse_source_date(measured_at)
    if parsed_date and not re.search(r"\d{1,2}:\d{2}", measured_at):
        measured_at = parsed_date.isoformat()

    entry = InBodyLogEntry(
        measured_at=measured_at,
        condition=_extract_text_value(body, ("측정조건", "조건")),
        height_cm=_extract_metric(body, ("신장", "키", "height")),
        age=_extract_metric(body, ("나이", "age")),
        gender=_extract_text_value(body, ("성별", "gender")),
        weight_kg=_extract_metric(body, ("체중(kg)", "체중", "몸무게", "weight")),
        skeletal_muscle_mass_kg=_extract_metric(body, ("골격근량(kg)", "골격근량", "근육량", "skeletal muscle mass", "smm")),
        body_fat_percent=_extract_metric(body, ("체지방률(%)", "체지방률", "body fat percent", "pbf")),
        body_fat_mass_kg=_extract_metric(body, ("체지방량(kg)", "체지방량")),
        bmi=_extract_metric(body, ("BMI", "bmi")),
        basal_metabolic_rate_kcal=_extract_metric(body, ("기초대사량(kcal)", "기초대사량", "bmr")),
        inbody_score=_extract_metric(body, ("인바디점수", "점수", "score")),
        waist_hip_ratio=_extract_metric(body, ("복부지방률", "WHR", "whr")),
        visceral_fat_level=_extract_metric(body, ("내장지방레벨", "내장지방", "visceral")),
        fat_free_mass_kg=_extract_metric(body, ("제지방량(kg)", "제지방량")),
        recommended_calories_kcal=_extract_metric(body, ("권장섭취열량(kcal)", "권장섭취열량")),
        target_weight_kg=_extract_metric(body, ("적정체중(kg)", "적정체중")),
        weight_control_kg=_extract_metric(body, ("체중조절(kg)", "체중조절")),
        fat_control_kg=_extract_metric(body, ("지방조절(kg)", "지방조절")),
        muscle_control_kg=_extract_metric(body, ("근육조절(kg)", "근육조절")),
        memo=_extract_text_value(body, ("메모", "memo", "비고")),
    )
    if not any([entry.weight_kg, entry.skeletal_muscle_mass_kg, entry.body_fat_percent, entry.body_fat_mass_kg]):
        raise ValueError("인바디 수치를 찾지 못했습니다. 체중/골격근량/체지방률 중 하나 이상을 텍스트로 적어주세요")
    return entry


def _read_sheet_target(
    sheets_service: Any,
    spreadsheet_url: str,
    sheet_range: str | None,
    default_columns: str = "A:Z",
) -> tuple[SheetsUrlParts, str, list[list[Any]]]:
    parts = parse_sheets_url(spreadsheet_url)
    resolved = sheet_range or resolve_gid_to_range(sheets_service, parts.spreadsheet_id, parts.gid, default_columns=default_columns)
    result = sheets_service.spreadsheets().values().get(spreadsheetId=parts.spreadsheet_id, range=resolved).execute()
    return parts, resolved, result.get("values", [])


def _workout_log_row(headers: Sequence[str], entry: WorkoutLogEntry) -> list[Any]:
    weekday_number = str(entry.date.weekday() + 1)
    weekday_text = _WEEKDAYS_KO[entry.date.weekday()]
    row: list[Any] = []
    for header in headers:
        normalized = _normalize_header(header)
        if normalized in {"날짜", "일자", "date"}:
            row.append(entry.date.isoformat())
        elif normalized in {"day", "요일", "weekday"}:
            row.append(weekday_number if normalized == "day" else weekday_text)
        elif normalized in {"부위", "운동 부위", "body part", "body_part"}:
            row.append(entry.body_part)
        elif normalized in {"운동명", "운동", "exercise", "name"}:
            row.append(entry.exercise)
        elif normalized in {"중량", "무게", "weight", "kg"}:
            row.append(entry.weight)
        elif normalized in {"반복", "횟수", "reps"}:
            row.append(entry.reps)
        elif normalized in {"세트", "세트 수", "sets"}:
            row.append(entry.sets)
        elif normalized in {"rpe", "난이도"}:
            row.append(entry.rpe)
        elif normalized in {"완료여부", "수행여부", "status"}:
            row.append(entry.status)
        elif normalized in {"메모", "비고", "memo", "note"}:
            row.append(entry.memo)
        else:
            row.append("")
    return row


def append_workout_log_entries(
    sheets_service: Any,
    config: WorkoutConfig,
    entries: Sequence[WorkoutLogEntry],
) -> SheetAppendResult:
    if not entries:
        raise ValueError("No workout log entries to append")
    spreadsheet_url = config.workout_log_spreadsheet_url or config.spreadsheet_url
    if not spreadsheet_url:
        raise ValueError("WORKOUT_LOG_SPREADSHEET_URL is required")
    parts, sheet_range, values = _read_sheet_target(sheets_service, spreadsheet_url, config.workout_log_sheet_range)
    if not values:
        raise ValueError("Workout log sheet has no header row")
    headers = [str(value) for value in values[0]]
    rows = [_workout_log_row(headers, entry) for entry in entries]
    response = (
        sheets_service.spreadsheets()
        .values()
        .append(
            spreadsheetId=parts.spreadsheet_id,
            range=sheet_range,
            valueInputOption="USER_ENTERED",
            insertDataOption="INSERT_ROWS",
            body={"values": rows},
        )
        .execute()
    )
    updated_range = str(response.get("updates", {}).get("updatedRange") or "")
    return SheetAppendResult(parts.spreadsheet_id, sheet_range, updated_range, len(rows), tuple(rows), "workout_log")


def _inbody_row(headers: Sequence[str], entry: InBodyLogEntry) -> list[Any]:
    values = {
        "검사일시": entry.measured_at,
        "측정조건": entry.condition,
        "신장(cm)": entry.height_cm,
        "나이": entry.age,
        "성별": entry.gender,
        "체중(kg)": entry.weight_kg,
        "골격근량(kg)": entry.skeletal_muscle_mass_kg,
        "체지방률(%)": entry.body_fat_percent,
        "체지방량(kg)": entry.body_fat_mass_kg,
        "bmi": entry.bmi,
        "기초대사량(kcal)": entry.basal_metabolic_rate_kcal,
        "인바디점수": entry.inbody_score,
        "복부지방률": entry.waist_hip_ratio,
        "내장지방레벨": entry.visceral_fat_level,
        "제지방량(kg)": entry.fat_free_mass_kg,
        "권장섭취열량(kcal)": entry.recommended_calories_kcal,
        "적정체중(kg)": entry.target_weight_kg,
        "체중조절(kg)": entry.weight_control_kg,
        "지방조절(kg)": entry.fat_control_kg,
        "근육조절(kg)": entry.muscle_control_kg,
        "메모": entry.memo,
    }
    return [values.get(_normalize_header(header), values.get(str(header).strip(), "")) for header in headers]


def append_inbody_log_entry(
    sheets_service: Any,
    config: WorkoutConfig,
    entry: InBodyLogEntry,
) -> SheetAppendResult:
    spreadsheet_url = config.inbody_spreadsheet_url or config.spreadsheet_url
    if not spreadsheet_url:
        raise ValueError("WORKOUT_INBODY_SPREADSHEET_URL is required")
    parts, sheet_range, values = _read_sheet_target(sheets_service, spreadsheet_url, config.inbody_sheet_range)
    if not values:
        raise ValueError("InBody sheet has no header row")
    headers = [str(value) for value in values[0]]
    rows = [_inbody_row(headers, entry)]
    response = (
        sheets_service.spreadsheets()
        .values()
        .append(
            spreadsheetId=parts.spreadsheet_id,
            range=sheet_range,
            valueInputOption="USER_ENTERED",
            insertDataOption="INSERT_ROWS",
            body={"values": rows},
        )
        .execute()
    )
    updated_range = str(response.get("updates", {}).get("updatedRange") or "")
    return SheetAppendResult(parts.spreadsheet_id, sheet_range, updated_range, 1, tuple(rows), "inbody")


def load_workout_log_rows(sheets_service: Any, config: WorkoutConfig) -> list[WorkoutSourceRow]:
    spreadsheet_url = config.workout_log_spreadsheet_url or config.spreadsheet_url
    if not spreadsheet_url:
        raise ValueError("WORKOUT_LOG_SPREADSHEET_URL is required")
    values = _read_sheet_values(sheets_service, spreadsheet_url, config.workout_log_sheet_range)
    return rows_from_values(values, config.column_map)


def render_workout_log_summary(
    rows: Sequence[WorkoutSourceRow],
    *,
    title: str = "최근 운동기록",
    target_date: date | None = None,
    limit: int = 8,
) -> str:
    selected = list(rows)
    if target_date is not None:
        selected = [row for row in selected if _parse_source_date(row.date_or_week) == target_date]
    selected = selected[-limit:]
    if not selected:
        suffix = f" ({target_date.isoformat()})" if target_date else ""
        return f"{title}{suffix}: 기록이 없습니다."
    lines = [f"[{title}]"]
    for row in selected:
        day = row.date_or_week or row.weekday
        detail = " ".join(part for part in [row.weight, row.reps, f"{row.sets}세트" if row.sets else ""] if part)
        lines.append(f"- {day} {row.body_part} / {row.exercise} {detail}".strip())
    return "\n".join(lines)


def load_csv_rows(path: str | Path, column_map: Mapping[str, str] | None = None) -> list[WorkoutSourceRow]:
    with Path(path).expanduser().open("r", encoding="utf-8-sig", newline="") as f:
        return rows_from_values(list(csv.reader(f)), column_map)


def load_google_sheet_rows(
    sheets_service: Any,
    config: WorkoutConfig,
    default_columns: str = "A:Z",
) -> list[WorkoutSourceRow]:
    if not config.spreadsheet_url:
        raise ValueError("WORKOUT_SPREADSHEET_URL is required for Google Sheets loading")
    parts = parse_sheets_url(config.spreadsheet_url)
    sheet_range = config.sheet_range
    if not sheet_range:
        sheet_range = resolve_gid_to_range(sheets_service, parts.spreadsheet_id, parts.gid, default_columns=default_columns)
    result = sheets_service.spreadsheets().values().get(spreadsheetId=parts.spreadsheet_id, range=sheet_range).execute()
    return rows_from_values(result.get("values", []), config.column_map)


def _read_sheet_values(
    sheets_service: Any,
    spreadsheet_url: str,
    sheet_range: str | None,
    default_columns: str = "A:Z",
) -> list[list[Any]]:
    parts = parse_sheets_url(spreadsheet_url)
    resolved_range = sheet_range
    if not resolved_range:
        resolved_range = resolve_gid_to_range(sheets_service, parts.spreadsheet_id, parts.gid, default_columns=default_columns)
    result = sheets_service.spreadsheets().values().get(spreadsheetId=parts.spreadsheet_id, range=resolved_range).execute()
    return result.get("values", [])


def load_google_workout_context(
    sheets_service: Any,
    config: WorkoutConfig,
    default_columns: str = "A:Z",
) -> tuple[list[WorkoutSourceRow], list[BodyMetricRow], list[WorkoutSourceRow]]:
    """Load routine inputs from the configured workout, InBody, and monthly sheets."""

    inbody_url = config.inbody_spreadsheet_url
    workout_url = config.workout_log_spreadsheet_url or config.spreadsheet_url
    if config.spreadsheet_url:
        try:
            legacy_parts = parse_sheets_url(config.spreadsheet_url)
        except ValueError:
            legacy_parts = None
        if legacy_parts and legacy_parts.gid == "1437827383":
            inbody_url = inbody_url or config.spreadsheet_url
            workout_url = config.workout_log_spreadsheet_url or _sibling_gid_url(config.spreadsheet_url, "193458085")
    if not workout_url:
        raise ValueError("WORKOUT_LOG_SPREADSHEET_URL or WORKOUT_SPREADSHEET_URL is required for Google Sheets loading")

    workout_values = _read_sheet_values(
        sheets_service,
        workout_url,
        config.workout_log_sheet_range or config.sheet_range,
        default_columns=default_columns,
    )
    workout_rows = rows_from_values(workout_values, config.column_map)

    body_rows: list[BodyMetricRow] = []
    if inbody_url:
        body_values = _read_sheet_values(
            sheets_service,
            inbody_url,
            config.inbody_sheet_range,
            default_columns=default_columns,
        )
        body_rows = body_metric_rows_from_values(body_values, config.column_map)

    monthly_rows: list[WorkoutSourceRow] = []
    if config.monthly_record_spreadsheet_url:
        monthly_values = _read_sheet_values(
            sheets_service,
            config.monthly_record_spreadsheet_url,
            config.monthly_record_sheet_range,
            default_columns=default_columns,
        )
        monthly_rows = rows_from_values(monthly_values, config.column_map)

    return workout_rows, body_rows, monthly_rows


def append_weekly_draft_rows(
    sheets_service: Any,
    config: WorkoutConfig,
    draft: WeeklyWorkoutDraft,
    default_columns: str = "A:K",
) -> dict[str, Any] | None:
    """Append a generated weekly draft to the configured output sheet."""

    if not config.draft_spreadsheet_url:
        return None
    parts = parse_sheets_url(config.draft_spreadsheet_url)
    sheet_range = config.draft_sheet_range
    if not sheet_range:
        sheet_range = resolve_gid_to_range(
            sheets_service,
            parts.spreadsheet_id,
            parts.gid,
            default_columns=default_columns,
        )
    rows: list[list[Any]] = []
    for day in draft.days:
        exercise_text = "\n".join(
            format_workout_exercise(ex, bullet=False)
            for ex in day.exercises
        )
        memo_text = "\n".join(ex.memo for ex in day.exercises if ex.memo)
        rows.append(
            [
                draft.plan_id,
                draft.token,
                draft.week_start.isoformat(),
                draft.week_end.isoformat(),
                day.day.isoformat(),
                day.weekday,
                day.body_part,
                day.start_time or "",
                day.duration_minutes,
                "휴식" if day.rest else exercise_text,
                memo_text,
            ]
        )
    return (
        sheets_service.spreadsheets()
        .values()
        .append(
            spreadsheetId=parts.spreadsheet_id,
            range=sheet_range,
            valueInputOption="USER_ENTERED",
            insertDataOption="INSERT_ROWS",
            body={"values": rows},
        )
        .execute()
    )


def _row_is_available(row: WorkoutSourceRow) -> bool:
    text = f"{row.memo} {row.difficulty}".strip()
    if _PAIN_RE.search(text):
        return False
    if re.search(r"불가|실패|skip|no|못함", text, re.IGNORECASE):
        return False
    return True


def _parse_number(value: str) -> float | None:
    match = re.search(r"-?\d+(?:\.\d+)?", str(value or "").replace(",", "."))
    if not match:
        return None
    try:
        return float(match.group(0))
    except ValueError:
        return None


def _parse_source_date(value: str) -> date | None:
    text = str(value or "").strip()
    for pattern in ("%Y-%m-%d", "%Y.%m.%d", "%Y/%m/%d", "%m/%d/%Y"):
        try:
            return datetime.strptime(text, pattern).date()
        except ValueError:
            pass
    match = re.search(r"(20\d{2})[.\-/년\s]+(\d{1,2})[.\-/월\s]+(\d{1,2})", text)
    if not match:
        return None
    try:
        return date(int(match.group(1)), int(match.group(2)), int(match.group(3)))
    except ValueError:
        return None


def _metric_trends(rows: Sequence[BodyMetricRow]) -> dict[str, Any]:
    dated = [(parsed, row) for row in rows if (parsed := _parse_source_date(row.date_or_week))]
    if len(dated) < 2:
        return {"count": len(rows)}
    dated.sort(key=lambda item: item[0])
    first = dated[0][1]
    last = dated[-1][1]

    def delta(name: str) -> float | None:
        start = _parse_number(getattr(first, name))
        end = _parse_number(getattr(last, name))
        if start is None or end is None:
            return None
        return round(end - start, 2)

    return {
        "count": len(rows),
        "from": dated[0][0].isoformat(),
        "to": dated[-1][0].isoformat(),
        "weight_delta": delta("weight"),
        "skeletal_muscle_mass_delta": delta("skeletal_muscle_mass"),
        "body_fat_percent_delta": delta("body_fat_percent"),
        "latest_weight": _parse_number(last.weight),
        "latest_skeletal_muscle_mass": _parse_number(last.skeletal_muscle_mass),
        "latest_body_fat_percent": _parse_number(last.body_fat_percent),
    }


def _recent_body_part_dates(rows: Sequence[WorkoutSourceRow]) -> dict[str, date]:
    result: dict[str, date] = {}
    for row in rows:
        row_date = _parse_source_date(row.date_or_week)
        if not row_date or not row.body_part:
            continue
        for part in [part.strip() for part in re.split(r"[/,+]", row.body_part) if part.strip()]:
            if part not in result or row_date > result[part]:
                result[part] = row_date
    return result


def _body_part_fatigue_counts(rows: Sequence[WorkoutSourceRow]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for row in rows:
        if _row_is_available(row):
            continue
        for part in [part.strip() for part in re.split(r"[/,+]", row.body_part) if part.strip()]:
            counts[part] = counts.get(part, 0) + 1
    return counts


def _rank_strength_targets(rows: Sequence[WorkoutSourceRow], monthly_rows: Sequence[WorkoutSourceRow]) -> list[str]:
    base = ["등", "가슴/어깨", "하체", "등/팔", "하체/코어"]
    recency = _recent_body_part_dates([*monthly_rows, *rows])

    def score(body_part: str) -> tuple[int, int]:
        wanted = [part.strip() for part in re.split(r"[/,+]", body_part) if part.strip()]
        latest = max((recency.get(part) for part in wanted if recency.get(part)), default=None)
        return ((latest.toordinal() if latest else 0), base.index(body_part))

    return sorted(base, key=score)


def _recommended_split(
    rows: Sequence[WorkoutSourceRow],
    body_metrics: Sequence[BodyMetricRow],
    monthly_rows: Sequence[WorkoutSourceRow],
) -> tuple[str, ...]:
    trends = _metric_trends(body_metrics)
    ranked = _rank_strength_targets(rows, monthly_rows)
    recorded_parts = {
        part.strip()
        for row in [*monthly_rows, *rows]
        for part in re.split(r"[/,+]", row.body_part or "")
        if part.strip()
    }
    recorded_targets = [
        target
        for target in ranked
        if any(part in recorded_parts for part in re.split(r"[/,+]", target))
    ]
    selected_targets = [*recorded_targets, *[target for target in ranked if target not in recorded_targets]]
    muscle_delta = trends.get("skeletal_muscle_mass_delta")
    primary = selected_targets[0]
    secondary = selected_targets[1]
    if muscle_delta is not None and muscle_delta < -0.2:
        primary = "전신 보강"
    return (primary, "휴식", secondary, "휴식", "휴식", AIRSOFT_BODY_PART, "휴식")


def _day_reason(
    body_part: str,
    rows: Sequence[WorkoutSourceRow],
    body_metrics: Sequence[BodyMetricRow],
    monthly_rows: Sequence[WorkoutSourceRow],
    rest: bool,
    limit: int,
) -> str:
    trends = _metric_trends(body_metrics)
    recent_dates = _recent_body_part_dates([*monthly_rows, *rows])
    fatigue = _body_part_fatigue_counts(rows)
    if rest:
        return "전후 운동일 사이 회복 간격을 확보하려고 휴식일로 배치했습니다."
    if body_part == AIRSOFT_BODY_PART:
        return (
            "에어소프트 3시간을 감량 목적 유산소/컨디셔닝 1일로 인정; "
            "근력운동 완전 대체가 아니라 헬스 2회 + 에어소프트 1회 구성을 우선 반영; "
            f"예상 {AIRSOFT_DURATION_MINUTES}분 {AIRSOFT_INTENSITY}, 예상 소모 {AIRSOFT_CALORIES}"
        )

    reasons: list[str] = []
    wanted = [part.strip() for part in re.split(r"[/,+]", body_part) if part.strip()]
    latest = max((recent_dates.get(part) for part in wanted if recent_dates.get(part)), default=None)
    if latest:
        reasons.append(f"최근 {latest.isoformat()} 수행 이후 회복 간격을 보고 배치")
    if trends.get("weight_delta") is not None or trends.get("skeletal_muscle_mass_delta") is not None or trends.get("body_fat_percent_delta") is not None:
        reasons.append(
            "인바디 변화 "
            f"체중 {trends.get('weight_delta', 'n/a')}kg, "
            f"골격근 {trends.get('skeletal_muscle_mass_delta', 'n/a')}kg, "
            f"체지방률 {trends.get('body_fat_percent_delta', 'n/a')}% 반영"
        )
    if any(fatigue.get(part, 0) for part in wanted):
        reasons.append("통증/실패 메모가 있어 볼륨을 낮춤")
    elif limit >= 4:
        reasons.append("최근 기록이 안정적이라 표준 볼륨 유지")
    else:
        reasons.append("최근 기록 수가 적어 보수적 볼륨 적용")
    return "; ".join(reasons[:3])


def _exercise_limit(body_part: str, rows: Sequence[WorkoutSourceRow], body_metrics: Sequence[BodyMetricRow]) -> int:
    if body_part == AIRSOFT_BODY_PART:
        return 1
    wanted = [part.strip() for part in re.split(r"[/,+]", body_part) if part.strip()]
    fatigue = _body_part_fatigue_counts(rows)
    if any(fatigue.get(part, 0) for part in wanted):
        return 3
    trends = _metric_trends(body_metrics)
    if trends.get("skeletal_muscle_mass_delta") is not None and trends["skeletal_muscle_mass_delta"] < -0.2:
        return 4
    if body_part in {"보조/유산소", "전신 보강"}:
        return 3
    return 4


def _pick_exercises(rows: Sequence[WorkoutSourceRow], body_part: str, limit: int = 4) -> tuple[WorkoutExercise, ...]:
    if body_part == AIRSOFT_BODY_PART:
        return (
            WorkoutExercise(
                name="에어소프트",
                sets="",
                reps=f"{AIRSOFT_DURATION_MINUTES}분",
                weight=AIRSOFT_INTENSITY,
                memo=f"예상 소모 {AIRSOFT_CALORIES}; 유산소/컨디셔닝 1일 인정; 근력운동 완전 대체 아님",
            ),
        )
    wanted = [part.strip() for part in re.split(r"[/,+]", body_part) if part.strip()]
    candidates: list[WorkoutSourceRow] = []
    seen: set[str] = set()
    for row in reversed(rows):
        if not _row_is_available(row) or not row.exercise:
            continue
        row_part = row.body_part or ""
        if body_part != "휴식" and not any(part in row_part for part in wanted):
            continue
        key = _normalize_header(row.exercise)
        if key in seen:
            continue
        seen.add(key)
        candidates.append(row)
        if len(candidates) >= limit:
            break
    if not candidates and body_part != "휴식":
        candidates = [r for r in reversed(rows) if _row_is_available(r) and r.exercise][:limit]
    return tuple(
        WorkoutExercise(
            name=row.exercise,
            sets=row.sets or "3",
            reps=row.reps or row.recent_record or "8~12",
            weight=row.weight or "기록 기준",
            memo=row.memo,
        )
        for row in candidates
    )


_CARDIO_RE = re.compile(r"유산소|러닝|런닝|걷기|트레드밀|러닝머신|런닝머신|스텝밀|천국의계단|자전거|사이클|로잉|일립티컬|스텝퍼|cardio|run|walk|bike", re.IGNORECASE)
_CARDIO_EQUIPMENT_PATTERNS: tuple[tuple[str, str], ...] = (
    (r"스텝밀|천국의\s*계단|stair\s*master|stairmaster", "스텝밀"),
    (r"러닝머신|런닝머신|트레드밀|treadmill", "러닝머신"),
    (r"실내\s*사이클|고정\s*자전거|사이클|자전거|bike|cycle", "실내 사이클"),
    (r"로잉|rowing|rower", "로잉머신"),
    (r"일립티컬|elliptical", "일립티컬"),
    (r"스텝퍼|stepper", "스텝퍼"),
)
_DEFAULT_CARDIO_EQUIPMENT = "스텝밀 또는 러닝머신"


def _is_cardio_exercise(exercise: WorkoutExercise) -> bool:
    return bool(_CARDIO_RE.search(f"{exercise.name} {exercise.memo}"))


def _cardio_equipment(exercise: WorkoutExercise) -> str:
    text = " ".join([exercise.name, exercise.weight, exercise.reps, exercise.sets, exercise.memo])
    for pattern, label in _CARDIO_EQUIPMENT_PATTERNS:
        if re.search(pattern, text, re.IGNORECASE):
            return label
    return _DEFAULT_CARDIO_EQUIPMENT


def _cardio_duration_minutes(exercise: WorkoutExercise) -> int:
    text = " ".join([exercise.name, exercise.weight, exercise.reps, exercise.sets, exercise.memo])
    match = re.search(r"(\d{1,3})\s*(?:분|min|minutes)", text, re.IGNORECASE)
    if match:
        return max(5, min(180, int(match.group(1))))
    return 30


def _cardio_intensity(exercise: WorkoutExercise) -> str:
    text = " ".join([exercise.name, exercise.weight, exercise.reps, exercise.sets, exercise.memo])
    if re.search(r"고강도|인터벌|hiit|전력|sprint", text, re.IGNORECASE):
        return "고강도(인터벌 또는 짧은 문장만 가능한 정도)"
    if re.search(r"저강도|가볍|회복|zone\s*2|존\s*2|걷", text, re.IGNORECASE):
        return "저강도~중강도(대화 가능한 Zone 2 정도)"
    if re.search(r"중강도|moderate", text, re.IGNORECASE):
        return "중강도(숨이 차지만 짧은 대화 가능)"
    return "중강도(숨이 차지만 짧은 대화 가능)"


def _is_airsoft_exercise(exercise: WorkoutExercise) -> bool:
    return bool(_AIRSOFT_RE.search(f"{exercise.name} {exercise.memo}"))


def _format_airsoft_exercise(exercise: WorkoutExercise, *, bullet: bool = True) -> str:
    prefix = "- " if bullet else ""
    duration = _cardio_duration_minutes(exercise)
    if duration < AIRSOFT_DURATION_MINUTES:
        duration = AIRSOFT_DURATION_MINUTES
    return (
        f"{prefix}에어소프트: {duration}분 {AIRSOFT_INTENSITY}, 예상 소모 {AIRSOFT_CALORIES} "
        "(유산소/컨디셔닝 1일 인정, 근력운동 완전 대체 아님)"
    ).strip()


def format_workout_exercise(exercise: WorkoutExercise, *, bullet: bool = True) -> str:
    prefix = "- " if bullet else ""
    if _is_airsoft_exercise(exercise):
        return _format_airsoft_exercise(exercise, bullet=bullet)
    if _is_cardio_exercise(exercise):
        return f"{prefix}{exercise.name}: {_cardio_equipment(exercise)} {_cardio_duration_minutes(exercise)}분 {_cardio_intensity(exercise)}".strip()
    weight = f"{exercise.weight} " if exercise.weight else ""
    return f"{prefix}{exercise.name} {weight}{exercise.reps}회 {exercise.sets}세트".strip()


def generate_weekly_draft(
    rows: Sequence[WorkoutSourceRow],
    body_metrics: Sequence[BodyMetricRow] = (),
    monthly_rows: Sequence[WorkoutSourceRow] = (),
    config: WorkoutConfig | None = None,
    today: date | None = None,
    token: str | None = None,
) -> WeeklyWorkoutDraft:
    config = config or WorkoutConfig()
    week_start, week_end = next_week_range(today)
    token = token or secrets.token_urlsafe(16)
    plan_id = f"workout-{week_start.isoformat()}"
    days: list[WorkoutDayPlan] = []
    split = _recommended_split(rows, body_metrics, monthly_rows) if rows or body_metrics or monthly_rows else _TARGET_SPLIT
    exercise_source_rows = [*monthly_rows, *rows]
    for offset, body_part in enumerate(split):
        day = week_start + timedelta(days=offset)
        rest = body_part == "휴식"
        start_time = None if rest else (config.default_weekend_time if day.weekday() >= 5 else config.default_weekday_time)
        limit = _exercise_limit(body_part, exercise_source_rows, body_metrics)
        reason = _day_reason(body_part, rows, body_metrics, monthly_rows, rest, limit)
        duration_minutes = AIRSOFT_DURATION_MINUTES if body_part == AIRSOFT_BODY_PART else config.duration_minutes
        if rest and offset > 0 and split[offset - 1] == AIRSOFT_BODY_PART:
            reason = "에어소프트 다음날이라 하체 고강도 운동을 피하고 휴식 또는 가벼운 상체/스트레칭을 권장합니다."
        days.append(
            WorkoutDayPlan(
                day=day,
                weekday=_WEEKDAYS_KO[day.weekday()],
                body_part=body_part,
                exercises=() if rest else _pick_exercises(exercise_source_rows, body_part, limit=limit),
                start_time=start_time,
                duration_minutes=duration_minutes,
                rest=rest,
                recommendation_reason=reason,
            )
        )
    trends = _metric_trends(body_metrics)
    return WeeklyWorkoutDraft(
        token=token,
        plan_id=plan_id,
        week_start=week_start,
        week_end=week_end,
        days=tuple(days),
        source_summary={
            "rows": len(rows),
            "monthly_rows": len(monthly_rows),
            "body_metric_rows": len(body_metrics),
            "available_rows": sum(1 for row in rows if _row_is_available(row)),
            "body_metric_trends": trends,
        },
    )


def _weekday_index(text: str) -> int | None:
    for label, idx in sorted(_WEEKDAY_ALIASES.items(), key=lambda item: len(item[0]), reverse=True):
        if label in text:
            return idx
    return None



def _parse_time_request(text: str) -> str | None:
    match = re.search(
        r"(?:(\uc624\uc804|\uc624\ud6c4)\s*)?(\d{1,2})(?::(\d{2})|\s*\uc2dc(?:\s*(\d{1,2})\s*\ubd84)?)",
        text,
    )
    if not match:
        return None
    meridiem = match.group(1)
    hour = int(match.group(2))
    minute = int(match.group(3) or match.group(4) or 0)
    if minute >= 60:
        return None
    if meridiem == "\uc624\ud6c4" and hour < 12:
        hour += 12
    elif meridiem == "\uc624\uc804" and hour == 12:
        hour = 0
    if hour > 23:
        return None
    return f"{hour:02d}:{minute:02d}"

def revise_weekly_draft(draft: WeeklyWorkoutDraft, request_text: str) -> tuple[WeeklyWorkoutDraft, str] | None:
    """Apply simple deterministic Discord revision requests to a pending draft."""

    text = request_text.strip()
    days = list(draft.days)

    requested_time = _parse_time_request(text)
    if (
        requested_time
        and re.search(r"\ubaa8\ub4e0|\uc804\uccb4|\uc804\ubd80", text)
        and re.search(r"\uc77c\uc815|\uc6b4\ub3d9|\uc2dc\uac04", text)
        and re.search(r"\ubcc0\uacbd|\ub9de\ucdb0|\ubc14\uafd4|\uc870\uc815", text)
    ):
        changed = False
        for idx, day in enumerate(days):
            if not day.rest:
                days[idx] = replace(day, start_time=requested_time)
                changed = True
        if changed:
            return replace(draft, days=tuple(days)), f"\ubaa8\ub4e0 \uc6b4\ub3d9 \uc2dc\uac04\uc744 {requested_time}\ub85c \ubcc0\uacbd\ud588\uc2b5\ub2c8\ub2e4."

    requested_days = []
    weekday_pattern = (
        r"\uc6d4\uc694\uc77c|\ud654\uc694\uc77c|\uc218\uc694\uc77c|\ubaa9\uc694\uc77c|\uae08\uc694\uc77c|\ud1a0\uc694\uc77c|\uc77c\uc694\uc77c|"
        r"(?<![\uac00-\ud7a3])[\uc6d4\ud654\uc218\ubaa9\uae08\ud1a0\uc77c](?![\uac00-\ud7a3])"
    )
    for match in re.finditer(weekday_pattern, text):
        idx = _weekday_index(match.group(0))
        if idx is not None and idx not in requested_days:
            requested_days.append(idx)
    if len(requested_days) >= 2 and re.search(r"\uc6b4\ub3d9|\ub8e8\ud2f4", text) and re.search(r"\uc0dd\uac01|\uc608\uc815|\ud560|\ud558\uaca0\ub2e4|\uc774\ub807\uac8c|[0-9]+\uc77c", text):
        source_days = [day for day in days if not day.rest]
        if source_days:
            for idx, day in enumerate(days):
                days[idx] = replace(day, body_part="휴식", exercises=(), start_time=None, rest=True, recommendation_reason="사용자 요청에 따라 휴식일로 변경했습니다.")
            for pos, idx in enumerate(requested_days):
                source = source_days[min(pos, len(source_days) - 1)]
                target = days[idx]
                default_time = "18:00"
                days[idx] = replace(
                    source,
                    day=target.day,
                    weekday=target.weekday,
                    start_time=target.start_time or source.start_time or default_time,
                    rest=False,
                )
            labels = ", ".join(days[idx].weekday for idx in requested_days)
            return replace(draft, days=tuple(days)), f"운동 요일을 {labels} 중심으로 변경했습니다."

    time_match = re.search(r"(월요일|화요일|수요일|목요일|금요일|토요일|일요일|[월화수목금토일])\s*(\d{1,2}:\d{2})", text)
    if time_match and re.search(r"변경|이동|으로|로", text):
        idx = _weekday_index(time_match.group(1))
        if idx is not None and not days[idx].rest:
            days[idx] = replace(days[idx], start_time=time_match.group(2))
            return replace(draft, days=tuple(days)), f"{days[idx].weekday} 시간을 {time_match.group(2)}로 변경했습니다."

    exclude_match = re.search(r"(월요일|화요일|수요일|목요일|금요일|토요일|일요일|[월화수목금토일]).*(운동\s*)?(제외|삭제|휴식)", text)
    if exclude_match:
        idx = _weekday_index(exclude_match.group(1))
        if idx is not None:
            days[idx] = replace(days[idx], start_time=None, rest=True, recommendation_reason="사용자 요청에 따라 휴식일로 변경했습니다.")
            return replace(draft, days=tuple(days)), f"{days[idx].weekday}을 휴식일로 변경했습니다."

    move_match = re.search(r"(.+?)(?:은|는)?\s*(월요일|화요일|수요일|목요일|금요일|토요일|일요일|[월화수목금토일])(?:로|으로)\s*이동", text)
    if move_match:
        raw_target = move_match.group(1).strip()
        target_idx = _weekday_index(move_match.group(2))
        if target_idx is not None:
            source_idx = None
            for idx, day in enumerate(days):
                if raw_target and raw_target in day.body_part:
                    source_idx = idx
                    break
            if source_idx is not None and source_idx == target_idx:
                return replace(draft, days=tuple(days)), f"{days[source_idx].body_part} 운동은 이미 {days[target_idx].weekday}에 배치되어 있습니다."
            if source_idx is not None:
                source = days[source_idx]
                target = days[target_idx]
                source_time = source.start_time
                target_time = target.start_time
                days[target_idx] = replace(
                    source,
                    day=target.day,
                    weekday=target.weekday,
                    start_time=target_time or source_time,
                    rest=False,
                )
                days[source_idx] = replace(
                    target,
                    day=source.day,
                    weekday=source.weekday,
                    start_time=source_time if not target.rest else None,
                )
                return replace(draft, days=tuple(days)), f"{source.body_part} 운동을 {target.weekday}로 이동했습니다."

    return None


def render_discord_draft(draft: WeeklyWorkoutDraft) -> str:
    lines = [
        "[다음 주 운동 루틴 초안]",
        f"기간: {draft.week_start.isoformat()} ~ {draft.week_end.isoformat()}",
        "",
    ]
    for day in draft.days:
        if day.rest:
            lines.append(f"{day.weekday} - 휴식")
            if day.recommendation_reason:
                lines.append(f"  근거: {day.recommendation_reason}")
            lines.append("")
            continue
        lines.append(f"{day.weekday} {day.start_time} - {day.body_part} (예상 {day.duration_minutes}분)")
        if day.recommendation_reason:
            lines.append(f"  근거: {day.recommendation_reason}")
        if not day.exercises:
            lines.append("- 스프레드시트 기록 부족: 직접 운동명을 지정해 주세요.")
        for exercise in day.exercises:
            weight = f"{exercise.weight} " if exercise.weight else ""
            lines.append(format_workout_exercise(exercise))
            if exercise.memo:
                lines.append(f"  메모: {exercise.memo}")
        lines.append("")
    lines.extend(
        [
            "확정/거절:",
            f"- /workout confirm {draft.token}",
            f"- /workout deny {draft.token}",
            "",
            "수정 요청 예시:",
            '- "월요일 18:00으로 변경"',
            '- "수요일 운동 제외"',
            '- "하체는 금요일로 이동"',
            "",
            "캘린더 등록은 위 confirm 명령으로 확정된 뒤에만 실행됩니다.",
        ]
    )
    return "\n".join(lines)


def draft_to_plan(draft: WeeklyWorkoutDraft, timezone_name: str = WORKOUT_DEFAULT_TIMEZONE) -> WorkoutPlan:
    events: list[WorkoutEvent] = []
    for day in draft.days:
        if day.rest or not day.start_time:
            continue
        start = datetime.combine(day.day, time.fromisoformat(day.start_time))
        end = start + timedelta(minutes=day.duration_minutes)
        description = "\n".join(
            format_workout_exercise(ex)
            for ex in day.exercises
        )
        events.append(
            WorkoutEvent(
                summary=f"운동 - {day.body_part}",
                start=start.isoformat(timespec="seconds"),
                end=end.isoformat(timespec="seconds"),
                timezone=timezone_name,
                description=description,
                identity_key=f"{draft.plan_id}-{day.day.isoformat()}-{day.body_part}",
            )
        )
    return WorkoutPlan(token=draft.token, events=tuple(events), plan_id=draft.plan_id, metadata=dict(draft.source_summary))


class WeeklyWorkoutStateStore:
    """JSON state for draft idempotency and calendar event tracking."""

    def __init__(self, path: str | Path):
        self.path = Path(path).expanduser()

    def load(self) -> dict[str, Any]:
        if not self.path.exists():
            return {"weeks": {}}
        with self.path.open("r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            raise ValueError("workout state must contain a JSON object")
        data.setdefault("weeks", {})
        return data

    def save(self, data: Mapping[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.path.parent, 0o700)
        except PermissionError:
            pass
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        with tmp.open("w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2, sort_keys=True)
        os.chmod(tmp, 0o600)
        tmp.replace(self.path)
        os.chmod(self.path, 0o600)

    def get_week(self, week_start: date | str) -> dict[str, Any] | None:
        key = week_start if isinstance(week_start, str) else week_start.isoformat()
        return self.load().get("weeks", {}).get(key)

    def upsert_draft(
        self,
        draft: WeeklyWorkoutDraft,
        message_id: str | None = None,
        thread_id: str | None = None,
        guild_id: str | None = None,
        channel_id: str | None = None,
    ) -> dict[str, Any]:
        data = self.load()
        weeks = data.setdefault("weeks", {})
        key = draft.week_start.isoformat()
        existing = weeks.get(key, {})
        status = existing.get("status") or ("waiting_confirmation" if message_id or thread_id else "draft_created")
        existing.update(
            {
                "week_start": key,
                "week_end": draft.week_end.isoformat(),
                "plan_id": draft.plan_id,
                "token": draft.token,
                "status": status,
                "discord_guild_id": guild_id or existing.get("discord_guild_id"),
                "discord_channel_id": channel_id or existing.get("discord_channel_id"),
                "discord_message_id": message_id or existing.get("discord_message_id"),
                "discord_thread_id": thread_id or existing.get("discord_thread_id"),
                "draft": draft_to_json(draft),
                "last_run_at": datetime.utcnow().isoformat(timespec="seconds") + "Z",
            }
        )
        weeks[key] = existing
        self.save(data)
        return existing

    def replace_draft(self, token: str, draft: WeeklyWorkoutDraft, message_id: str | None = None) -> dict[str, Any]:
        data = self.load()
        for week in data.get("weeks", {}).values():
            if week.get("token") == token:
                week["draft"] = draft_to_json(draft)
                week["plan_id"] = draft.plan_id
                week["week_start"] = draft.week_start.isoformat()
                week["week_end"] = draft.week_end.isoformat()
                week["status"] = "draft_updated"
                if message_id:
                    week["discord_message_id"] = message_id
                week["revised_at"] = datetime.utcnow().isoformat(timespec="seconds") + "Z"
                self.save(data)
                return week
        raise KeyError("No workout draft found for confirmation token")

    def mark_confirmed(self, token: str) -> dict[str, Any]:
        data = self.load()
        for week in data.get("weeks", {}).values():
            if week.get("token") == token:
                week["status"] = "confirmed"
                week["confirmed_at"] = datetime.utcnow().isoformat(timespec="seconds") + "Z"
                self.save(data)
                return week
        raise KeyError("No workout draft found for confirmation token")

    def save_calendar_results(self, token: str, results: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
        data = self.load()
        for week in data.get("weeks", {}).values():
            if week.get("token") == token:
                week["calendar_event_ids"] = [r.get("id") for r in results if r.get("id")]
                week["status"] = "calendar_registered"
                week["calendar_applied_at"] = datetime.utcnow().isoformat(timespec="seconds") + "Z"
                self.save(data)
                return week
        raise KeyError("No workout draft found for confirmation token")

    def latest_pending_week(self) -> dict[str, Any] | None:
        candidates = [
            week for week in self.load().get("weeks", {}).values()
            if week.get("status", "waiting_confirmation") in {"pending", "draft_created", "draft_posted", "draft_updated", "waiting_confirmation"} and week.get("token")
        ]
        if not candidates:
            return None
        return sorted(candidates, key=lambda week: str(week.get("week_start", "")), reverse=True)[0]

    def mark_denied(self, token: str) -> dict[str, Any]:
        data = self.load()
        for week in data.get("weeks", {}).values():
            if week.get("token") == token:
                week["status"] = "denied"
                week["denied_at"] = datetime.utcnow().isoformat(timespec="seconds") + "Z"
                self.save(data)
                return week
        raise KeyError("No workout draft found for confirmation token")


class WorkoutSheetAppendStateStore:
    """JSON state for the latest manual workout sheet append."""

    def __init__(self, path: str | Path):
        self.path = Path(path).expanduser()

    def load(self) -> dict[str, Any]:
        if not self.path.exists():
            return {}
        with self.path.open("r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            raise ValueError("workout append state must contain a JSON object")
        return data

    def save(self, data: Mapping[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.path.parent, 0o700)
        except PermissionError:
            pass
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        with tmp.open("w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2, sort_keys=True)
        os.chmod(tmp, 0o600)
        tmp.replace(self.path)
        os.chmod(self.path, 0o600)

    def record_append(self, result: SheetAppendResult) -> None:
        self.save(
            {
                "last_append": {
                    "kind": result.kind,
                    "spreadsheet_id": result.spreadsheet_id,
                    "range": result.updated_range,
                    "row_count": result.row_count,
                    "created_at": datetime.utcnow().isoformat(timespec="seconds") + "Z",
                    "undone": False,
                }
            }
        )

    def mark_undone(self) -> None:
        data = self.load()
        last = data.get("last_append")
        if isinstance(last, dict):
            last["undone"] = True
            last["undone_at"] = datetime.utcnow().isoformat(timespec="seconds") + "Z"
            self.save(data)


def clear_last_sheet_append(
    sheets_service: Any,
    store: WorkoutSheetAppendStateStore,
    expected_kind: str | None = None,
) -> dict[str, Any]:
    last = store.load().get("last_append")
    if not isinstance(last, dict):
        raise ValueError("되돌릴 최근 시트 추가 기록이 없습니다")
    if last.get("undone"):
        raise ValueError("최근 시트 추가 기록은 이미 되돌렸습니다")
    if expected_kind and last.get("kind") != expected_kind:
        raise ValueError(f"최근 추가 기록 종류가 {expected_kind}가 아닙니다")
    spreadsheet_id = str(last.get("spreadsheet_id") or "")
    updated_range = str(last.get("range") or "")
    if not spreadsheet_id or not updated_range:
        raise ValueError("최근 시트 추가 기록에 range 정보가 없습니다")
    result = sheets_service.spreadsheets().values().clear(spreadsheetId=spreadsheet_id, range=updated_range, body={}).execute()
    store.mark_undone()
    return result


def draft_to_json(draft: WeeklyWorkoutDraft) -> dict[str, Any]:
    return {
        "token": draft.token,
        "plan_id": draft.plan_id,
        "week_start": draft.week_start.isoformat(),
        "week_end": draft.week_end.isoformat(),
        "source_summary": dict(draft.source_summary),
        "days": [
            {
                "day": day.day.isoformat(),
                "weekday": day.weekday,
                "body_part": day.body_part,
                "start_time": day.start_time,
                "duration_minutes": day.duration_minutes,
                "rest": day.rest,
                "recommendation_reason": day.recommendation_reason,
                "exercises": [asdict(ex) for ex in day.exercises],
            }
            for day in draft.days
        ],
    }


def draft_from_json(data: Mapping[str, Any]) -> WeeklyWorkoutDraft:
    days = []
    for raw_day in data.get("days", []):
        days.append(
            WorkoutDayPlan(
                day=date.fromisoformat(raw_day["day"]),
                weekday=raw_day["weekday"],
                body_part=raw_day["body_part"],
                start_time=raw_day.get("start_time"),
                duration_minutes=int(raw_day.get("duration_minutes", 60)),
                rest=bool(raw_day.get("rest")),
                recommendation_reason=str(raw_day.get("recommendation_reason") or ""),
                exercises=tuple(WorkoutExercise(**ex) for ex in raw_day.get("exercises", [])),
            )
        )
    return WeeklyWorkoutDraft(
        token=str(data["token"]),
        plan_id=str(data["plan_id"]),
        week_start=date.fromisoformat(str(data["week_start"])),
        week_end=date.fromisoformat(str(data["week_end"])),
        days=tuple(days),
        source_summary=dict(data.get("source_summary") or {}),
    )


def post_discord_message(channel_id: str, content: str, bot_token: str | None = None) -> dict[str, Any]:
    token = bot_token or os.getenv("DISCORD_BOT_TOKEN") or os.getenv("DISCORD_TOKEN")
    if not token:
        raise RuntimeError("DISCORD_BOT_TOKEN is required to post workout drafts")
    payload = json.dumps({"content": content, "allowed_mentions": {"parse": []}}).encode("utf-8")
    req = Request(
        f"https://discord.com/api/v10/channels/{channel_id}/messages",
        data=payload,
        headers={
            "Authorization": f"Bot {token}",
            "Content-Type": "application/json",
            "User-Agent": "HermesWorkoutAutomation/1.0",
        },
        method="POST",
    )
    with urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode("utf-8"))


def create_discord_thread(
    channel_id: str,
    message_id: str,
    name: str,
    bot_token: str | None = None,
    auto_archive_duration: int = 1440,
) -> dict[str, Any]:
    token = bot_token or os.getenv("DISCORD_BOT_TOKEN") or os.getenv("DISCORD_TOKEN")
    if not token:
        raise RuntimeError("DISCORD_BOT_TOKEN is required to create workout threads")
    payload = json.dumps(
        {
            "name": name[:100],
            "auto_archive_duration": auto_archive_duration,
        }
    ).encode("utf-8")
    req = Request(
        f"https://discord.com/api/v10/channels/{channel_id}/messages/{message_id}/threads",
        data=payload,
        headers={
            "Authorization": f"Bot {token}",
            "Content-Type": "application/json",
            "User-Agent": "HermesWorkoutAutomation/1.0",
        },
        method="POST",
    )
    with urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode("utf-8"))


def post_weekly_draft_to_discord(
    channel_id: str,
    draft: WeeklyWorkoutDraft,
    existing_thread_id: str | None = None,
) -> dict[str, str]:
    """Post a workout draft and ensure follow-up discussion happens in a thread.

    If a thread id is already stored for the week, the updated draft is posted
    there. Otherwise the function posts the starter message in the configured
    channel and creates a Discord thread from that message.
    """

    message = render_discord_draft(draft)
    if existing_thread_id:
        posted = post_discord_message(existing_thread_id, message)
        return {
            "message_id": str(posted.get("id") or ""),
            "thread_id": str(existing_thread_id),
            "reused_thread": "true",
        }

    posted = post_discord_message(channel_id, message)
    message_id = str(posted.get("id") or "")
    thread_name = f"운동 루틴 확정 {draft.week_start.isoformat()} 주차"
    thread = create_discord_thread(channel_id, message_id, thread_name)
    thread_id = str(thread.get("id") or "")
    if not thread_id:
        raise RuntimeError("Discord thread creation returned no thread id")
    return {
        "message_id": message_id,
        "thread_id": thread_id,
        "reused_thread": "false",
    }


def build_google_service(api_name: str, version: str, scopes: Sequence[str]) -> Any:
    try:
        from google.oauth2.credentials import Credentials
        from googleapiclient.discovery import build
    except Exception as exc:
        raise RuntimeError(
            "Google Python client libraries are required. Run the google-workspace skill setup first."
        ) from exc

    token_path = Path(os.getenv("GOOGLE_WORKSPACE_TOKEN_PATH") or get_hermes_home() / "google_workspace_token.json")
    if not token_path.exists():
        raise RuntimeError(f"Google token not found: {token_path}")
    creds = Credentials.from_authorized_user_file(str(token_path))
    return build(api_name, version, credentials=creds, cache_discovery=False)


def _quote_sheet_title(title: str) -> str:
    return "'" + title.replace("'", "''") + "'"


def resolve_gid_to_range(
    sheets_service: Any,
    spreadsheet_id: str,
    gid: str | int,
    default_columns: str = "A:Z",
) -> str:
    """Resolve a Google Sheets gid to a quoted A1 range; fail closed if absent."""

    metadata = sheets_service.spreadsheets().get(spreadsheetId=spreadsheet_id).execute()
    wanted = str(gid)
    for sheet in metadata.get("sheets", []):
        props = sheet.get("properties", {})
        if str(props.get("sheetId")) == wanted:
            title = props.get("title")
            if not title:
                raise SheetGidResolutionError(f"Sheet with gid {wanted} has no title")
            return f"{_quote_sheet_title(str(title))}!{default_columns}"
    raise SheetGidResolutionError(f"Could not resolve gid {wanted} in spreadsheet {spreadsheet_id}")


def _canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def canonical_event_hash(event: WorkoutEvent, plan_id: str | None = None) -> str:
    return hashlib.sha256(_canonical_json({"event": asdict(event), "plan_id": plan_id}).encode("utf-8")).hexdigest()


def _stable_event_identity(event: WorkoutEvent, plan_id: str | None = None) -> dict[str, Any]:
    if event.identity_key is not None:
        return {"plan_id": plan_id, "identity_key": event.identity_key}
    return {
        "plan_id": plan_id,
        "start": event.start,
        "end": event.end,
        "summary": event.summary,
        "timezone": event.timezone,
    }


def deterministic_event_id(event: WorkoutEvent, plan_id: str | None = None) -> str:
    identity_hash = hashlib.sha256(_canonical_json(_stable_event_identity(event, plan_id)).encode("utf-8")).hexdigest()
    return "hermesfit" + identity_hash[:32]


def _status_from_error(exc: Exception) -> int | None:
    resp = getattr(exc, "resp", None)
    status = getattr(resp, "status", None)
    if status is None:
        status = getattr(exc, "status_code", None)
    if status is None:
        status = getattr(exc, "status", None)
    try:
        return int(status) if status is not None else None
    except (TypeError, ValueError):
        return None


def _is_not_found_error(exc: Exception) -> bool:
    """Return true only for explicit HTTP/API 404 errors."""

    return _status_from_error(exc) == 404


class CalendarUpserter:
    """Idempotent calendar writer with Hermes marker/spec-hash conflict checks."""

    marker = _HERMES_WORKOUT_MARKER

    def canonical_event_hash(self, event: WorkoutEvent, plan_id: str | None = None) -> str:
        return canonical_event_hash(event, plan_id)

    def deterministic_event_id(self, event: WorkoutEvent, plan_id: str | None = None) -> str:
        return deterministic_event_id(event, plan_id)

    def build_calendar_payload(self, event: WorkoutEvent, plan_id: str | None = None) -> dict[str, Any]:
        spec_hash = self.canonical_event_hash(event, plan_id)
        event_id = self.deterministic_event_id(event, plan_id)
        payload: dict[str, Any] = {
            "id": event_id,
            "summary": event.summary,
            "description": event.description,
            "start": {"dateTime": event.start, "timeZone": event.timezone},
            "end": {"dateTime": event.end, "timeZone": event.timezone},
            "extendedProperties": {
                "private": {
                    "hermes_marker": self.marker,
                    "spec_hash": spec_hash,
                }
            },
        }
        if event.location:
            payload["location"] = event.location
        if plan_id:
            payload["extendedProperties"]["private"]["plan_id"] = plan_id
        return payload

    def upsert_event(self, service: Any, calendar_id: str, event: WorkoutEvent, plan_id: str | None = None) -> dict[str, Any]:
        body = self.build_calendar_payload(event, plan_id)
        event_id = body["id"]
        events = service.events()
        try:
            existing = events.get(calendarId=calendar_id, eventId=event_id).execute()
        except Exception as exc:
            if not _is_not_found_error(exc):
                raise
            return events.insert(calendarId=calendar_id, body=body).execute()

        private = ((existing or {}).get("extendedProperties") or {}).get("private") or {}
        if private.get("hermes_marker") != self.marker:
            raise CalendarConflictError(f"Calendar event id {event_id} exists without Hermes workout marker")
        if private.get("spec_hash") == body["extendedProperties"]["private"]["spec_hash"]:
            return existing
        return events.update(calendarId=calendar_id, eventId=event_id, body=body).execute()


def assert_can_apply_calendar(pending: PendingWorkoutConfirmation) -> None:
    if pending.status != "confirmed":
        raise PermissionError("Calendar writes require explicit confirmation for workout automation")


def apply_confirmed_plan(
    service: Any,
    calendar_id: str,
    pending: PendingWorkoutConfirmation,
    plan: WorkoutPlan,
    upserter: CalendarUpserter | None = None,
) -> list[dict[str, Any]]:
    """Apply a workout plan only after explicit token confirmation."""

    if pending.token != plan.token:
        raise PermissionError("Pending confirmation token does not match workout plan token")
    assert_can_apply_calendar(pending)
    writer = upserter or CalendarUpserter()
    plan_id = plan.plan_id or pending.plan_id
    return [writer.upsert_event(service, calendar_id, event, plan_id=plan_id) for event in plan.events]
