"""Render the AI update digest as Personal River branded HTML + plain text.

The classification (matters / new / incremental) is computed here, not in the
evaluator, so the email can ship without coupling to evaluator internals. If
evaluator later grows explicit relevance scores, add a fast path here.
"""
from __future__ import annotations

from datetime import datetime
from html import escape
from pathlib import Path
from typing import Any
import json

HOME = Path.home()
STATE_FILE = HOME / ".claude" / "anthropic_update_state.json"

# Tools John actually uses — for relevance heuristic.
STACK_TERMS = (
    "claude-code", "claude code", "anthropic-sdk-python", "anthropic_sdk",
    "openai-python", "openai sdk", "openai-node", "agent sdk",
    "prompt caching", "thinking", "extended thinking", "computer use",
    "mcp", "model context protocol", "tool use", "batch", "vision",
    "opus", "sonnet", "haiku", "gpt-4", "gpt-5", "gpt-4o",
    "claude.ai", "claude desktop",
)


def _classify(change: dict[str, Any]) -> str:
    """Return one of: 'applies', 'new', 'incremental'."""
    if change.get("usage_for_john"):
        return "applies"
    blob = " ".join([
        str(change.get("title", "")),
        str(change.get("description", "")),
    ]).lower()
    if any(term in blob for term in STACK_TERMS):
        return "applies"
    if change.get("type") == "new_feature":
        return "new"
    return "incremental"


def _last_check_stamp() -> str:
    try:
        state = json.loads(STATE_FILE.read_text())
        last = state.get("last_check")
        if last:
            return last.split("T")[0]
    except (OSError, json.JSONDecodeError, KeyError):
        pass
    return "first run"


def _pkg(source: str) -> str:
    return source.split("/")[-1] if source else "(unknown)"


def render_plain(digest_items: list[dict[str, Any]]) -> str:
    """Plain-text version. Mirrors the original notifier output shape so the
    text/* fallback still reads cleanly on terminal clients."""
    n = len(digest_items)
    last = _last_check_stamp()
    out = [
        f"AI update digest — {n} release{'s' if n != 1 else ''} processed.",
        f"Previous brief: {last}",
        "",
    ]
    for item in digest_items:
        upd = item["update"]
        plan = item["plan"]
        pkg = _pkg(upd.get("source", ""))
        version = upd.get("version", upd.get("id", ""))
        out.append(f"=== {pkg} {version} ===")
        if upd.get("url"):
            out.append(upd["url"])
        out.append("")
        if plan.get("summary"):
            out.append(plan["summary"])
            out.append("")
        for kind in ("new_features", "enhancements", "bug_fixes"):
            items = plan.get(kind, [])
            if not items:
                continue
            out.append(f"-- {kind.replace('_', ' ').upper()} ({len(items)}) --")
            for ch in items:
                verdict = _classify(ch).upper()
                title = (ch.get("title") or "").strip()
                desc = (ch.get("description") or "").strip().replace("\n", " ")
                out.append(f"[{verdict}] {title}")
                if desc:
                    out.append(f"    {desc[:240]}")
                usage = (ch.get("usage_for_john") or "").strip().replace("\n", " ")
                if usage:
                    out.append(f"    How to use: {usage[:240]}")
            out.append("")
    return "\n".join(out)


# ---- HTML rendering (Personal River — Pine on Bone) ----

PINE_900 = "#0E2A25"
SLATE_700 = "#3D4850"
SLATE_500 = "#6F7C85"
WOOD_600 = "#8A6443"
RIVER_500 = "#3A7292"
BONE_050 = "#FBF8F2"
BORDER_SOFT = "rgba(14, 42, 37, 0.12)"

FONT_DISPLAY = "'Instrument Serif', Georgia, 'Times New Roman', serif"
FONT_BODY = "'Geist', -apple-system, BlinkMacSystemFont, 'Helvetica Neue', Arial, sans-serif"

GATEWAY_HTML_CHAR_LIMIT = 200_000
EMAIL_HTML_TARGET_CHARS = 180_000
CAP_NOTICE_RESERVE_CHARS = 2_400

VERDICT_STYLE = {
    "applies": {
        "label": "Applies to your stack",
        "border": PINE_900,
        "label_color": PINE_900,
    },
    "new": {
        "label": "New capability — review",
        "border": WOOD_600,
        "label_color": WOOD_600,
    },
    "incremental": {
        "label": "Incremental — no action",
        "border": SLATE_500,
        "label_color": SLATE_500,
    },
}


