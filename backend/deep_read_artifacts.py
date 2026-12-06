"""Return one internally consistent, reviewed bundle; never mix stale topic files."""
from __future__ import annotations

import json
import re
from pathlib import Path

from .deep_read_publications import public_deep_read, timeline_index_topic, timeline_topic
from .deep_read_read import valid_timeline


def artifacts(directory: str | Path) -> list[dict]:
    root = Path(directory)
    try:
        timeline = json.loads((root / "timeline.json").read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return []
    if not valid_timeline(timeline):
        return []
    manifest = {topic["topic_key"]: topic for topic in timeline["topics"]}
    result = [{"key": "digest/deep_read/timeline.json", "payload": timeline}]
    for key in sorted(manifest):
        if not re.fullmatch(r"[A-Za-z0-9._-]{1,128}", key):
            return []
        try:
            payload = json.loads((root / f"{key}.json").read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError):
            return []
        # A timeline containing a stale, missing or rejected topic is not publishable.
        if not public_deep_read(payload) or payload["topic"]["topic_key"] != key:
            return []
        expected = timeline_index_topic(payload) if manifest[key].get("index_only") else timeline_topic(payload)
        if expected != manifest[key]:
            return []
        result.append({"key": f"digest/deep_read/{key}.json", "payload": payload})
    return result
