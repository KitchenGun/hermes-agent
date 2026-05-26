#!/usr/bin/env python3
"""AI Agent trend collector runtime helper.

This script is intentionally split into two phases so Hermes cron can perform
LLM-based evaluation between them:

1. collect: fetch public/API/RSS candidates and print JSON.
2. append-evaluated: accept Hermes-evaluated JSON, append to Google Sheets,
   then send a Discord webhook after spreadsheet writes succeed.

Secrets are read only from environment variables and are never printed.
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import html
import json
import os
import re
import subprocess
import sys
import textwrap
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, Iterable

ROOT = Path(__file__).resolve().parents[1]

RAW_HEADERS = [
    "collected_at",
    "cycle",
    "source_type",
    "source_name",
    "title",
    "url",
    "author_or_org",
    "published_at",
    "summary_raw",
    "tags",
    "relevance_score",
    "importance_score",
    "action_category",
    "verified_url",
    "verification_status",
    "notes",
]

DAILY_HEADERS = [
    "date",
    "top_items",
    "applied_to_my_work",
    "risks_or_watch",
    "discord_sent_at",
]

WEEKLY_HEADERS = [
    "week_start",
    "week_end",
    "top_trends",
    "repeated_signals",
    "tool_updates",
    "recommended_actions",
    "discord_sent_at",
]

INTEREST_KEYWORDS = [
    "ai agent",
    "agentic",
    "orchestrator",
    "mcp",
    "model context protocol",
    "tool calling",
    "codex",
    "claude code",
    "hermes",
    "opencode",
    "local ai",
    "ollama",
    "lm studio",
    "coding agent",
    "github automation",
    "discord bot",
    "unreal engine",
    "unity",
    "portfolio",
    "sns automation",
    "rag",
]

OFFICIAL_FEEDS = [
    ("official", "OpenAI News", "https://openai.com/news/rss.xml"),
    ("official", "Anthropic News", "https://www.anthropic.com/news/rss.xml"),
    ("official", "Google DeepMind Blog", "https://deepmind.google/blog/rss.xml"),
    ("official", "Meta AI Blog", "https://ai.meta.com/blog/"),
    ("official", "Mistral AI Blog", "https://mistral.ai/news/"),
    ("official", "Anthropic News", "https://www.anthropic.com/news"),
]

NEWSLETTER_FEEDS = [
    ("newsletter", "DeepLearning.AI The Batch", "https://www.deeplearning.ai/the-batch/feed/"),
    ("newsletter", "Latent Space", "https://www.latent.space/feed"),
    ("newsletter", "Import AI", "https://importai.substack.com/feed"),
]

GITHUB_TOPICS = ["ai-agent", "mcp", "llm", "local-ai", "ollama", "rag", "coding-agent"]
REDDITS = ["LocalLLaMA", "MachineLearning", "artificial", "ArtificialInteligence"]

HANGUL_RE = re.compile(r"[가-힣]")
USER_FACING_ITEM_FIELDS = (
    "title",
    "notes",
    "importance_reason",
    "relevance_reason",
    "score_explanation",
)
USER_FACING_DAILY_DIGEST_FIELDS = ("top_items", "applied_to_my_work", "risks_or_watch")
USER_FACING_WEEKLY_DIGEST_FIELDS = (
    "top_trends",
    "repeated_signals",
    "tool_updates",
    "recommended_actions",
)


def has_korean(value: Any) -> bool:
    return bool(HANGUL_RE.search(str(value or "")))


def require_korean_report_text(value: Any, field_path: str) -> None:
    """Reject English-only user-facing report copy before Discord delivery.

    Source names, product names, repository names, paper names, URLs, and original titles
    may remain in English, but Hermes-authored titles, reasons, explanations, digests,
    and Discord body text must include Korean report prose.
    """
    text = str(value or "").strip()
    if text and not has_korean(text):
        raise ValueError(f"{field_path} must be Korean user-facing report text")


def utc_now() -> str:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat()


def kst_today() -> str:
    return dt.datetime.now(dt.timezone(dt.timedelta(hours=9))).date().isoformat()


def week_bounds_kst() -> tuple[str, str]:
    today = dt.datetime.now(dt.timezone(dt.timedelta(hours=9))).date()
    start = today - dt.timedelta(days=today.weekday())
    end = start + dt.timedelta(days=6)
    return start.isoformat(), end.isoformat()


def safe_log(message: str) -> None:
    # Keep logs actionable without echoing URLs that might contain secrets.
    print(message, file=sys.stderr)


def request_json(url: str, headers: dict[str, str] | None = None, timeout: int = 25) -> Any:
    req = urllib.request.Request(url, headers=headers or {})
    with urllib.request.urlopen(req, timeout=timeout) as res:
        return json.loads(res.read().decode("utf-8", errors="replace"))


def request_text(url: str, headers: dict[str, str] | None = None, timeout: int = 25) -> str:
    req = urllib.request.Request(url, headers=headers or {})
    with urllib.request.urlopen(req, timeout=timeout) as res:
        return res.read().decode("utf-8", errors="replace")


def strip_html(value: str | None) -> str:
    if not value:
        return ""
    text = re.sub(r"<script.*?</script>|<style.*?</style>", " ", value, flags=re.I | re.S)
    text = re.sub(r"<[^>]+>", " ", text)
    text = html.unescape(text)
    return re.sub(r"\s+", " ", text).strip()


def first_text(parent: ET.Element, names: Iterable[str]) -> str:
    for name in names:
        found = parent.find(name)
        if found is not None and found.text:
            return found.text.strip()
    # Namespace tolerant fallback.
    wanted = {n.split("}")[-1].lower() for n in names}
    for child in parent.iter():
        local = child.tag.split("}")[-1].lower()
        if local in wanted and child.text:
            return child.text.strip()
    return ""


def first_link(parent: ET.Element) -> str:
    link = first_text(parent, ["link"])
    if link:
        return link
    for child in parent.iter():
        if child.tag.split("}")[-1].lower() == "link":
            href = child.attrib.get("href")
            if href:
                return href
    return ""


def item_key(item: dict[str, Any]) -> str:
    url = normalize_url(str(item.get("url") or ""))
    if url:
        return f"url:{url}"
    return "title:" + hashlib.sha256(
        f"{item.get('source_name','')}|{item.get('title','')}".lower().encode("utf-8")
    ).hexdigest()


def normalize_url(url: str) -> str:
    if not url:
        return ""
    parsed = urllib.parse.urlsplit(url.strip())
    query = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
    filtered = [(k, v) for k, v in query if not k.lower().startswith("utm_")]
    return urllib.parse.urlunsplit(
        (parsed.scheme.lower(), parsed.netloc.lower(), parsed.path.rstrip("/"), urllib.parse.urlencode(filtered), "")
    )


def is_interesting(item: dict[str, Any]) -> bool:
    blob = " ".join(str(item.get(k, "")) for k in ("title", "summary_raw", "tags")).lower()
    return any(k in blob for k in INTEREST_KEYWORDS)


def make_item(
    *,
    cycle: str,
    source_type: str,
    source_name: str,
    title: str,
    url: str,
    author_or_org: str = "",
    published_at: str = "",
    summary_raw: str = "",
    tags: list[str] | None = None,
) -> dict[str, Any]:
    return {
        "collected_at": utc_now(),
        "cycle": cycle,
        "source_type": source_type,
        "source_name": source_name,
        "title": strip_html(title)[:500],
        "url": normalize_url(url),
        "author_or_org": strip_html(author_or_org)[:200],
        "published_at": strip_html(published_at)[:100],
        "summary_raw": strip_html(summary_raw)[:2000],
        "tags": tags or [],
        "verified_url": "",
        "verification_status": "official" if source_type == "official" else "unverified",
    }


def collect_html_index(feed: tuple[str, str, str], cycle: str, limit: int, text: str | None = None) -> list[dict[str, Any]]:
    source_type, source_name, url = feed
    try:
        page = text if text is not None else request_text(url, {"User-Agent": "Mozilla/5.0 Hermes-AI-Trends/1.0"})
    except Exception as exc:  # noqa: BLE001
        safe_log(f"WARN: {source_name} HTML fetch failed: {type(exc).__name__}")
        return []
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    # Lightweight public-page fallback for official sites that do not expose RSS.
    for match in re.finditer(r"<a[^>]+href=[\"']([^\"']+)[\"'][^>]*>(.*?)</a>", page, flags=re.I | re.S):
        href, label = match.groups()
        link = urllib.parse.urljoin(url, html.unescape(href))
        parsed = urllib.parse.urlsplit(link)
        if parsed.netloc and parsed.netloc not in urllib.parse.urlsplit(url).netloc:
            continue
        if not any(part in parsed.path.lower() for part in ("news", "blog", "research", "post", "articles")):
            continue
        title = strip_html(label)
        if len(title) < 8:
            continue
        norm = normalize_url(link)
        if norm in seen:
            continue
        seen.add(norm)
        out.append(
            make_item(
                cycle=cycle,
                source_type=source_type,
                source_name=source_name,
                title=title,
                url=norm,
                author_or_org=source_name,
                summary_raw="Official site index item; Hermes should open/verify if selected for digest.",
            )
        )
        if len(out) >= limit:
            break
    return out


def collect_rss(feed: tuple[str, str, str], cycle: str, limit: int) -> list[dict[str, Any]]:
    source_type, source_name, url = feed
    text = ""
    try:
        text = request_text(url, {"User-Agent": "Hermes-AI-Trends/1.0"})
        root = ET.fromstring(text)
    except ET.ParseError:
        return collect_html_index(feed, cycle, limit, text=text)
    except Exception as exc:  # noqa: BLE001 - source-specific failures should not abort all collection.
        safe_log(f"WARN: {source_name} fetch failed: {type(exc).__name__}")
        return []
    entries = root.findall(".//item") or root.findall(".//{http://www.w3.org/2005/Atom}entry")
    out: list[dict[str, Any]] = []
    for entry in entries[: limit * 2]:
        title = first_text(entry, ["title", "{http://www.w3.org/2005/Atom}title"])
        link = first_link(entry)
        summary = first_text(entry, ["description", "summary", "content", "{http://www.w3.org/2005/Atom}summary"])
        published = first_text(entry, ["pubDate", "published", "updated", "{http://www.w3.org/2005/Atom}updated"])
        author = first_text(entry, ["author", "creator", "{http://purl.org/dc/elements/1.1/}creator"])
        if not title or not link:
            continue
        out.append(
            make_item(
                cycle=cycle,
                source_type=source_type,
                source_name=source_name,
                title=title,
                url=link,
                author_or_org=author or source_name,
                published_at=published,
                summary_raw=summary,
            )
        )
        if len(out) >= limit:
            break
    return out


def collect_hf_papers(cycle: str, limit: int) -> list[dict[str, Any]]:
    try:
        data = request_json("https://huggingface.co/api/daily_papers", {"User-Agent": "Hermes-AI-Trends/1.0"})
    except Exception as exc:  # noqa: BLE001
        safe_log(f"WARN: Hugging Face Papers fetch failed: {type(exc).__name__}")
        return []
    out = []
    for paper in data[: limit * 3]:
        title = paper.get("title") or paper.get("paper", {}).get("title") or ""
        paper_id = paper.get("paper", {}).get("id") or paper.get("id") or ""
        url = paper.get("url") or (f"https://huggingface.co/papers/{paper_id}" if paper_id else "")
        summary = paper.get("summary") or paper.get("paper", {}).get("summary") or ""
        authors = paper.get("authors") or paper.get("paper", {}).get("authors") or []
        if isinstance(authors, list):
            authors_text = ", ".join(a.get("name", str(a)) if isinstance(a, dict) else str(a) for a in authors[:5])
        else:
            authors_text = str(authors)
        if title and url:
            item = make_item(
                cycle=cycle,
                source_type="paper",
                source_name="Hugging Face Papers",
                title=title,
                url=url,
                author_or_org=authors_text,
                published_at=str(paper.get("publishedAt") or paper.get("published_at") or ""),
                summary_raw=summary,
                tags=["paper"],
            )
            if is_interesting(item):
                out.append(item)
        if len(out) >= limit:
            break
    return out


def collect_github(cycle: str, limit_per_topic: int) -> list[dict[str, Any]]:
    token = os.environ.get("AI_TRENDS_GITHUB_TOKEN")
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "Hermes-AI-Trends/1.0"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    out: list[dict[str, Any]] = []
    for topic in GITHUB_TOPICS:
        query = urllib.parse.urlencode(
            {"q": f"topic:{topic}", "sort": "updated", "order": "desc", "per_page": str(limit_per_topic)}
        )
        try:
            data = request_json(f"https://api.github.com/search/repositories?{query}", headers)
        except Exception as exc:  # noqa: BLE001
            safe_log(f"WARN: GitHub topic {topic} fetch failed: {type(exc).__name__}")
            continue
        for repo in data.get("items", [])[:limit_per_topic]:
            out.append(
                make_item(
                    cycle=cycle,
                    source_type="github",
                    source_name=f"GitHub topic:{topic}",
                    title=repo.get("full_name", ""),
                    url=repo.get("html_url", ""),
                    author_or_org=(repo.get("owner") or {}).get("login", ""),
                    published_at=repo.get("updated_at", ""),
                    summary_raw=repo.get("description", ""),
                    tags=[topic, "github", f"stars:{repo.get('stargazers_count', 0)}"],
                )
            )
    return out


def collect_hn(cycle: str, limit: int) -> list[dict[str, Any]]:
    query = urllib.parse.urlencode({"query": " OR ".join(INTEREST_KEYWORDS[:10]), "tags": "story", "hitsPerPage": str(limit)})
    try:
        data = request_json(f"https://hn.algolia.com/api/v1/search_by_date?{query}", {"User-Agent": "Hermes-AI-Trends/1.0"})
    except Exception as exc:  # noqa: BLE001
        safe_log(f"WARN: Hacker News fetch failed: {type(exc).__name__}")
        return []
    out = []
    for hit in data.get("hits", [])[:limit]:
        url = hit.get("url") or f"https://news.ycombinator.com/item?id={hit.get('objectID')}"
        out.append(
            make_item(
                cycle=cycle,
                source_type="hn",
                source_name="Hacker News",
                title=hit.get("title") or hit.get("story_title") or "",
                url=url,
                author_or_org=hit.get("author", ""),
                published_at=hit.get("created_at", ""),
                summary_raw=f"HN points={hit.get('points')} comments={hit.get('num_comments')}",
                tags=["hn"],
            )
        )
    return out


def collect_reddit(cycle: str, limit: int) -> list[dict[str, Any]]:
    out = []
    headers = {"User-Agent": "Hermes-AI-Trends/1.0 by Hermes cron"}
    for sub in REDDITS:
        url = f"https://www.reddit.com/r/{sub}/hot.json?limit={limit}"
        try:
            data = request_json(url, headers)
        except Exception as exc:  # noqa: BLE001
            safe_log(f"WARN: Reddit r/{sub} fetch failed: {type(exc).__name__}")
            continue
        for child in data.get("data", {}).get("children", []):
            p = child.get("data", {})
            item = make_item(
                cycle=cycle,
                source_type="reddit",
                source_name=f"r/{sub}",
                title=p.get("title", ""),
                url=p.get("url") or f"https://www.reddit.com{p.get('permalink', '')}",
                author_or_org=p.get("author", ""),
                published_at=str(p.get("created_utc", "")),
                summary_raw=(p.get("selftext") or "")[:1000] + f" score={p.get('score')} comments={p.get('num_comments')}",
                tags=["reddit", sub],
            )
            if is_interesting(item):
                out.append(item)
    return out


def collect_x(cycle: str, limit: int) -> list[dict[str, Any]]:
    token = os.environ.get("AI_TRENDS_X_BEARER_TOKEN")
    usernames = [u.strip().lstrip("@") for u in os.environ.get("AI_TRENDS_X_USERNAMES", "").split(",") if u.strip()]
    list_id = os.environ.get("AI_TRENDS_X_LIST_ID")
    if not token or (not usernames and not list_id):
        return []
    headers = {"Authorization": f"Bearer {token}", "User-Agent": "Hermes-AI-Trends/1.0"}
    out: list[dict[str, Any]] = []
    try:
        if list_id:
            url = f"https://api.twitter.com/2/lists/{urllib.parse.quote(list_id)}/tweets?max_results={min(max(limit, 5), 100)}&tweet.fields=created_at,author_id,entities"
            data = request_json(url, headers)
            tweets = data.get("data", [])
            for tw in tweets[:limit]:
                out.append(
                    make_item(
                        cycle=cycle,
                        source_type="x",
                        source_name=f"X list:{list_id}",
                        title=tw.get("text", "")[:180],
                        url=f"https://x.com/i/web/status/{tw.get('id')}",
                        author_or_org=tw.get("author_id", ""),
                        published_at=tw.get("created_at", ""),
                        summary_raw=tw.get("text", ""),
                        tags=["x", "unverified"],
                    )
                )
        # Username lookup and per-user timelines are deliberately omitted unless configured later;
        # X remains a secondary signal, and cron prompt must verify against official/GitHub/docs links.
    except Exception as exc:  # noqa: BLE001
        safe_log(f"WARN: X fetch failed: {type(exc).__name__}")
    return out


def dedupe_items(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    seen = set()
    out = []
    for item in items:
        key = item_key(item)
        if key in seen:
            continue
        seen.add(key)
        out.append(item)
    return out


def collect(cycle: str, max_per_source: int) -> dict[str, Any]:
    items: list[dict[str, Any]] = []
    for feed in OFFICIAL_FEEDS:
        items.extend(collect_rss(feed, cycle, max_per_source))
    items.extend(collect_hf_papers(cycle, max_per_source * 2))
    items.extend(collect_github(cycle, max_per_source))
    if cycle == "weekly":
        for feed in NEWSLETTER_FEEDS:
            items.extend(collect_rss(feed, cycle, max_per_source))
        items.extend(collect_hn(cycle, max_per_source * 3))
        items.extend(collect_reddit(cycle, max_per_source))
        items.extend(collect_x(cycle, max_per_source))
    items = dedupe_items(items)
    return {
        "collected_at": utc_now(),
        "cycle": cycle,
        "items": items,
        "evaluation_instruction": (
            "Hermes Agent must write all user-facing report copy in natural Korean report style(한국어 보고서 문체): "
            "daily/weekly summary sentences, news item titles, evidence, importance reasons, 내 작업 관련성 reasons, "
            "score explanations, notes, digest fields, and discord_message. Preserve product/company/source/paper/repo "
            "names and URLs as-is when appropriate. If translating a source title, put the Korean title in title and "
            "preserve the 원문 제목 in original_title. Score relevance_score(내 작업 관련성) and importance_score(중요도) 0-100 using the user's "
            "current AI Agent/MCP/Coding Agent/Local-first AI/GitHub/Discord/Unreal/Unity/SNS automation priorities; "
            "do not use fixed keyword-only scoring. Include concise Korean score reasons in notes and digest."
        ),
    }


def escape_sheet_cell(value: Any) -> str:
    if isinstance(value, (list, dict)):
        text = json.dumps(value, ensure_ascii=False)
    elif value is None:
        text = ""
    else:
        text = str(value)
    if text.startswith(("=", "+", "-", "@")):
        return "'" + text
    return text


def load_google_api_module():
    hermes_home = Path(os.environ.get("HERMES_HOME", str(Path.home() / ".hermes")))
    candidates = [
        hermes_home / "skills" / "productivity" / "google-workspace" / "scripts",
        Path.home() / ".hermes" / "skills" / "productivity" / "google-workspace" / "scripts",
    ]
    for candidate in candidates:
        if (candidate / "google_api.py").exists():
            sys.path.insert(0, str(candidate))
            import google_api  # type: ignore

            return google_api
    raise RuntimeError("google_api.py not found; install/load google-workspace skill and complete OAuth setup")


def sheets_service():
    google_api = load_google_api_module()
    return google_api.build_service("sheets", "v4")


def quote_tab(tab: str) -> str:
    return "'" + tab.replace("'", "''") + "'"


def ensure_tabs_and_headers(svc: Any, spreadsheet_id: str) -> None:
    meta = svc.spreadsheets().get(spreadsheetId=spreadsheet_id).execute()
    tabs = {s["properties"]["title"] for s in meta.get("sheets", [])}
    requests = []
    for tab in ("raw_items", "daily_digest", "weekly_digest"):
        if tab not in tabs:
            requests.append({"addSheet": {"properties": {"title": tab}}})
    if requests:
        svc.spreadsheets().batchUpdate(spreadsheetId=spreadsheet_id, body={"requests": requests}).execute()
    for tab, headers in (("raw_items", RAW_HEADERS), ("daily_digest", DAILY_HEADERS), ("weekly_digest", WEEKLY_HEADERS)):
        existing = svc.spreadsheets().values().get(spreadsheetId=spreadsheet_id, range=f"{quote_tab(tab)}!1:1").execute().get("values", [])
        if not existing or existing[0] != headers:
            svc.spreadsheets().values().update(
                spreadsheetId=spreadsheet_id,
                range=f"{quote_tab(tab)}!A1:{chr(ord('A') + len(headers) - 1)}1",
                valueInputOption="RAW",
                body={"values": [headers]},
            ).execute()


def sheet_values(svc: Any, spreadsheet_id: str, range_name: str) -> list[list[str]]:
    return svc.spreadsheets().values().get(spreadsheetId=spreadsheet_id, range=range_name).execute().get("values", [])


def append_values(svc: Any, spreadsheet_id: str, tab: str, rows: list[list[Any]]) -> None:
    if not rows:
        return
    svc.spreadsheets().values().append(
        spreadsheetId=spreadsheet_id,
        range=f"{quote_tab(tab)}!A1",
        valueInputOption="RAW",
        insertDataOption="INSERT_ROWS",
        body={"values": [[escape_sheet_cell(c) for c in row] for row in rows]},
    ).execute()


def existing_raw_keys(svc: Any, spreadsheet_id: str) -> set[str]:
    values = sheet_values(svc, spreadsheet_id, f"{quote_tab('raw_items')}!A:P")
    if not values:
        return set()
    headers = values[0]
    idx = {name: i for i, name in enumerate(headers)}
    keys = set()
    for row in values[1:]:
        def get(name: str) -> str:
            i = idx.get(name, -1)
            return row[i] if 0 <= i < len(row) else ""

        url = normalize_url(get("url"))
        if url:
            keys.add(f"url:{url}")
        title_src = f"{get('source_name')}|{get('title')}".lower()
        if title_src.strip("|"):
            keys.add("title:" + hashlib.sha256(title_src.encode("utf-8")).hexdigest())
    return keys


def row_from_item(item: dict[str, Any]) -> list[Any]:
    return [item.get(h, "") for h in RAW_HEADERS]


def validate_evaluated(data: dict[str, Any], cycle: str) -> None:
    if data.get("cycle") and data["cycle"] != cycle:
        raise ValueError(f"cycle mismatch: expected {cycle}, got {data['cycle']}")
    if not isinstance(data.get("items"), list):
        raise ValueError("evaluated JSON must contain items[]")
    for i, item in enumerate(data["items"]):
        for field in ("title", "url", "source_type", "source_name", "relevance_score", "importance_score", "action_category", "notes"):
            if field not in item:
                raise ValueError(f"items[{i}] missing {field}")
        for field in USER_FACING_ITEM_FIELDS:
            if field in item:
                require_korean_report_text(item.get(field), f"items[{i}].{field}")
        for score_name in ("relevance_score", "importance_score"):
            score = int(item[score_name])
            if score < 0 or score > 100:
                raise ValueError(f"items[{i}].{score_name} out of range")
    if not data.get("discord_message"):
        raise ValueError("evaluated JSON must contain discord_message")
    require_korean_report_text(data.get("discord_message"), "discord_message")
    if cycle == "daily":
        digest = data.get("daily_digest") or {}
        for field in USER_FACING_DAILY_DIGEST_FIELDS:
            if field in digest:
                require_korean_report_text(digest.get(field), f"daily_digest.{field}")
    elif cycle == "weekly":
        digest = data.get("weekly_digest") or {}
        for field in USER_FACING_WEEKLY_DIGEST_FIELDS:
            if field in digest:
                require_korean_report_text(digest.get(field), f"weekly_digest.{field}")


def build_digest_row(data: dict[str, Any], cycle: str, sent_at: str = "") -> tuple[str, list[Any], int]:
    if cycle == "daily":
        digest = data.get("daily_digest") or {}
        row = [
            digest.get("date") or kst_today(),
            digest.get("top_items") or "\n".join(item.get("title", "") for item in data.get("items", [])[:5]),
            digest.get("applied_to_my_work", ""),
            digest.get("risks_or_watch", ""),
            sent_at,
        ]
        sent_idx = DAILY_HEADERS.index("discord_sent_at")
        return "daily_digest", row, sent_idx
    digest = data.get("weekly_digest") or {}
    start, end = week_bounds_kst()
    row = [
        digest.get("week_start") or start,
        digest.get("week_end") or end,
        digest.get("top_trends", ""),
        digest.get("repeated_signals", ""),
        digest.get("tool_updates", ""),
        digest.get("recommended_actions", ""),
        sent_at,
    ]
    sent_idx = WEEKLY_HEADERS.index("discord_sent_at")
    return "weekly_digest", row, sent_idx


def send_discord(message: str) -> str:
    webhook = os.environ.get("AI_TRENDS_DISCORD_WEBHOOK_URL")
    if not webhook:
        raise RuntimeError("AI_TRENDS_DISCORD_WEBHOOK_URL is not set")
    payload = json.dumps({"content": message}, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(webhook, data=payload, headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=25) as res:
        if res.status >= 300:
            raise RuntimeError(f"Discord webhook HTTP {res.status}")
    return utc_now()


def notify_failure(cycle: str, reason: str, next_action: str) -> None:
    webhook = os.environ.get("AI_TRENDS_DISCORD_WEBHOOK_URL")
    if not webhook:
        safe_log(f"ERROR: {cycle} failed and webhook env is unset: {reason}")
        return
    message = f"# AI Agent Trend {cycle} 실패\n- 원인: {reason[:500]}\n- 다음 조치: {next_action[:500]}"
    try:
        payload = json.dumps({"content": message}, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(webhook, data=payload, headers={"Content-Type": "application/json"}, method="POST")
        urllib.request.urlopen(req, timeout=20).close()
    except Exception as exc:  # noqa: BLE001
        safe_log(f"ERROR: failure notification failed: {type(exc).__name__}")


def archive_evaluated_locally(data: dict[str, Any], cycle: str) -> Path:
    """Persist evaluated reports when Sheets is not configured.

    This keeps the cron job usable for Discord-only operation instead of failing
    before the final cron delivery can post the briefing.
    """
    archive_dir = Path.home() / ".hermes" / "ai-trends" / cycle
    archive_dir.mkdir(parents=True, exist_ok=True)
    stamp = dt.datetime.now(dt.timezone(dt.timedelta(hours=9))).strftime("%Y%m%d-%H%M%S")
    archive_path = archive_dir / f"{stamp}.json"
    archive_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    return archive_path


def append_evaluated(cycle: str, path: Path) -> dict[str, Any]:
    data = json.loads(path.read_text(encoding="utf-8"))
    validate_evaluated(data, cycle)

    result: dict[str, Any] = {"status": "ok", "cycle": cycle}
    spreadsheet_id = os.environ.get("AI_TRENDS_SPREADSHEET_ID")
    if spreadsheet_id:
        svc = sheets_service()
        ensure_tabs_and_headers(svc, spreadsheet_id)

        existing = existing_raw_keys(svc, spreadsheet_id)
        new_items = []
        for item in data["items"]:
            item.setdefault("collected_at", utc_now())
            item.setdefault("cycle", cycle)
            item.setdefault("verified_url", "")
            item.setdefault("verification_status", "unverified")
            key = item_key(item)
            title_key = "title:" + hashlib.sha256(
                f"{item.get('source_name','')}|{item.get('title','')}".lower().encode("utf-8")
            ).hexdigest()
            if key in existing or title_key in existing:
                continue
            existing.add(key)
            existing.add(title_key)
            new_items.append(item)

        append_values(svc, spreadsheet_id, "raw_items", [row_from_item(item) for item in new_items])

        digest_tab, digest_row, sent_idx = build_digest_row(data, cycle, sent_at="")
        before = sheet_values(svc, spreadsheet_id, f"{quote_tab(digest_tab)}!A:Z")
        digest_row_number = max(len(before) + 1, 2)
        append_values(svc, spreadsheet_id, digest_tab, [digest_row])
        result.update({"storage": "google_sheets", "new_raw_items": len(new_items), "digest_tab": digest_tab})
    else:
        archive_path = archive_evaluated_locally(data, cycle)
        result.update({"storage": "local_archive", "archive_path": str(archive_path)})

    webhook = os.environ.get("AI_TRENDS_DISCORD_WEBHOOK_URL")
    if webhook:
        sent_at = send_discord(data["discord_message"])
        result["discord_sent_at"] = sent_at
        if spreadsheet_id:
            col = chr(ord("A") + sent_idx)
            svc.spreadsheets().values().update(
                spreadsheetId=spreadsheet_id,
                range=f"{quote_tab(digest_tab)}!{col}{digest_row_number}",
                valueInputOption="RAW",
                body={"values": [[sent_at]]},
            ).execute()
    else:
        result["discord_delivery"] = "cron_final_delivery_required"
        result["discord_message"] = data["discord_message"]
    return result


def print_config() -> None:
    envs = [
        "AI_TRENDS_SPREADSHEET_ID",
        "AI_TRENDS_DISCORD_WEBHOOK_URL",
        "AI_TRENDS_X_BEARER_TOKEN",
        "AI_TRENDS_GITHUB_TOKEN",
        "AI_TRENDS_X_LIST_ID",
        "AI_TRENDS_X_USERNAMES",
        "HERMES_TIMEZONE",
    ]
    print(json.dumps({name: bool(os.environ.get(name)) for name in envs}, ensure_ascii=False, indent=2))


def main() -> int:
    parser = argparse.ArgumentParser(description="AI Agent trend collector helper")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_collect = sub.add_parser("collect")
    p_collect.add_argument("--cycle", choices=["daily", "weekly"], required=True)
    p_collect.add_argument("--max-per-source", type=int, default=5)

    p_append = sub.add_parser("append-evaluated")
    p_append.add_argument("--cycle", choices=["daily", "weekly"], required=True)
    p_append.add_argument("--evaluated-json", type=Path, required=True)

    p_validate = sub.add_parser("validate-evaluated")
    p_validate.add_argument("--cycle", choices=["daily", "weekly"], required=True)
    p_validate.add_argument("--evaluated-json", type=Path, required=True)

    sub.add_parser("print-config")

    args = parser.parse_args()
    try:
        if args.cmd == "collect":
            print(json.dumps(collect(args.cycle, args.max_per_source), ensure_ascii=False, indent=2))
        elif args.cmd == "append-evaluated":
            print(json.dumps(append_evaluated(args.cycle, args.evaluated_json), ensure_ascii=False, indent=2))
        elif args.cmd == "validate-evaluated":
            data = json.loads(args.evaluated_json.read_text(encoding="utf-8"))
            validate_evaluated(data, args.cycle)
            print(json.dumps({"status": "valid"}, ensure_ascii=False))
        elif args.cmd == "print-config":
            print_config()
        return 0
    except Exception as exc:  # noqa: BLE001
        cycle = getattr(args, "cycle", "unknown")
        notify_failure(cycle, type(exc).__name__ + ": " + str(exc), "환경변수/Google OAuth/Sheet 권한/입력 JSON을 확인하세요.")
        print(json.dumps({"status": "error", "error_type": type(exc).__name__, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
