"""Unambiguous question-ID association between brief items and reviewed topics."""
from __future__ import annotations

import re
from typing import Any

from .archive_occurrences import question_id_from

SAFE_TOPIC_KEY = re.compile(r"[A-Za-z0-9._-]{1,128}")


def topic_question_index(timeline: dict) -> dict[str, str]:
    owners: dict[str, set[str]] = {}
    topics = timeline.get("topics") if isinstance(timeline, dict) else []
    if not isinstance(topics, list):
        return {}
    for topic in topics:
        if not isinstance(topic, dict):
            continue
        key = str(topic.get("topic_key") or "")
        review = topic.get("provenance", {}).get("final_review", {})
        if not SAFE_TOPIC_KEY.fullmatch(key) or review.get("decision") != "pass" or review.get("issues") != []:
            continue
        values = topic.get("question_ids", topic.get("topic", {}).get("question_ids", []))
        if not isinstance(values, list):
            continue
        for value in values:
            question_id = str(value or "").strip()
            if question_id.isdigit():
                owners.setdefault(question_id, set()).add(key)
    return {question_id: next(iter(keys)) for question_id, keys in owners.items() if len(keys) == 1}


def backfill_brief_topic_keys(brief: dict, timeline: dict) -> dict:
    """Mutate only items with a unique reviewed question-ID match; never use titles."""
    index = topic_question_index(timeline)
    matched = 0
    items = brief.get("items") if isinstance(brief, dict) else []
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, dict):
            continue
        question_id = question_id_from(item.get("question_url"))
        topic_key = index.get(question_id)
        if topic_key and item.get("topic_key") != topic_key:
            item["topic_key"] = topic_key
            matched += 1
    return {"matched": matched, "question_ids": len(index)}
