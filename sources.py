"""Fetchers for Anthropic/Claude and OpenAI release sources.

Each fetcher returns a list of dicts:
    {"source": str, "id": str, "version": str, "title": str, "body": str, "url": str, "published": str}

The `id` is what gets stored in state — unique per release.
"""
from __future__ import annotations

import re
import sys
import urllib.parse
from email.utils import parsedate_to_datetime
from datetime import datetime, timezone
from typing import Any
from xml.etree import ElementTree as ET

import requests
from bs4 import BeautifulSoup

USER_AGENT = "anthropic-update-watcher/1.0 (+https://github.com/corn8200/anthropic-update-watcher)"
TIMEOUT = 20


def _gh_releases(repo: str) -> list[dict[str, Any]]:
    url = f"https://api.github.com/repos/{repo}/releases"
    r = requests.get(
        url,
        headers={"User-Agent": USER_AGENT, "Accept": "application/vnd.github+json"},
        timeout=TIMEOUT,
    )
    if r.status_code == 404:
        return []
    r.raise_for_status()
    out = []
    for rel in r.json():
        if rel.get("draft") or rel.get("prerelease"):
            continue
        tag = rel.get("tag_name") or rel.get("name") or ""
        out.append(
            {
                "source": repo,
                "id": tag,
                "version": tag,
                "title": rel.get("name") or tag,
                "body": rel.get("body") or "",
                "url": rel.get("html_url", ""),
                "published": rel.get("published_at", ""),
            }
        )
    return out


def fetch_sdk_python() -> list[dict[str, Any]]:
    return _gh_releases("anthropics/anthropic-sdk-python")


def fetch_claude_code() -> list[dict[str, Any]]:
    return _gh_releases("anthropics/claude-code")


def _dated_heading_changelog(url: str, source_key: str) -> list[dict[str, Any]]:
    """Scrape a docs changelog with date-like H1/H2/H3 headings."""
    try:
        r = requests.get(url, headers={"User-Agent": USER_AGENT}, timeout=TIMEOUT)
        r.raise_for_status()
    except requests.RequestException:
        return []

    soup = BeautifulSoup(r.text, "html.parser")

    entries: list[dict[str, Any]] = []
    date_rx = re.compile(r"\b(20\d{2})[-/\s]+(\d{1,2})[-/\s]+(\d{1,2})\b")
    month_rx = re.compile(
        r"\b(January|February|March|April|May|June|July|August|September|October|November|December)\s+\d{1,2},?\s+20\d{2}\b",
        re.I,
    )

    for heading in soup.find_all(["h1", "h2", "h3"]):
        text = heading.get_text(" ", strip=True)
        if not text:
            continue
        m = date_rx.search(text) or month_rx.search(text)
        if not m:
            continue

        body_parts: list[str] = []
        for sib in heading.find_next_siblings():
            if sib.name in {"h1", "h2", "h3"}:
                break
            body_parts.append(sib.get_text(" ", strip=True))
        body = "\n".join(p for p in body_parts if p)[:6000]

        if date_rx.search(text):
            dm = date_rx.search(text)
            iso = f"{dm.group(1)}-{int(dm.group(2)):02d}-{int(dm.group(3)):02d}"
        else:
            iso = text

        entries.append(
            {
                "source": source_key,
                "id": iso,
                "version": iso,
                "title": text,
                "body": body,
                "url": url,
                "published": iso,
            }
        )

    seen = set()
    deduped = []
    for e in entries:
        if e["id"] in seen:
            continue
        seen.add(e["id"])
        deduped.append(e)
    return deduped


def fetch_api_changelog() -> list[dict[str, Any]]:
    """Scrape https://docs.anthropic.com/en/release-notes/overview.

    The page is a list of dated entries. We extract H2/H3 date-like headings and
    the content under each until the next heading. ID = the date string.
    """
    return _dated_heading_changelog(
        "https://docs.anthropic.com/en/release-notes/overview",
        "api-changelog",
    )


def fetch_sdk_openai_python() -> list[dict[str, Any]]:
    return _gh_releases("openai/openai-python")


