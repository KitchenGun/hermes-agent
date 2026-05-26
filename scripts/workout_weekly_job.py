#!/usr/bin/env python3
"""Weekly workout draft cron entry point."""

from __future__ import annotations

import argparse
import json
import sys
from datetime import date
from pathlib import Path
from typing import Any

SCRIPT_PATH = Path(__file__).resolve()
RUNTIME_ROOT = SCRIPT_PATH.parent / "workout_runtime"
REPO_ROOT = SCRIPT_PATH.parents[1]
for import_root in (RUNTIME_ROOT, REPO_ROOT):
    if import_root.exists() and str(import_root) not in sys.path:
        sys.path.insert(0, str(import_root))

from cron.workout import (
    PendingWorkoutConfirmation,
    WeeklyWorkoutStateStore,
    append_weekly_draft_rows,
    apply_confirmed_plan,
    build_google_service,
    draft_from_json,
    draft_to_plan,
    generate_weekly_draft,
    get_workout_config,
    load_csv_rows,
    load_google_workout_context,
    next_week_range,
    parse_workout_decision,
    post_weekly_draft_to_discord,
    render_discord_draft,
)
from hermes_constants import get_hermes_home
from hermes_cli.env_loader import load_hermes_dotenv


def _default_state_path() -> Path:
    return get_hermes_home() / "cron" / "workout_weekly_state.json"


def _load_rows(config):
    if config.csv_path:
        return load_csv_rows(config.csv_path, config.column_map), [], []
    sheets = build_google_service("sheets", "v4", ["https://www.googleapis.com/auth/spreadsheets.readonly"])
    return load_google_workout_context(sheets, config)


def _print_json(value: Any) -> None:
    print(json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True))


def cmd_draft(args: argparse.Namespace) -> int:
    config = get_workout_config()
    store = WeeklyWorkoutStateStore(args.state or _default_state_path())
    today = date.fromisoformat(args.today) if args.today else None
    week_start, _ = next_week_range(today)
    existing = store.get_week(week_start)
    existing_thread_id = str((existing or {}).get("discord_thread_id") or "")
    if existing and existing_thread_id and not args.force:
        print(f"Workout draft thread already exists for {week_start.isoformat()}: {existing_thread_id}")
        return 0

    rows, body_metrics, monthly_rows = _load_rows(config)
    draft = generate_weekly_draft(rows, body_metrics=body_metrics, monthly_rows=monthly_rows, config=config, today=today)
    message = render_discord_draft(draft)
    message_id = None
    thread_id = None
    if args.dry_run:
        print(message)
        if args.json:
            _print_json(
                {
                    "dry_run": True,
                    "week_start": draft.week_start.isoformat(),
                    "week_end": draft.week_end.isoformat(),
                    "existing_state": existing,
                }
            )
        return 0
    else:
        if config.draft_spreadsheet_url:
            sheets = build_google_service("sheets", "v4", ["https://www.googleapis.com/auth/spreadsheets"])
            appended = append_weekly_draft_rows(sheets, config, draft)
            if appended:
                print(f"Appended workout draft rows to Google Sheets: {appended.get('updates', {}).get('updatedRange', '')}")
        channel_id = args.channel_id or config.discord_channel_id
        if not channel_id:
            raise RuntimeError("WORKOUT_DISCORD_CHANNEL_ID is required unless --dry-run is used")
        posted = post_weekly_draft_to_discord(channel_id, draft, existing_thread_id=existing_thread_id or None)
        message_id = posted["message_id"]
        thread_id = posted["thread_id"]
        print(f"Posted workout draft to Discord channel {channel_id}: {message_id}; thread: {thread_id}")
    state = store.upsert_draft(
        draft,
        message_id=message_id,
        thread_id=thread_id,
        guild_id=config.discord_guild_id,
        channel_id=channel_id if not args.dry_run else config.discord_channel_id,
    )
    if args.json:
        _print_json(state)
    return 0


