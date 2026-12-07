"""每周回顾：聚合最近 7 个自然日的归档，不额外消耗模型配额。

归档来源：共享对象存储 digest/archive/*.json 优先（容器重建后本地归档会丢，
远端是事实来源），本地 data/archive/ 兜底。窗口为空时不覆盖 weekly_latest.json，
避免镜像函数「周报日期为空」校验失败。

用法：python -m jobs.weekly_digest
"""
from __future__ import annotations

import datetime
import json
import pathlib
from collections import Counter

from storage.store import atomic_write_json

ROOT = pathlib.Path(__file__).resolve().parent.parent
ARCHIVE_DIR = ROOT / "data" / "archive"
OUTPUT_PATH = ROOT / "data" / "weekly_latest.json"

CN_TZ = datetime.timezone(datetime.timedelta(hours=8))


def _cn_today() -> datetime.date:
    """按中国时区取「今天」，与生产简报日期口径一致。"""
    return datetime.datetime.now(CN_TZ).date()


def _load_archive_for_date(issue_date: str) -> dict | None:
    """单日归档：共享存储优先，本地文件兜底；任何失败返回 None 跳过该日。"""
    try:
        import app as app_module
        remote = app_module._fetch_remote_data(
            "archive", issue_date,
            validator=lambda d: (
                isinstance(d, dict) and d.get("date") == issue_date
                and isinstance(d.get("items"), list) and bool(d["items"])),
        )
    except Exception:
        remote = None
    if remote is not None:
        return remote
    path = ARCHIVE_DIR / f"{issue_date}.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return None
    if isinstance(data, dict) and isinstance(data.get("items"), list) and data["items"]:
        return data
    return None


def build_weekly_digest(days: int = 7, *, today: datetime.date | None = None) -> dict:
    """统计三态分布并保留窗口内最多 15 条真分歧，新的日期排在前面。"""
    import app as app_module

    if days < 1:
        raise ValueError("days 必须大于 0")
    reference = today or _cn_today()
    cutoff = reference - datetime.timedelta(days=days - 1)
    type_counts: Counter[str] = Counter()
    disputes: list[dict] = []
    dates: list[str] = []

    day = reference
    while day >= cutoff:
        issue_day = day
        day -= datetime.timedelta(days=1)
        data = _load_archive_for_date(issue_day.isoformat())
        if data is None:
            continue
        # 周报只聚合真实管线快照；curated/demo/fallback 可以继续单独展示，
        # 但不能混进每周真实讨论统计，也不能作为历史演进的证据。
        if (data.get("provenance") == "curated" or app_module._offsite_link_count(data)
                or data.get("source") in ("demo", "fallback")):
            continue
        if "模拟" in str(data.get("generated_at") or "") or "模拟数据" in str(data.get("notice") or ""):
            continue
        if any(isinstance(item, dict) and any(
                marker in str(item.get(field) or "")
                for field in ("question_url", "url")
                for marker in ("/question/mock-", "/answer/mock-"))
                for item in data["items"]):
            continue
        issue_date = data.get("date") or issue_day.isoformat()
        dates.append(issue_date)
        for item in data["items"]:
            if not isinstance(item, dict):
                continue
            item_type = item.get("type") or "verify"
            if item_type not in ("dispute", "consensus", "verify"):
                item_type = "verify"
            type_counts[item_type] += 1
            if item_type == "dispute":
                disputes.append({
                    "date": issue_date,
                    "title": str(item.get("title") or ""),
                    "focus": str(item.get("focus") or ""),
                    "claim_type": str(item.get("claim_type") or ""),
                    "url": str(item.get("question_url") or ""),
                })

    return {
        "dates": dates,
        "days_count": len(dates),
        "type_counts": {key: type_counts[key] for key in ("dispute", "consensus", "verify")},
        "top_disputes": disputes[:15],
    }


def main() -> int:
    weekly = build_weekly_digest()
    if not weekly["dates"]:
        print(json.dumps(
            {"ok": True, "days": 0, "skipped": "窗口为空，保留旧周报不覆盖"},
            ensure_ascii=False,
        ))
        return 0
    atomic_write_json(OUTPUT_PATH, weekly)
    print(json.dumps({"ok": True, "days": weekly["days_count"], "output": str(OUTPUT_PATH)}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