def _truncate_words(text: str, limit: int) -> str:
    if limit <= 0 or len(text) <= limit:
        return text
    clipped = text[:limit].rsplit(" ", 1)[0].rstrip(" ,.;:-")
    if not clipped:
        clipped = text[:limit].rstrip()
    return clipped + "..."


def _change_count(item: dict[str, Any]) -> int:
    plan = item["plan"]
    return sum(len(plan.get(kind, [])) for kind in ("new_features", "enhancements", "bug_fixes"))


def _verdict_pill(verdict: str) -> str:
    spec = VERDICT_STYLE[verdict]
    return (
        f'<span style="display:inline-block;font-family:{FONT_BODY};'
        f'font-size:11px;letter-spacing:0.16em;text-transform:uppercase;'
        f'color:{spec["label_color"]};font-weight:500;">{spec["label"]}</span>'
    )


def _change_block(
    ch: dict[str, Any],
    *,
    desc_limit: int = 480,
    usage_limit: int = 480,
) -> str:
    verdict = _classify(ch)
    spec = VERDICT_STYLE[verdict]
    title = escape((ch.get("title") or "").strip()) or "(untitled change)"
    desc = (ch.get("description") or "").strip()
    usage = (ch.get("usage_for_john") or "").strip()
    type_ = (ch.get("type") or "").replace("_", " ")

    parts = [
        f'<div style="margin:18px 0;padding:14px 16px;'
        f'border-left:3px solid {spec["border"]};'
        f'background:rgba(14,42,37,0.02);">',
        _verdict_pill(verdict),
        f'<div style="font-family:{FONT_DISPLAY};font-size:20px;line-height:1.3;'
        f'color:{PINE_900};margin:4px 0 6px;font-weight:400;">{title}</div>',
        f'<div style="font-family:{FONT_BODY};font-size:12px;'
        f'color:{SLATE_500};margin-bottom:8px;text-transform:lowercase;'
        f'letter-spacing:0.04em;">{escape(type_)}</div>',
    ]
    if desc:
        truncated = _truncate_words(desc, desc_limit)
        parts.append(
            f'<p style="font-family:{FONT_BODY};font-size:15px;line-height:1.55;'
            f'color:{SLATE_700};margin:0 0 10px;">{escape(truncated)}</p>'
        )
    if usage:
        truncated_usage = _truncate_words(usage, usage_limit)
        parts.append(
            f'<div style="font-family:{FONT_BODY};font-size:14px;line-height:1.5;'
            f'color:{PINE_900};padding:10px 12px;background:rgba(14,42,37,0.05);'
            f'border-radius:2px;margin-top:8px;">'
            f'<strong style="font-weight:600;">How to use:</strong> '
            f'{escape(truncated_usage)}</div>'
        )
    parts.append("</div>")
    return "".join(parts)


def _release_header(item: dict[str, Any]) -> str:
    upd = item["update"]
    plan = item["plan"]
    pkg = _pkg(upd.get("source", ""))
    version = escape(upd.get("version", upd.get("id", ""))[:60])
    url = upd.get("url", "")
    summary = (plan.get("summary") or "").strip()

    parts = [
        '<div style="margin:40px 0 0;padding-top:24px;border-top:1px solid '
        f'{BORDER_SOFT};">',
        f'<div style="font-family:{FONT_BODY};font-size:12px;'
        f'letter-spacing:0.14em;text-transform:uppercase;color:{SLATE_500};'
        f'margin-bottom:4px;">{escape(pkg)}</div>',
        f'<h2 style="font-family:{FONT_DISPLAY};font-size:28px;line-height:1.18;'
        f'color:{PINE_900};margin:0 0 8px;font-weight:400;letter-spacing:-0.01em;">'
        f'{version}</h2>',
    ]
    if url:
        parts.append(
            f'<div style="font-family:{FONT_BODY};font-size:13px;margin-bottom:14px;">'
            f'<a href="{escape(url)}" style="color:{RIVER_500};text-decoration:none;'
            f'border-bottom:1px solid rgba(58,114,146,0.3);">View release notes</a>'
            "</div>"
        )
    if summary:
        parts.append(
            f'<p style="font-family:{FONT_BODY};font-size:16px;line-height:1.6;'
            f'color:{SLATE_700};margin:0 0 12px;font-style:italic;">'
            f'{escape(summary)}</p>'
        )
    return "".join(parts)


def _kind_label(kind: str, count: int) -> str:
    return (
        f'<div style="font-family:{FONT_BODY};font-size:11px;'
        f'letter-spacing:0.18em;text-transform:uppercase;color:{SLATE_500};'
        f'margin:20px 0 4px;font-weight:500;">'
        f'{kind.replace("_", " ")} ({count})</div>'
    )


