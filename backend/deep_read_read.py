"""Read-only deep-read JSON loader; the database is never on the request path."""
from __future__ import annotations

import json
import re
from typing import Any

from .deep_read_publications import public_deep_read


def valid_timeline(data: Any) -> bool:
    if not (isinstance(data, dict) and data.get("schema_version") == "deep_read_timeline.v1"
            and isinstance(data.get("topics"), list)
            and data.get("topic_count") == len(data["topics"])):
        return False
    keys = [topic.get("topic_key") for topic in data["topics"] if isinstance(topic, dict)]
    return bool(
        len(keys) == len(data["topics"]) and len(set(keys)) == len(keys)
        and all(isinstance(key, str) and re.fullmatch(r"[A-Za-z0-9._-]{1,128}", key)
                for key in keys)
        and all(public_deep_read(topic) and topic["topic"]["topic_key"] == topic["topic_key"]
                for topic in data["topics"])
    )


def empty_timeline() -> dict:
    return {
        "schema_version": "deep_read_timeline.v1", "generated_at": "",
        "topic_count": 0, "topics": [],
        "time_policy": "未知时间保持 null；编辑时间不等于事件发生时间",
    }


def load_timeline(api: Any) -> dict:
    data = api._fetch_remote_data("deep_read_timeline", validator=valid_timeline)
    if data is None:
        try:
            candidate = json.loads((api.DATA_DIR / "deep_read" / "timeline.json").read_text(encoding="utf-8"))
            data = candidate if valid_timeline(candidate) else None
        except (OSError, UnicodeError, json.JSONDecodeError):
            data = None
    return data or empty_timeline()


def load_topic(api: Any, topic_key: str) -> dict | None:
    if not re.fullmatch(r"[A-Za-z0-9._-]{1,128}", topic_key):
        return None
    data = api._fetch_remote_data("deep_read_topic", topic_key, validator=public_deep_read)
    if data is None:
        try:
            candidate = json.loads((api.DATA_DIR / "deep_read" / f"{topic_key}.json").read_text(encoding="utf-8"))
            data = candidate if public_deep_read(candidate) else None
        except (OSError, UnicodeError, json.JSONDecodeError):
            data = None
    if not isinstance(data, dict) or data["topic"]["topic_key"] != topic_key:
        return None
    return data
