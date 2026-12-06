"""离线简报生成与富化入口。

用法：
    python -m jobs.run_digest --mode full
    python -m jobs.run_digest --mode morning
    python -m jobs.run_digest --mode evening
    python -m jobs.run_digest --mode enrich
    python -m jobs.run_digest --mode deep

耗时调用由定时任务执行；配置 READ_ONLY_WEB=1 后，Web 请求不触发生成。
"""
from __future__ import annotations

import argparse
import json
import os


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="热榜深潜简报离线生成任务")
    parser.add_argument(
        "--mode",
        choices=("full", "morning", "evening", "enrich", "deep", "history"),
        default="full",
        help="full/morning=生成当日简报；evening=增量更新；enrich=仅补齐富化字段；deep=仅深度文章；history=仅历史脉络时间轴",
    )
    args = parser.parse_args(argv)

    if args.mode == "evening":
        os.environ.setdefault("INCREMENTAL_REFRESH", "1")

    import app  # 延迟导入，确保环境变量已就绪

    if args.mode == "enrich":
        enricher = getattr(app, "_ENRICH", None)
        if enricher is None:
            print(json.dumps({"ok": False, "error": "enrichment scheduler not installed"}, ensure_ascii=False))
            return 1
        report = enricher.run_once()
        succeeded = bool(report and report.written_back)
        print(json.dumps({
            "ok": succeeded,
            "mode": args.mode,
            "report": report.to_dict() if report else None,
        }, ensure_ascii=False, default=str))
        return 0 if succeeded else 1

    if args.mode == "deep":
        # 裁决 2：--mode deep 受 DEEP_ARTICLE_ENABLED 门控；关闭是正常态，退出码 0。
        if os.environ.get("DEEP_ARTICLE_ENABLED", "0") != "1":
            print(json.dumps({"ok": True, "mode": "deep", "skipped": "disabled"}, ensure_ascii=False))
            return 0
        deep = getattr(app, "_DEEP_ARTICLE", None)
        if deep is None:
            from backend.deep_article import install as install_deep_article
            deep = install_deep_article(app)
        report = deep.run_once()
        print(json.dumps({
            "ok": True,
            "mode": "deep",
            "report": report.to_dict() if report else None,
        }, ensure_ascii=False))
        return 0

    if args.mode == "history":
        # 历史脉络时间轴受 HISTORY_TIMELINE_ENABLED 门控；关闭是正常态，退出码 0。
        if os.environ.get("HISTORY_TIMELINE_ENABLED", "0") != "1":
            print(json.dumps({"ok": True, "mode": "history", "skipped": "disabled"}, ensure_ascii=False))
            return 0
        hist = getattr(app, "_HISTORY_TIMELINE", None)
        if hist is None:
            from backend.history_timeline import install as install_history_timeline
            hist = install_history_timeline(app)
        report = hist.run_once()
        print(json.dumps({
            "ok": True,
            "mode": "history",
            "report": report.to_dict() if report else None,
        }, ensure_ascii=False))
        return 0

    brief = app.generate_and_cache()
    items = brief.get("items") or []
    ok_count = app._count_ok(brief)
    # 深度文章钩子（与生产 _scheduled_digest_job 同款门控；失败不影响简报结果）
    deep_report = None
    if os.environ.get("DEEP_ARTICLE_ENABLED", "0") == "1":
        deep = getattr(app, "_DEEP_ARTICLE", None)
        if deep is not None:
            try:
                report = deep.run_once()
                deep_report = report.to_dict() if report else None
                brief = app.load_today_cache() or brief
                items = brief.get("items") or []
                ok_count = app._count_ok(brief)
            except Exception as exc:
                print(json.dumps({"deep_article_error": str(exc)[:200]}, ensure_ascii=False))
    # 历史脉络时间轴钩子（独立开关；严格预算快速让步，失败不影响简报结果）
    hist_report = None
    if os.environ.get("HISTORY_TIMELINE_ENABLED", "0") == "1":
        hist = getattr(app, "_HISTORY_TIMELINE", None)
        if hist is not None:
            try:
                hreport = hist.run_once()
                hist_report = hreport.to_dict() if hreport else None
                brief = app.load_today_cache() or brief
                items = brief.get("items") or []
                ok_count = app._count_ok(brief)
            except Exception as exc:
                print(json.dumps({"history_timeline_error": str(exc)[:200]}, ensure_ascii=False))
    print(json.dumps({
        "ok": ok_count > 0,
        "mode": args.mode,
        "date": brief.get("date"),
        "total_items": len(items),
        "ok_items": ok_count,
        "deep_article": deep_report,
        "history_timeline": hist_report,
    }, ensure_ascii=False))
    return 0 if ok_count > 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