def _release_section(item: dict[str, Any]) -> str:
    plan = item["plan"]
    parts = [_release_header(item)]
    for kind in ("new_features", "enhancements", "bug_fixes"):
        items = plan.get(kind, [])
        if not items:
            continue
        parts.append(_kind_label(kind, len(items)))
        for ch in items:
            parts.append(_change_block(ch))

    parts.append("</div>")
    return "".join(parts)


def _summary_counts(digest_items: list[dict[str, Any]]) -> tuple[int, int, int]:
    applies = new = incr = 0
    for item in digest_items:
        for kind in ("new_features", "enhancements", "bug_fixes"):
            for ch in item["plan"].get(kind, []):
                v = _classify(ch)
                if v == "applies":
                    applies += 1
                elif v == "new":
                    new += 1
                else:
                    incr += 1
    return applies, new, incr


def _summary_text(applies: int, new: int, incr: int) -> str:
    summary_line = []
    if applies:
        summary_line.append(f"{applies} relevant to your stack")
    if new:
        summary_line.append(f"{new} new capability")
    if incr:
        summary_line.append(f"{incr} incremental")
    return " · ".join(summary_line) if summary_line else "no notable changes"


def _document_prefix(headline: str, sub: str, summary_text: str, notice: str = "") -> str:
    notice_html = ""
    if notice:
        notice_html = (
            f'<div style="font-family:{FONT_BODY};font-size:14px;line-height:1.5;'
            f'color:{PINE_900};background:rgba(138,100,67,0.10);'
            f'border-left:3px solid {WOOD_600};padding:12px 14px;'
            f'margin:22px 0 4px;">{escape(notice)}</div>'
        )
    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>{escape(headline)}</title>
</head>
<body style="margin:0;padding:0;background:{BONE_050};color:{PINE_900};">
<table role="presentation" cellpadding="0" cellspacing="0" border="0" width="100%" style="background:{BONE_050};">
 <tr><td align="center" style="padding:48px 16px 64px;">
  <table role="presentation" cellpadding="0" cellspacing="0" border="0" width="640" style="max-width:640px;">
   <tr><td>
    <div style="font-family:{FONT_BODY};font-size:11px;letter-spacing:0.2em;text-transform:uppercase;color:{SLATE_500};margin-bottom:8px;">Field notes from the watcher</div>
    <h1 style="font-family:{FONT_DISPLAY};font-size:42px;line-height:1.05;color:{PINE_900};margin:0 0 8px;font-weight:400;letter-spacing:-0.02em;">{escape(headline)}</h1>
    <p style="font-family:{FONT_BODY};font-size:16px;line-height:1.5;color:{SLATE_700};margin:0 0 4px;">{escape(sub)}</p>
    <p style="font-family:{FONT_BODY};font-size:14px;line-height:1.5;color:{SLATE_500};margin:0 0 28px;">{escape(summary_text)}.</p>
    {notice_html}
"""


def _document_suffix() -> str:
    return f"""
    <div style="margin-top:56px;padding-top:20px;border-top:1px solid {BORDER_SOFT};">
     <em style="font-family:{FONT_DISPLAY};font-style:italic;font-size:17px;color:{PINE_900};">Built slow. Built to stay.</em>
     <div style="font-family:{FONT_BODY};font-size:12px;color:{SLATE_500};margin-top:8px;letter-spacing:0.04em;">corn82@icloud.com · Harpers Ferry, WV · anthropic-update-watcher</div>
    </div>
   </td></tr>
  </table>
 </td></tr>
