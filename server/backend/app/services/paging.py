"""Size-bounded paging of conversation messages.

A DataChannel message has a hard size limit negotiated by the peers (commonly 256 KiB), and a
JSON-RPC response must fit in one message. Pages are therefore cut by count *and* by encoded
size, newest first, so the client always receives the most recent part of a conversation and
can ask for older pages with `before`.
"""

from __future__ import annotations

import json

PAGE_BUDGET_BYTES = 160 * 1024     # leaves headroom under 256 KiB for the envelope and other fields
TRUNCATION_NOTE = "\n\n…（內容過長，已截斷）"


def encoded_size(obj) -> int:
    return len(json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def _shrink(message: dict, budget: int) -> dict:
    """Make one oversized message fit the budget: trim reasoning first, then content."""
    m = dict(message)
    for field in ("reasoning", "content"):
        overflow = encoded_size(m) - budget
        if overflow <= 0:
            break
        text = m.get(field) or ""
        keep = max(0, len(text) - overflow // 3 - 64)     # ≤3 bytes per char in UTF-8 (CJK)
        if keep < len(text):
            m[field] = text[:keep] + TRUNCATION_NOTE
            m["truncated"] = True
    return m


def page_messages(newest_first: list[dict], limit: int, budget: int = PAGE_BUDGET_BYTES) -> tuple[list[dict], bool]:
    """Take messages from newest to oldest until `limit` or `budget` is reached.

    `newest_first` may hold one row more than `limit` so that "more exists" can be detected.
    Returns the page in chronological order and whether older messages remain.
    """
    page: list[dict] = []
    used = 0
    for i, message in enumerate(newest_first):
        size = encoded_size(message)
        if page and (len(page) >= limit or used + size > budget):
            return list(reversed(page)), True
        if size > budget:
            message = _shrink(message, budget)
            size = encoded_size(message)
        page.append(message)
        used += size
    return list(reversed(page)), False