def fetch_sdk_openai_node() -> list[dict[str, Any]]:
    return _gh_releases("openai/openai-node")


def fetch_openai_changelog() -> list[dict[str, Any]]:
    """Scrape https://platform.openai.com/docs/changelog."""
    return _dated_heading_changelog(
        "https://platform.openai.com/docs/changelog",
        "openai-changelog",
    )


def _fetch_google_news(query: str, source_key: str, max_age_days: int = 3) -> list[dict[str, Any]]:
    """Google News RSS search. No API key required.

    Uses guid as the stable dedup ID (Google redirect URLs are opaque but guids
    are stable per article). Filters to max_age_days to avoid flooding evaluator
    with old news on first seed.
    """
    encoded = urllib.parse.quote(query)
    url = f"https://news.google.com/rss/search?q={encoded}&hl=en-US&gl=US&ceid=US:en"
    try:
        r = requests.get(url, headers={"User-Agent": USER_AGENT}, timeout=TIMEOUT)
        r.raise_for_status()
    except requests.RequestException as e:
        print(f"[sources] {source_key} request failed: {e}", file=sys.stderr)
        return []

    try:
        root = ET.fromstring(r.content)
    except ET.ParseError as e:
        print(f"[sources] {source_key} XML parse failed: {e}", file=sys.stderr)
        return []

    entries: list[dict[str, Any]] = []
    now = datetime.now(timezone.utc)
    for item in root.findall(".//item"):
        guid = (item.findtext("guid") or "").strip()
        title = (item.findtext("title") or "").strip()
        link = (item.findtext("link") or "").strip()
        pub_date = (item.findtext("pubDate") or "").strip()
        description = (item.findtext("description") or "").strip()
        publication = (item.findtext("source") or "").strip()

        if not guid or not title:
            continue

        # Strip " - Publication" suffix from title
        title_clean = re.sub(r"\s+-\s+\S.*$", "", title).strip() or title

        # Filter by age
        try:
            dt = parsedate_to_datetime(pub_date)
            if (now - dt).total_seconds() / 86400 > max_age_days:
                continue
        except Exception:
            pass  # keep if date unparseable

        body = re.sub(r"<[^>]+>", " ", description).strip()  # strip HTML tags
        if publication:
            body = f"[{publication}] {body}" if body else f"[{publication}]"

        entries.append({
            "source": source_key,
            "id": guid,
            "version": "",
            "title": title_clean[:300],
            "body": body[:6000],
            "url": link,
            "published": pub_date,
        })

    return entries


def fetch_anthropic_news() -> list[dict[str, Any]]:
    """Google News RSS: official Anthropic announcements and blog posts."""
    return _fetch_google_news("Anthropic announcement site:anthropic.com OR Anthropic release", "anthropic-news")


def fetch_web_coverage() -> list[dict[str, Any]]:
    """Google News RSS: Claude Code and Claude feature coverage from tech press."""
    return _fetch_google_news("Claude Code Anthropic new features", "web-coverage")


def fetch_openai_news() -> list[dict[str, Any]]:
    """Google News RSS: official OpenAI announcements and release coverage."""
    return _fetch_google_news("OpenAI announcement site:openai.com OR OpenAI release", "openai-news")


def fetch_all() -> dict[str, list[dict[str, Any]]]:
    fetchers = {
        "anthropic-sdk-python": fetch_sdk_python,
        "claude-code": fetch_claude_code,
        "api-changelog": fetch_api_changelog,
        "anthropic-news": fetch_anthropic_news,
        "web-coverage": fetch_web_coverage,
        "openai-sdk-python": fetch_sdk_openai_python,
        "openai-sdk-node": fetch_sdk_openai_node,
        "openai-changelog": fetch_openai_changelog,
        "openai-news": fetch_openai_news,
    }
    out: dict[str, list[dict[str, Any]]] = {}
    for name, fn in fetchers.items():
        try:
            out[name] = fn()
        except Exception as e:
            print(f"[sources] {name} fetch failed: {e}", file=sys.stderr)
            out[name] = []
    return out
