"""Weekly public profile update draft pipeline.

This module deliberately stops at draft/review/manual-posting artifacts.
Automatic publishing is a later integration and must be gated separately.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence
from urllib.request import Request, urlopen

from hermes_constants import get_hermes_home


PROFILE_UPDATE_JOB_ID = "weekly_profile_update"
PROFILE_UPDATE_DEFAULT_CHANNEL_ID = "1504020211194662994"
PROFILE_UPDATE_STATE = "00_state.yaml"
PROFILE_UPDATE_DIRS = (
    "profile-update",
    "github-summary",
    "posts",
    "assets",
    "publishing",
    "checklists",
)

_SENSITIVE_RE = re.compile(
    r"(api[_-]?key|token|secret|password|passwd|cookie|oauth|refresh[_-]?token|"
    r"bearer|ssh-rsa|private[_-]?key|\b\d{1,3}(?:\.\d{1,3}){3}\b)",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class ProfileUpdateConfig:
    control_channel_id: str = PROFILE_UPDATE_DEFAULT_CHANNEL_ID
    discord_allowed_user_ids: tuple[str, ...] = ()
    output_dir: Path = field(
        default_factory=lambda: get_hermes_home() / "weekly-profile-update"
    )
    wiki_ssh_host: str = "hermes-pc-wsl"
    wiki_path: str = "/mnt/e/Wiki"
    github_username: str = ""
    github_repos: tuple[str, ...] = ()
    github_window_days: int = 7
    repo_scope: str = "public"
    schedule: str = "weekly"
    schedule_day: str = ""
    schedule_time: str = ""
    public_ban_keywords: tuple[str, ...] = ()


def get_profile_update_config(
    env: Mapping[str, str] | None = None,
) -> ProfileUpdateConfig:
    cfg: Mapping[str, Any] = {}
    if env is None:
        try:
            from hermes_cli.config import load_config

            loaded = load_config()
            raw = (
                loaded.get("weekly_profile_update", {})
                if isinstance(loaded, dict)
                else {}
            )
            if isinstance(raw, Mapping):
                cfg = raw
        except Exception:
            cfg = {}
        env = os.environ

    def value(key: str, env_name: str, default: Any = "") -> Any:
        raw = env.get(env_name)
        if raw not in (None, ""):
            return raw
        return cfg.get(key, default)

    def list_value(key: str, env_name: str) -> tuple[str, ...]:
        raw = env.get(env_name)
        if raw:
            return tuple(part.strip() for part in raw.split(",") if part.strip())
        configured = cfg.get(key, ())
        if isinstance(configured, str):
            return tuple(part.strip() for part in configured.split(",") if part.strip())
        if isinstance(configured, Sequence):
            return tuple(str(part).strip() for part in configured if str(part).strip())
        return ()

    output_dir = Path(
        str(value("output_dir", "PROFILE_UPDATE_OUTPUT_DIR", ""))
        or (get_hermes_home() / "weekly-profile-update")
    )
    return ProfileUpdateConfig(
        control_channel_id=str(
            value(
                "control_channel_id",
                "PROFILE_UPDATE_DISCORD_CHANNEL_ID",
                PROFILE_UPDATE_DEFAULT_CHANNEL_ID,
            )
        ),
        discord_allowed_user_ids=list_value(
            "discord_allowed_user_ids", "PROFILE_UPDATE_DISCORD_ALLOWED_USER_IDS"
        ),
        output_dir=output_dir.expanduser(),
        wiki_ssh_host=str(
            value("wiki_ssh_host", "PROFILE_UPDATE_WIKI_SSH_HOST", "hermes-pc-wsl")
        ),
        wiki_path=str(value("wiki_path", "PROFILE_UPDATE_WIKI_PATH", "/mnt/e/Wiki")),
        github_username=str(
            value("github_username", "PROFILE_UPDATE_GITHUB_USERNAME", "")
        ),
        github_repos=list_value("github_repos", "PROFILE_UPDATE_GITHUB_REPOS"),
        github_window_days=int(
            value("github_window_days", "PROFILE_UPDATE_GITHUB_WINDOW_DAYS", 7) or 7
        ),
        repo_scope=str(value("repo_scope", "PROFILE_UPDATE_REPO_SCOPE", "public")),
        schedule=str(value("schedule", "PROFILE_UPDATE_SCHEDULE", "weekly")),
        schedule_day=str(value("schedule_day", "PROFILE_UPDATE_SCHEDULE_DAY", "")),
        schedule_time=str(value("schedule_time", "PROFILE_UPDATE_SCHEDULE_TIME", "")),
        public_ban_keywords=list_value(
            "public_ban_keywords", "PROFILE_UPDATE_PUBLIC_BAN_KEYWORDS"
        ),
    )


def _now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text.rstrip() + "\n", encoding="utf-8")


def _read_state(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        import yaml

        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _dump_state(data: Mapping[str, Any]) -> str:
    try:
        import yaml

        return yaml.safe_dump(dict(data), allow_unicode=True, sort_keys=False)
    except Exception:
        return json.dumps(dict(data), ensure_ascii=False, indent=2)


def _enforce_publish_disabled(state: dict[str, Any]) -> None:
    platforms = state.get("platforms")
    if not isinstance(platforms, dict):
        return
    for settings in platforms.values():
        if isinstance(settings, dict):
            settings["publish_enabled"] = False


def _record_approval_event(
    state: dict[str, Any],
    action: str,
    *,
    actor_user_id: str = "",
    platform: str = "",
) -> None:
    events = state.setdefault("approval_events", [])
    if not isinstance(events, list):
        events = []
        state["approval_events"] = events
    event = {"action": action, "at": _now_iso()}
    if actor_user_id:
        event["actor_user_id"] = actor_user_id
    if platform:
        event["platform"] = platform
    events.append(event)


def state_path(config: ProfileUpdateConfig | None = None) -> Path:
    cfg = config or get_profile_update_config()
    return cfg.output_dir / PROFILE_UPDATE_STATE


def ensure_workspace(config: ProfileUpdateConfig | None = None) -> Path:
    cfg = config or get_profile_update_config()
    cfg.output_dir.mkdir(parents=True, exist_ok=True)
    for rel in PROFILE_UPDATE_DIRS:
        (cfg.output_dir / rel).mkdir(parents=True, exist_ok=True)
    path = state_path(cfg)
    if not path.exists():
        save_state(initial_state(cfg), cfg)
    return cfg.output_dir


def initial_state(config: ProfileUpdateConfig | None = None) -> dict[str, Any]:
    cfg = config or get_profile_update_config()
    return {
        "job_id": PROFILE_UPDATE_JOB_ID,
        "schedule": cfg.schedule,
        "control_channel_id": cfg.control_channel_id,
        "status": "waiting_for_user",
        "current_step": "start_weekly_job",
        "created_at": _now_iso(),
        "updated_at": _now_iso(),
        "sources": {
            "wiki_path": cfg.wiki_path,
            "wiki_ssh_host": cfg.wiki_ssh_host,
            "github_window_days": cfg.github_window_days,
            "github_username": cfg.github_username,
            "github_repos": list(cfg.github_repos),
            "repo_scope": cfg.repo_scope,
        },
        "platforms": {
            "linkedin": {"enabled": True, "publish_enabled": False},
            "facebook": {"enabled": True, "publish_enabled": False, "target": "page"},
            "instagram": {
                "enabled": True,
                "publish_enabled": False,
                "account_type_required": "business_or_creator",
            },
        },
        "image_policy": {
            "agent_selects_images": False,
            "user_upload_required": True,
            "require_user_approval": True,
        },
        "publish_policy": {
            "require_final_approval": True,
            "allow_platform_partial_publish": True,
        },
        "approvals": {"draft": False, "assets": False, "publish": []},
        "approved_assets": [],
        "submitted_assets": [],
    }


def load_state(config: ProfileUpdateConfig | None = None) -> dict[str, Any]:
    cfg = config or get_profile_update_config()
    ensure_workspace(cfg)
    data = _read_state(state_path(cfg))
    if not data:
        data = initial_state(cfg)
        save_state(data, cfg)
    return data


def save_state(
    state: Mapping[str, Any], config: ProfileUpdateConfig | None = None
) -> None:
    cfg = config or get_profile_update_config()
    updated = dict(state)
    _enforce_publish_disabled(updated)
    updated["updated_at"] = _now_iso()
    _write(state_path(cfg), _dump_state(updated))


def start_weekly_job(config: ProfileUpdateConfig | None = None) -> dict[str, Any]:
    cfg = config or get_profile_update_config()
    ensure_workspace(cfg)
    state = load_state(cfg)
    state.update(
        status="waiting_for_user",
        current_step="start_weekly_job",
        last_started_at=_now_iso(),
    )
    save_state(state, cfg)
    _write(
        cfg.output_dir / "profile-update" / "source-evidence.md",
        (
            "# Source Evidence\n\n"
            "Weekly profile update started. Run `/profile resume` in the "
            "control Discord channel to collect sources and generate drafts."
        ),
    )
    return state


def _contains_sensitive(text: str, ban_keywords: Sequence[str]) -> bool:
    if _SENSITIVE_RE.search(text):
        return True
    lowered = text.lower()
    return any(keyword.lower() in lowered for keyword in ban_keywords if keyword)


def collect_wiki_changes(
    config: ProfileUpdateConfig | None = None,
) -> tuple[list[str], list[str]]:
    cfg = config or get_profile_update_config()
    cmd = [
        "ssh",
        cfg.wiki_ssh_host,
        "find",
        cfg.wiki_path,
        "-type",
        "f",
        "-mtime",
        f"-{max(1, cfg.github_window_days + 1)}",
        "-not",
        "-path",
        f"{cfg.wiki_path.rstrip('/')}/weekly-profile-update/*",
        "-printf",
        "%TY-%Tm-%Td %TH:%TM %p\\n",
    ]
    try:
        proc = subprocess.run(
            cmd,
            check=False,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=45,
        )
    except Exception as exc:
        return [], [
            "NEEDS_REVIEW: Wiki collection failed via ssh "
            f"{cfg.wiki_ssh_host}: {exc}"
        ]
    if proc.returncode != 0:
        return [], [
            "NEEDS_REVIEW: Wiki collection failed: "
            f"{proc.stderr.strip() or proc.returncode}"
        ]
    public: list[str] = []
    review: list[str] = []
    for line in proc.stdout.splitlines():
        if not line.strip():
            continue
        bucket = (
            review if _contains_sensitive(line, cfg.public_ban_keywords) else public
        )
        bucket.append(line.strip())
    return public[:80], review[:80]


def collect_github_activity(
    config: ProfileUpdateConfig | None = None,
) -> tuple[list[str], list[str]]:
    cfg = config or get_profile_update_config()
    review: list[str] = []
    if not cfg.github_username and not cfg.github_repos:
        return [], ["NEEDS_REVIEW: GitHub username/repo list is not configured."]

    token = os.getenv("GITHUB_TOKEN") or os.getenv("GH_TOKEN") or ""
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "HermesProfileUpdate/1.0",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    since = (
        (datetime.now(timezone.utc) - timedelta(days=cfg.github_window_days))
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )
    items: list[str] = []

    repos = list(cfg.github_repos)
    if not repos and cfg.github_username:
        repos = [cfg.github_username]

    for repo in repos[:20]:
        url = (
            f"https://api.github.com/repos/{repo}/events?per_page=30"
            if "/" in repo
            else f"https://api.github.com/users/{repo}/events/public?per_page=30"
        )
        try:
            req = Request(url, headers=headers)
            with urlopen(req, timeout=20) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except Exception as exc:
            review.append(f"NEEDS_REVIEW: GitHub collection failed for {repo}: {exc}")
            continue
        for event in data if isinstance(data, list) else []:
            created = str(event.get("created_at") or "")
            if created < since:
                continue
            event_type = str(event.get("type") or "Activity")
            repo_name = str((event.get("repo") or {}).get("name") or repo)
            payload = (
                event.get("payload") if isinstance(event.get("payload"), dict) else {}
            )
            summary = event_type
            if event_type == "PushEvent":
                commits = payload.get("commits") if isinstance(payload, dict) else []
                messages = [
                    str(c.get("message") or "").splitlines()[0]
                    for c in commits[:3]
                    if isinstance(c, dict)
                ]
                summary = "commits: " + "; ".join(m for m in messages if m)
            elif event_type in {"PullRequestEvent", "IssuesEvent", "ReleaseEvent"}:
                obj = (
                    payload.get("pull_request")
                    or payload.get("issue")
                    or payload.get("release")
                    or {}
                )
                if isinstance(obj, dict):
                    title = obj.get("title") or obj.get("name")
                    summary = f"{event_type}: {title or payload.get('action') or ''}"
            line = f"{created} {repo_name}: {summary}".strip()
            (
                review if _contains_sensitive(line, cfg.public_ban_keywords) else items
            ).append(line)
    return items[:120], review[:120]


def _bullets(items: Sequence[str], empty: str) -> str:
    if not items:
        return f"- {empty}"
    return "\n".join(f"- {item}" for item in items)


def generate_drafts(config: ProfileUpdateConfig | None = None) -> dict[str, Any]:
    cfg = config or get_profile_update_config()
    ensure_workspace(cfg)
    wiki_public, wiki_review = collect_wiki_changes(cfg)
    github_public, github_review = collect_github_activity(cfg)
    public_claims = wiki_public[:20] + github_public[:30]
    needs_review = wiki_review + github_review
    if not public_claims:
        public_claims = [
            "이번 주 공개 가능한 작업 후보를 수집했지만, "
            "사용자 검토 후 게시 문구를 확정해야 합니다."
        ]

    summary = (
        "# Weekly Summary\n\n"
        "이번 주 작업은 Wiki 변경과 GitHub 활동을 바탕으로 공개 가능한 "
        "업데이트 후보를 정리하는 데 초점을 맞췄습니다.\n\n"
        "## Public Candidates\n"
        f"{_bullets(public_claims[:12], 'No public candidates collected yet.')}\n"
    )
    claims = "# Public Claims\n\n" + _bullets(public_claims, "No public claims yet.")
    review = "# Needs Review\n\n" + _bullets(
        needs_review, "No review-only claims currently flagged."
    )
    evidence = (
        "# Source Evidence\n\n## Wiki Changes\n"
        f"{_bullets(wiki_public, 'No recent Wiki changes collected.')}\n\n"
        "## GitHub Activity\n"
        f"{_bullets(github_public, 'No recent GitHub activity collected.')}\n"
    )

    linkedin = (
        "# LinkedIn Draft\n\n"
        "이번 주에는 작업 기록과 개발 활동을 정리해 공개 가능한 "
        "업데이트 초안을 만들었습니다.\n\n"
        "핵심은 단순한 활동 로그가 아니라, 무엇을 만들었고 어떤 문제를 "
        "줄였는지 설명할 수 있는 형태로 정리하는 것입니다.\n\n"
        f"{_bullets(public_claims[:5], '검토 가능한 공개 주장 없음')}\n\n"
        "게시 전 확인: 민감 정보, 내부명, 고객사명, 계정/서버 정보가 "
        "없는지 최종 검토가 필요합니다.\n"
    )
    facebook = (
        "# Facebook Page Draft\n\n"
        "이번 주 작업 내용을 정리해서 공유용 초안으로 만들었습니다.\n\n"
        f"{_bullets(public_claims[:4], '공개 후보를 검토 중입니다.')}\n\n"
        "이미지는 사용자가 Discord에 올리고 승인한 것만 사용합니다.\n"
    )
    instagram_feed = (
        "# Instagram Feed Draft\n\n"
        "이번 주 만든 것들을 짧게 정리했습니다.\n\n"
        f"{_bullets(public_claims[:3], '이번 주 작업 정리 중')}\n\n"
        "#buildinpublic #devlog #weeklyupdate #software\n"
    )
    instagram_story = (
        "# Instagram Story Draft\n\n"
        "이번 주 작업 업데이트\n"
        "공개 가능한 내용만 추려서 정리했습니다.\n"
        "이미지는 Discord에서 승인된 세로 이미지 1장만 사용하세요.\n"
    )
    asset_request = (
        "# Requested Assets\n\n"
        "- LinkedIn representative project screenshot: 1 image\n"
        "- Facebook Page image: 1 image\n"
        "- Instagram feed square/portrait image: 1-3 images\n"
        "- Instagram Story portrait image: 1 image\n\n"
        "Policy: the agent must not select images. Upload candidate images "
        "in Discord, then run `/profile approve assets` after review.\n"
    )
    manual = (
        "# Manual Posting Fallback\n\n"
        "1. Review `profile-update/public-claims.md` and "
        "`profile-update/needs-review.md`.\n"
        "2. Approve drafts with `/profile approve draft`.\n"
        "3. Upload images to Discord and approve them with `/profile approve assets`.\n"
        "4. Manually copy each approved draft into the target platform.\n"
        "5. Record posted URLs in `publishing/publish-results.md`.\n\n"
        "Automatic publishing is intentionally disabled for MVP.\n"
    )

    _write(cfg.output_dir / "profile-update" / "source-evidence.md", evidence)
    _write(cfg.output_dir / "profile-update" / "public-claims.md", claims)
    _write(cfg.output_dir / "profile-update" / "needs-review.md", review)
    _write(cfg.output_dir / "profile-update" / "asset-requests.md", asset_request)
    _write(
        cfg.output_dir / "github-summary" / "commits.md",
        "# Commits\n\n"
        + _bullets(
            [i for i in github_public if "commits:" in i], "No commits collected."
        ),
    )
    _write(
        cfg.output_dir / "github-summary" / "pull-requests.md",
        "# Pull Requests\n\n"
        + _bullets(
            [i for i in github_public if "PullRequestEvent" in i],
            "No pull requests collected.",
        ),
    )
    _write(
        cfg.output_dir / "github-summary" / "issues.md",
        "# Issues\n\n"
        + _bullets(
            [i for i in github_public if "IssuesEvent" in i], "No issues collected."
        ),
    )
    _write(
        cfg.output_dir / "github-summary" / "repositories.md",
        "# Repositories\n\n"
        + _bullets(list(cfg.github_repos), "No repositories configured."),
    )
    _write(cfg.output_dir / "github-summary" / "weekly-summary.md", summary)
    _write(cfg.output_dir / "github-summary" / "public-post-candidates.md", claims)
    _write(cfg.output_dir / "posts" / "linkedin.md", linkedin)
    _write(cfg.output_dir / "posts" / "facebook.md", facebook)
    _write(cfg.output_dir / "posts" / "instagram-feed.md", instagram_feed)
    _write(cfg.output_dir / "posts" / "instagram-story.md", instagram_story)
    _write(
        cfg.output_dir / "posts" / "hashtags.md",
        "# Hashtags\n\n#buildinpublic #devlog #weeklyupdate #software",
    )
    _write(cfg.output_dir / "assets" / "requested-assets.md", asset_request)
    _write(
        cfg.output_dir / "assets" / "submitted-assets.md",
        "# Submitted Assets\n\nUpload candidate images in Discord.",
    )
    _write(
        cfg.output_dir / "assets" / "approved-assets.md",
        "# Approved Assets\n\nNo assets approved yet.",
    )
    _write(
        cfg.output_dir / "publishing" / "publish-plan.md",
        (
            "# Publish Plan\n\n"
            "Automatic publishing disabled. Use manual fallback after final "
            "approval."
        ),
    )
    _write(
        cfg.output_dir / "publishing" / "publish-results.md",
        "# Publish Results\n\nNo posts published by Hermes.",
    )
    _write(
        cfg.output_dir / "publishing" / "failed-publishes.md",
        "# Failed Publishes\n\nNone.",
    )
    _write(
        cfg.output_dir / "checklists" / "review-checklist.md",
        (
            "# Review Checklist\n\n"
            "- [ ] Draft approved\n"
            "- [ ] Assets approved\n"
            "- [ ] Final platform approval recorded\n"
            "- [ ] Manual posting fallback ready"
        ),
    )
    _write(cfg.output_dir / "checklists" / "fallback-manual-posting.md", manual)

    state = load_state(cfg)
    state.update(
        status="draft_ready", current_step="user_review", last_draft_at=_now_iso()
    )
    state.setdefault("approvals", {}).update({"draft": False})
    save_state(state, cfg)
    return {
        "state": state,
        "public_claims": len(public_claims),
        "needs_review": len(needs_review),
        "output_dir": str(cfg.output_dir),
    }


def record_submitted_assets(
    media_urls: Sequence[str],
    media_types: Sequence[str],
    config: ProfileUpdateConfig | None = None,
) -> int:
    if not media_urls:
        return 0
    cfg = config or get_profile_update_config()
    ensure_workspace(cfg)
    state = load_state(cfg)
    existing = list(state.get("submitted_assets") or [])
    before = len(existing)
    for url, media_type in zip(media_urls, media_types or [""] * len(media_urls)):
        if not str(media_type).startswith("image/"):
            continue
        item = {
            "path": str(url),
            "media_type": str(media_type),
            "submitted_at": _now_iso(),
        }
        if item["path"] not in {
            str(e.get("path")) for e in existing if isinstance(e, dict)
        }:
            existing.append(item)
    state["submitted_assets"] = existing
    save_state(state, cfg)
    lines = ["# Submitted Assets", ""]
    lines.extend(
        f"- `{item.get('path')}` ({item.get('media_type')})"
        for item in existing
        if isinstance(item, dict)
    )
    _write(cfg.output_dir / "assets" / "submitted-assets.md", "\n".join(lines))
    return len(existing) - before


def approve_assets(
    config: ProfileUpdateConfig | None = None, *, actor_user_id: str = ""
) -> dict[str, Any]:
    cfg = config or get_profile_update_config()
    state = load_state(cfg)
    submitted = list(state.get("submitted_assets") or [])
    state["approved_assets"] = submitted
    state.setdefault("approvals", {})["assets"] = True
    state["status"] = "assets_approved"
    state["current_step"] = "user_approve_publish"
    _record_approval_event(state, "approve_assets", actor_user_id=actor_user_id)
    save_state(state, cfg)
    lines = ["# Approved Assets", ""]
    lines.extend(
        f"- `{item.get('path')}` ({item.get('media_type')})"
        for item in submitted
        if isinstance(item, dict)
    )
    if not submitted:
        lines.append("No submitted assets were available to approve.")
    _write(cfg.output_dir / "assets" / "approved-assets.md", "\n".join(lines))
    return state


def approve_draft(
    config: ProfileUpdateConfig | None = None, *, actor_user_id: str = ""
) -> dict[str, Any]:
    cfg = config or get_profile_update_config()
    state = load_state(cfg)
    state.setdefault("approvals", {})["draft"] = True
    state["status"] = "draft_approved"
    state["current_step"] = "request_user_images"
    _record_approval_event(state, "approve_draft", actor_user_id=actor_user_id)
    save_state(state, cfg)
    return state


def reject_draft(
    config: ProfileUpdateConfig | None = None, *, actor_user_id: str = ""
) -> dict[str, Any]:
    cfg = config or get_profile_update_config()
    state = load_state(cfg)
    state.setdefault("approvals", {})["draft"] = False
    state["status"] = "draft_rejected"
    state["current_step"] = "generate_posts"
    _record_approval_event(state, "reject_draft", actor_user_id=actor_user_id)
    save_state(state, cfg)
    return state


def approve_publish(
    platform: str,
    config: ProfileUpdateConfig | None = None,
    *,
    actor_user_id: str = "",
) -> dict[str, Any]:
    cfg = config or get_profile_update_config()
    state = load_state(cfg)
    approvals = (
        state.get("approvals") if isinstance(state.get("approvals"), dict) else {}
    )
    if not approvals.get("draft"):
        raise ValueError("Draft approval is required before final publish approval")
    if not approvals.get("assets"):
        raise ValueError("Asset approval is required before final publish approval")
    platforms = (
        ["linkedin", "facebook", "instagram"] if platform == "all" else [platform]
    )
    valid = {"linkedin", "facebook", "instagram"}
    approved = set(state.setdefault("approvals", {}).get("publish") or [])
    for name in platforms:
        if name not in valid:
            raise ValueError(f"Unknown publish platform: {name}")
        approved.add(name)
        _record_approval_event(
            state,
            "approve_publish",
            actor_user_id=actor_user_id,
            platform=name,
        )
    state["approvals"]["publish"] = sorted(approved)
    state["status"] = "publish_approved"
    state["current_step"] = "manual_posting"
    save_state(state, cfg)
    return state


def pause(config: ProfileUpdateConfig | None = None) -> dict[str, Any]:
    cfg = config or get_profile_update_config()
    state = load_state(cfg)
    state["status"] = "paused"
    save_state(state, cfg)
    return state


def resume(config: ProfileUpdateConfig | None = None) -> dict[str, Any]:
    return generate_drafts(config)["state"]


def render_status(config: ProfileUpdateConfig | None = None) -> str:
    cfg = config or get_profile_update_config()
    state = load_state(cfg)
    approvals = (
        state.get("approvals") if isinstance(state.get("approvals"), dict) else {}
    )
    return (
        "**Weekly profile update**\n"
        f"- Status: `{state.get('status', 'unknown')}`\n"
        f"- Step: `{state.get('current_step', 'unknown')}`\n"
        f"- Output: `{cfg.output_dir}`\n"
        f"- Draft approved: `{bool(approvals.get('draft'))}`\n"
        f"- Assets approved: `{bool(approvals.get('assets'))}`\n"
        f"- Publish approvals: `{', '.join(approvals.get('publish') or []) or 'none'}`"
    )


def handle_profile_update_command(
    args: str,
    config: ProfileUpdateConfig | None = None,
    *,
    actor_user_id: str = "",
) -> str:
    cfg = config or get_profile_update_config()
    parts = args.strip().split()
    if not parts or parts[0] == "status":
        return render_status(cfg)
    command = parts[0].lower()
    if command == "start":
        start_weekly_job(cfg)
        return (
            "Weekly profile update started. Run `/profile resume` to approve "
            "source collection and generate drafts."
        )
    if command == "resume":
        result = generate_drafts(cfg)
        return (
            "Draft pipeline complete: "
            f"{result['public_claims']} public claim(s), "
            f"{result['needs_review']} review item(s). Review `{cfg.output_dir}` "
            "and run `/profile approve draft`."
        )
    if command == "pause":
        pause(cfg)
        return "Weekly profile update paused."
    if command == "assets":
        state = load_state(cfg)
        submitted = len(state.get("submitted_assets") or [])
        approved = len(state.get("approved_assets") or [])
        return (
            f"Assets: {submitted} submitted, {approved} approved. "
            f"See `{cfg.output_dir / 'assets'}`."
        )
    if command == "approve" and len(parts) >= 2:
        target = parts[1].lower()
        if target == "draft":
            approve_draft(cfg, actor_user_id=actor_user_id)
            return (
                "Draft approved. Upload user-selected images in Discord, "
                "then run `/profile approve assets`."
            )
        if target == "assets":
            approve_assets(cfg, actor_user_id=actor_user_id)
            return (
                "Assets approved. Final publish approval is still required "
                "before any posting status changes."
            )
        if target == "publish" and len(parts) >= 3:
            state = approve_publish(
                parts[2].lower(), cfg, actor_user_id=actor_user_id
            )
            approved = ", ".join(state.get("approvals", {}).get("publish") or [])
            return (
                f"Final publish approval recorded for: {approved}. "
                "MVP remains manual-posting only."
            )
    if command == "reject" and len(parts) >= 2 and parts[1].lower() == "draft":
        reject_draft(cfg, actor_user_id=actor_user_id)
        return (
            "Draft rejected. Run `/profile rerun github`, "
            "`/profile rerun linkedin`, `/profile rerun facebook`, or "
            "`/profile rerun instagram` after edits."
        )
    if command == "rerun" and len(parts) >= 2:
        result = generate_drafts(cfg)
        return (
            f"Reran `{parts[1]}` draft pipeline. Review `{cfg.output_dir}` "
            f"({result['public_claims']} public claim(s))."
        )
    return (
        "Usage: `/profile status`, `/profile start`, `/profile resume`, "
        "`/profile approve draft`, "
        "`/profile reject draft`, `/profile rerun github|linkedin|facebook|instagram`, "
        "`/profile assets`, `/profile approve assets`, `/profile pause`, "
        "`/profile approve publish linkedin|facebook|instagram|all`."
    )