</table>
</body></html>"""


def _render_document(
    headline: str,
    sub: str,
    summary_text: str,
    sections: str,
    *,
    notice: str = "",
) -> str:
    return _document_prefix(headline, sub, summary_text, notice) + sections + _document_suffix()


def _sorted_changes(changes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    order = {"applies": 0, "new": 1, "incremental": 2}
    return sorted(changes, key=lambda ch: (order[_classify(ch)], (ch.get("title") or "").lower()))


def _omitted_notice(omitted_releases: int, omitted_changes: int) -> str:
    parts = ["Digest detail was trimmed before email send to stay under the gateway size limit."]
    if omitted_changes:
        parts.append(f"{omitted_changes} lower-priority change details were omitted.")
    if omitted_releases:
        parts.append(f"{omitted_releases} release sections were omitted.")
    parts.append("Use the release-note links above for the full source text.")
    return " ".join(parts)


def _render_capped_sections(
    digest_items: list[dict[str, Any]],
    *,
    max_chars: int,
    prefix: str,
    suffix: str,
) -> tuple[str, int, int]:
    sections: list[str] = []
    omitted_changes = 0
    omitted_releases = 0

    def current_size_with(candidate: str = "") -> int:
        return len(prefix) + len("".join(sections)) + len(candidate) + len(suffix)

    for item_index, item in enumerate(digest_items):
        release_parts = [_release_header(item)]
        release_started = False
        plan = item["plan"]
        for kind in ("new_features", "enhancements", "bug_fixes"):
            changes = _sorted_changes(plan.get(kind, []))
            if not changes:
                continue
            label_added = False
            for change_index, ch in enumerate(changes):
                change_html = _change_block(ch, desc_limit=220, usage_limit=220)
                chunk = change_html
                if not label_added:
                    chunk = _kind_label(kind, len(changes)) + chunk
                candidate = "".join(release_parts + [chunk, "</div>"])
                if current_size_with(candidate) <= max_chars:
                    release_parts.append(chunk)
                    label_added = True
                    release_started = True
                    continue

                omitted_changes += len(changes) - change_index
                remaining_kinds = ("new_features", "enhancements", "bug_fixes")
                later = remaining_kinds[remaining_kinds.index(kind) + 1:]
                omitted_changes += sum(len(plan.get(later_kind, [])) for later_kind in later)
                for remaining_item in digest_items[item_index + 1:]:
                    omitted_changes += _change_count(remaining_item)
                omitted_releases += len(digest_items) - item_index - 1
                if release_started:
                    sections.append("".join(release_parts + ["</div>"]))
                return "".join(sections), omitted_releases, omitted_changes

        candidate = "".join(release_parts + ["</div>"])
        if current_size_with(candidate) <= max_chars:
            sections.append(candidate)
            continue

        omitted_releases += len(digest_items) - item_index
        omitted_changes += sum(_change_count(remaining_item) for remaining_item in digest_items[item_index:])
        return "".join(sections), omitted_releases, omitted_changes

    return "".join(sections), omitted_releases, omitted_changes


def render_html(digest_items: list[dict[str, Any]]) -> str:
    n = len(digest_items)
    last = _last_check_stamp()
    today = datetime.now().strftime("%-d %B %Y")
    headline = f"AI updates — {today}"
    sub = (
        f"{n} release{'s' if n != 1 else ''} since the last brief "
        f"({last})."
    )

    applies, new, incr = _summary_counts(digest_items)
    summary_text = _summary_text(applies, new, incr)

    sections = "".join(_release_section(item) for item in digest_items)
    html = _render_document(headline, sub, summary_text, sections)
    if len(html) <= EMAIL_HTML_TARGET_CHARS:
        return html

    placeholder_notice = _omitted_notice(0, 0)
    prefix = _document_prefix(headline, sub, summary_text, placeholder_notice)
    suffix = _document_suffix()
    cap = min(EMAIL_HTML_TARGET_CHARS, GATEWAY_HTML_CHAR_LIMIT - 10_000)
    capped_sections, omitted_releases, omitted_changes = _render_capped_sections(
        digest_items,
        max_chars=cap - CAP_NOTICE_RESERVE_CHARS,
        prefix=prefix,
        suffix=suffix,
    )
    notice = _omitted_notice(omitted_releases, omitted_changes)
    capped = _render_document(headline, sub, summary_text, capped_sections, notice=notice)
    if len(capped) <= cap:
        return capped

    # Last resort: keep a valid branded shell instead of sending malformed HTML.
    compact_notice = _omitted_notice(len(digest_items), sum(_change_count(item) for item in digest_items))
    compact = _render_document(headline, sub, summary_text, "", notice=compact_notice)
    return compact if len(compact) <= cap else compact[: cap - len(_document_suffix())] + _document_suffix()


def render(digest_items: list[dict[str, Any]]) -> str:
    """Compatibility wrapper used by UTE probes."""
    return render_html(digest_items)


def subject(digest_items: list[dict[str, Any]]) -> str:
    n = len(digest_items)
    # Surface highest-priority signal in subject line.
    applies = 0
    for item in digest_items:
        for kind in ("new_features", "enhancements", "bug_fixes"):
            for ch in item["plan"].get(kind, []):
                if _classify(ch) == "applies":
                    applies += 1
    date = datetime.now().strftime("%-d %b")
    if applies:
        return f"AI updates — {applies} relevant ({date})"
    return f"AI updates — {n} release{'s' if n != 1 else ''} ({date})"