def cmd_message(args: argparse.Namespace) -> int:
    decision = parse_workout_decision(args.text)
    if decision is None:
        print("No workout confirmation/denial command found.")
        return 2
    store = WeeklyWorkoutStateStore(args.state or _default_state_path())
    token = decision.token
    if token is None:
        pending = store.latest_pending_week()
        if pending is None:
            raise KeyError("No pending workout draft found")
        token = str(pending["token"])
    if decision.action == "deny":
        store.mark_denied(token)
        print("Workout draft denied.")
        return 0
    week = store.mark_confirmed(token)
    print(f"Workout draft confirmed: {week.get('week_start')} ({week.get('plan_id')})")
    return 0


def cmd_apply(args: argparse.Namespace) -> int:
    config = get_workout_config()
    calendar_id = args.calendar_id or config.calendar_id or "primary"
    store = WeeklyWorkoutStateStore(args.state or _default_state_path())
    data = store.load()
    selected = None
    for week in data.get("weeks", {}).values():
        if week.get("token") == args.token:
            selected = week
            break
    if selected is None:
        raise KeyError("No workout draft found for token")
    if selected.get("calendar_event_ids") and not args.force:
        print("Calendar events already applied for this workout draft.")
        return 0
    draft = draft_from_json(selected["draft"])
    plan = draft_to_plan(draft, timezone_name=config.timezone)
    pending = PendingWorkoutConfirmation(token=args.token, status=str(selected.get("status", "pending")), plan_id=plan.plan_id)
    if args.dry_run:
        _print_json({"calendar_id": calendar_id, "events": [event.__dict__ for event in plan.events]})
        return 0
    service = build_google_service("calendar", "v3", ["https://www.googleapis.com/auth/calendar"])
    results = apply_confirmed_plan(service, calendar_id, pending, plan)
    store.save_calendar_results(args.token, results)
    print(f"Applied {len(results)} workout event(s) to Google Calendar {calendar_id}.")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Generate and apply weekly workout routines.")
    parser.add_argument("--state", type=Path, help="Override workout state JSON path.")
    parser.set_defaults(func=cmd_draft, dry_run=False, force=False, json=False, today=None, channel_id=None)
    sub = parser.add_subparsers(dest="command")

    draft = sub.add_parser("draft", help="Generate and optionally post next week's draft.")
    draft.add_argument("--dry-run", action="store_true", help="Print the Discord draft without posting.")
    draft.add_argument("--force", action="store_true", help="Regenerate even if this week was already posted.")
    draft.add_argument("--json", action="store_true", help="Print saved state as JSON.")
    draft.add_argument("--today", help="Test date in YYYY-MM-DD form.")
    draft.add_argument("--channel-id", help="Discord channel ID override.")
    draft.set_defaults(func=cmd_draft)

    message = sub.add_parser("message", help="Parse a Discord workout command and update state.")
    message.add_argument("text", help="Message text, e.g. '/workout confirm <token>'.")
    message.set_defaults(func=cmd_message)

    apply = sub.add_parser("apply", help="Apply a confirmed draft to Google Calendar.")
    apply.add_argument("token", help="Confirmation token from the draft.")
    apply.add_argument("--calendar-id", help="Calendar ID override; defaults to WORKOUT_CALENDAR_ID or primary.")
    apply.add_argument("--dry-run", action="store_true", help="Show events without writing to Calendar.")
    apply.add_argument("--force", action="store_true", help="Re-apply even if state has calendar IDs.")
    apply.set_defaults(func=cmd_apply)
    return parser


def main(argv: list[str] | None = None) -> int:
    load_hermes_dotenv(hermes_home=get_hermes_home(), project_env=REPO_ROOT / ".env")
    if argv is None:
        argv = sys.argv[1:]
    if not argv:
        argv = ["draft"]
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except Exception as exc:
        print(f"workout_weekly_job failed: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
