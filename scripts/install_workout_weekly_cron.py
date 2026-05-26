#!/usr/bin/env python3
"""Install the weekly workout draft as a Hermes no-agent cron job."""

from __future__ import annotations

import argparse
import shutil
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from cron.jobs import create_job, list_jobs
from hermes_constants import get_hermes_home


JOB_NAME = "weekly workout routine draft"
SCRIPT_NAME = "workout_weekly_job.py"


def _install_script() -> Path:
    source = REPO_ROOT / "scripts" / SCRIPT_NAME
    target_dir = get_hermes_home() / "scripts"
    target_dir.mkdir(parents=True, exist_ok=True)
    target = target_dir / SCRIPT_NAME
    shutil.copy2(source, target)
    target.chmod(0o700)

    runtime_cron_dir = target_dir / "workout_runtime" / "cron"
    runtime_cron_dir.mkdir(parents=True, exist_ok=True)
    (runtime_cron_dir / "__init__.py").write_text("", encoding="utf-8")
    shutil.copy2(REPO_ROOT / "cron" / "workout.py", runtime_cron_dir / "workout.py")
    return target


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Install weekly workout Hermes cron job.")
    parser.add_argument("--schedule", default="0 18 * * 0", help="Cron expression in Hermes timezone.")
    parser.add_argument("--force", action="store_true", help="Create another job even if one with this name exists.")
    parser.add_argument("--dry-run", action="store_true", help="Show what would be installed without writing.")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    existing = [job for job in list_jobs(include_disabled=True) if job.get("name") == JOB_NAME]
    if not args.dry_run:
        target = _install_script()
    if existing and not args.force:
        if not args.dry_run:
            print(f"Updated {target}")
        print(f"Workout cron job already exists: {existing[0]['id']}")
        return 0

    if args.dry_run:
        print(f"Would copy scripts/{SCRIPT_NAME} to {get_hermes_home() / 'scripts' / SCRIPT_NAME}")
        print(f"Would create no-agent cron job '{JOB_NAME}' with schedule {args.schedule!r}")
        return 0

    job = create_job(
        prompt="Generate and post the weekly workout draft.",
        schedule=args.schedule,
        name=JOB_NAME,
        deliver="local",
        script=SCRIPT_NAME,
        no_agent=True,
    )
    print(f"Installed {target}")
    print(f"Created cron job {job['id']} with schedule {job['schedule_display']}")
    print("Set Hermes timezone to Asia/Seoul via config.yaml timezone or HERMES_TIMEZONE for Sunday 18:00 KST.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
