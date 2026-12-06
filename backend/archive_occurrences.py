"""Derive honest hot-list appearances from real daily archive snapshots."""
from __future__ import annotations

import datetime as dt
import json
import re
from pathlib import Path
from typing import Any, Iterable

QUESTION_RE = re.compile(r"/question/(\d+)")
DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")
VALID_TYPES = {"dispute", "consensus", "verify"}


def question_id_from(value: Any) -> str:
    match = QUESTION_RE.search(str(value or ""))
    return match.group(1) if match else ""


def real_archive(data: Any, issue_date: str) -> bool:
    if not isinstance(data, dict) or data.get("date") != issue_date:
        return False
    if data.get("provenance") == "curated" or data.get("source") in ("demo", "fallback"):
        return False
    if "模拟" in str(data.get("generated_at") or "") or "模拟数据" in str(data.get("notice") or ""):
        return False
    items = data.get("items")
    if not isinstance(items, list):
        return False
    return not any(isinstance(item, dict) and any(
        marker in str(item.get(field) or "")
        for field in ("question_url", "url")
        for marker in ("/question/mock-", "/answer/mock-")
    ) for item in items)


def _rank(item: dict) -> int | None:
    value = item.get("rank")
    if isinstance(value, bool):
        return None
    try:
        rank = int(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return rank if rank > 0 else None


def _hot_text(item: dict) -> str | None:
    for key in ("hot_text", "heat_text", "hot_value", "heat", "hot"):
        value = item.get(key)
        if isinstance(value, (str, int, float)) and not isinstance(value, bool) and str(value).strip():
            return str(value).strip()
    return None


def collect_occurrences(archive_dir: str | Path, question_ids: Iterable[Any]) -> list[dict]:
    """Return one best-ranked entry per date, ordered from old to new.

    Unknown hot text stays null. Only a question ID can associate an archive item;
    title similarity is deliberately not used as historical evidence.
    """
    wanted = {str(value).strip() for value in question_ids if str(value or "").strip()}
    if not wanted:
        return []
    by_date: dict[str, dict] = {}
    root = Path(archive_dir)
    try:
        paths = sorted(root.glob("*.json"))
    except OSError:
        return []
    for path in paths:
        issue_date = path.stem
        if not DATE_RE.fullmatch(issue_date):
            continue
        try:
            dt.date.fromisoformat(issue_date)
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, ValueError, json.JSONDecodeError):
            continue
        if not real_archive(data, issue_date):
            continue
        for item in data["items"]:
            if not isinstance(item, dict) or question_id_from(item.get("question_url")) not in wanted:
                continue
            rank = _rank(item)
            candidate = {
                "date": issue_date,
                "rank": rank,
                "hot_text": _hot_text(item),
                "type": item.get("type") if item.get("type") in VALID_TYPES else "verify",
                "claim_type": str(item.get("claim_type") or ""),
                "archive_url": f"/archive/{issue_date}/",
            }
            current = by_date.get(issue_date)
            if current is None or (rank is not None and (current["rank"] is None or rank < current["rank"])):
                by_date[issue_date] = candidate
    return [by_date[key] for key in sorted(by_date)]
