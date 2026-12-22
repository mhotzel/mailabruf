# SPDX-License-Identifier: GPL-2.0-or-later
"""Presentation of search results: terminal and HTML page."""

from __future__ import annotations

import html
import os
import sys
import webbrowser
from pathlib import Path

from mailabruf import storage
from mailabruf.search import MARK_END, MARK_START, Hit, SearchResult

PAGE_NAME = "search.html"


def format_hit(number: int, hit: Hit, color: bool) -> str:
    start, end = ("\x1b[1;33m", "\x1b[0m") if color else ("", "")

    def mark(text: str) -> str:
        return text.replace(MARK_START, start).replace(MARK_END, end)

    lines = [
        f"{number}. {_date(hit)}  [{hit.account}] {hit.folder}",
        f"   {mark(hit.subject) or '(no subject)'}",
        f"   From: {hit.sender}",
    ]
    if hit.suspicion:
        lines.append(f"   ⚠ Suspicious: {hit.suspicion}")
    if hit.attachment is not None:
        lines.append(f"   Attachment: {mark(hit.attachment)}")
    if hit.snippet:
        lines.append(f"   {mark(hit.snippet)}")
    # Attachments are only contained in the .eml file.
    lines.append(f"   {hit.eml if hit.attachment is not None or not hit.pdf else hit.pdf}")
    return "\n".join(lines)


def count_line(result: SearchResult) -> str:
    if result.total > len(result.hits):
        return f"{len(result.hits)} of {result.total} matches shown (more with --limit)"
    return "1 match" if result.total == 1 else f"{result.total} matches"


def write_page(directory: Path, query: str, result: SearchResult) -> Path:
    path = directory / PAGE_NAME
    storage.write_atomic(path, render_page(query, result).encode())
    return path


def render_page(query: str, result: SearchResult) -> str:
    return (
        _TEMPLATE.replace("__TITLE__", _esc(f"Mail search: {query}"))
        .replace("__COUNT__", _esc(count_line(result)))
        .replace("__HITS__", "\n".join(_article(h) for h in result.hits))
    )


def open_page(path: Path) -> bool:
    """Show the page in the browser; False without a graphical session."""
    if sys.platform.startswith("linux") and not (
        os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")
    ):
        return False
    return webbrowser.open(path.as_uri())


def _date(hit: Hit) -> str:
    return f"{hit.received.astimezone():%Y-%m-%d %H:%M}" if hit.received else "unknown date"


def _article(hit: Hit) -> str:
    title = _marked(hit.subject) or "<em>(no subject)</em>"
    links = f'<a href="{_href(hit.eml)}">EML</a>'
    if hit.pdf:
        title = f'<a href="{_href(hit.pdf)}" target="_blank">{title}</a>'
        links = f'<a href="{_href(hit.pdf)}" target="_blank">PDF</a> {links}'
    attachment = ""
    if hit.attachment is not None:
        attachment = f"<p>Attachment: <strong>{_marked(hit.attachment)}</strong></p>"
    warning = ""
    if hit.suspicion:
        warning = f'<p class="warning">⚠ Suspicious: {_esc(hit.suspicion)}</p>'
    return (
        f"<article><h2>{title}</h2>"
        f'<p class="meta">{_date(hit)} · {_esc(hit.account)} · {_esc(hit.folder)} · {links}</p>'
        f'<p class="meta">{_esc(hit.sender)} → {_esc(hit.recipients)}</p>'
        f"{warning}{attachment}<p>{_marked(hit.snippet)}</p></article>"
    )


def _marked(text: str) -> str:
    return _esc(text).replace(MARK_START, "<mark>").replace(MARK_END, "</mark>")


def _href(path: Path) -> str:
    return html.escape(path.as_uri(), quote=True)


def _esc(text: str) -> str:
    return html.escape(text, quote=False)


_TEMPLATE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>__TITLE__</title>
<style>
:root { --bg: #fff; --fg: #1d1d1f; --muted: #6e6e73; --line: #e2e2e6; --accent: #0a62c9; --mark: #ffe58a; }
@media (prefers-color-scheme: dark) {
  :root { --bg: #1c1c1e; --fg: #f2f2f7; --muted: #a1a1a6; --line: #3a3a3c; --accent: #64a8ff; --mark: #6b5600; }
}
body { max-width: 860px; margin: 0 auto; padding: 16px; background: var(--bg); color: var(--fg);
       font: 15px/1.45 system-ui, -apple-system, "Segoe UI", sans-serif; overflow-wrap: anywhere; }
h1 { font-size: 20px; margin: 0 0 4px; }
h2 { font-size: 16px; margin: 0 0 2px; }
p { margin: 2px 0; }
.meta { color: var(--muted); font-size: 13px; }
article { padding: 12px 0; border-bottom: 1px solid var(--line); }
a { color: var(--accent); }
.warning { color: #d32f2f; font-weight: 600; }
mark { background: var(--mark); color: inherit; }
</style>
</head>
<body>
<h1>__TITLE__</h1>
<p class="meta">__COUNT__</p>
__HITS__
</body>
</html>
"""
