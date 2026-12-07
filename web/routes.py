"""Flask Web 路由。业务对象通过 app_module 运行时解析，保留 monkey-patch 兼容性。"""
from __future__ import annotations

import hmac
import json
import os
from typing import Any

from flask import Response, jsonify, request, send_file, send_from_directory


NO_STORE_HEADERS = {
    "Cache-Control": "no-store, max-age=0",
    "X-Content-Type-Options": "nosniff",
}


def _javascript(name: str, payload: str) -> Response:
    return Response(
        f"window.{name} = {payload};",
        mimetype="application/javascript",
        headers=dict(NO_STORE_HEADERS),
    )


def register_routes(flask_app, api: Any) -> None:
    """注册全部 Web endpoint；api 是 app.py 模块，不在导入期绑定业务函数。"""

    def job_response(payload: dict, status: int = 200):
        resp = jsonify(payload)
        resp.headers["Cache-Control"] = "no-store, max-age=0"
        resp.headers["X-Content-Type-Options"] = "nosniff"
        return resp, status

    def job_token_ok() -> bool:
        token = api.JOB_TRIGGER_TOKEN
        if not token:
            return False
        expected = f"Bearer {token}"
        provided = request.headers.get("Authorization", "")
        return hmac.compare_digest(provided.encode("utf-8"), expected.encode("utf-8"))

    @flask_app.route("/")
    def index():
        return send_file(api.INDEX_PATH)

    @flask_app.route("/assets/<path:filename>")
    def assets(filename):
        resp = send_from_directory(api.DEMO_DIR / "assets", filename)
        lower = filename.lower()
        for ext, mime in ((".webp", "image/webp"), (".png", "image/png"),
                          (".gif", "image/gif"), (".jpg", "image/jpeg"),
                          (".jpeg", "image/jpeg"), (".woff2", "font/woff2")):
            if lower.endswith(ext):
                resp.headers["Content-Type"] = mime
                break
        return resp

    @flask_app.route("/healthz")
    def healthz():
        """只读探活与运维指标；不触发任何生成、富化或写操作。"""
        secret_ok = bool(api.ZHIHU_ACCESS_SECRET) or api.MOCK_MODE
        payload = {
            "status": "ok" if secret_ok else "degraded",
            "secret_configured": secret_ok,
            "gen_budget_seconds": api.GEN_BUDGET_SECONDS,
            "enrich_budget_seconds": api.ENRICH_BUDGET_SECONDS,
        }
        if os.environ.get("HEALTHZ_VERBOSE", "0") == "1":
            age = api.cache_age_seconds()
            cached = api.load_today_cache() or {}
            cached_items = cached.get("items") if isinstance(cached, dict) else None
            if not isinstance(cached_items, list):
                cached_items = []
            cached_items = [it for it in cached_items if isinstance(it, dict)]
            with api._STATE_LOCK:
                job_state = dict(api._JOB_STATE)
            payload.update({
                "date": api.today_str(),
                "has_today_cache": age is not None,
                "cache_age_sec": None if age is None else int(age),
                "refreshing": api._refresh_active(),
                "job_running": bool(job_state.get("running")),
                "job_mode": job_state.get("mode", ""),
                "job_finished_at": job_state.get("finished_at", ""),
                "job_enrichment": job_state.get("enrichment"),
                "cooldown_remaining": api._refresh_retry_after(),
                "zhida_calls_today": api._QUOTA.used("zhida"),
                "zhida_daily_limit": api.QUOTA_LIMITS["zhida"],
                "kimi_calls_today": api._QUOTA.used("kimi"),
                "kimi_daily_limit": api.QUOTA_LIMITS.get("kimi", 0),
                "enriched_count": sum(1 for it in cached_items
                                      if it.get("punch") or it.get("vote") or it.get("lou")),
                "crosscheck_count": sum(1 for it in cached_items if it.get("crosscheck")),
                "cross_platform_count": sum(1 for it in cached_items if it.get("cross_platform")),
                "field_coverage": api._field_coverage(cached),
                "punch_count": sum(1 for it in cached_items if it.get("punch")),
                "lou_count": sum(1 for it in cached_items if it.get("lou")),
                "web_evidence_found_count": sum(
                    1 for it in cached_items
                    if isinstance(it.get("web_evidence"), dict)
                    and it["web_evidence"].get("status") == "found"),
                "web_search_calls_today": api._QUOTA.used("web_search"),
                "web_search_daily_limit": api.QUOTA_LIMITS.get("web_search", 0),
                "gap_link_found_count": sum(1 for it in cached_items if it.get("gap_link")),
                "gap_link_eligible_count": sum(
                    1 for it in cached_items
                    if str(it.get("gap") or "") not in ("", api.EMPTY_GAP)
                    and api._GAP_NO_MATERIAL not in str(it.get("gap") or "")
                    and it.get("background") != api.NO_BACKGROUND),
            })
            deep_read = job_state.get("deep_read")
            deep_read = deep_read if isinstance(deep_read, dict) else {}
            from backend.deep_read_pipeline import DEEP_READ_PIPELINE_VERSION
            pipeline = getattr(api, "_DEEP_READ", None)
            reviewer = getattr(pipeline, "reviewer", None)
            payload["deep_read"] = {
                "enabled": pipeline is not None,
                "pipeline_version": DEEP_READ_PIPELINE_VERSION,
                "request_timeout_seconds": getattr(reviewer, "timeout", None),
                "thinking_disabled": getattr(reviewer, "disable_thinking", None),
                "last_run_audited_count": deep_read.get("audited", 0),
                "last_run_published_count": deep_read.get("published", 0),
                "last_run_rejected_count": deep_read.get("rejected", 0),
                "last_run_failed_count": deep_read.get("failed", 0),
                "last_run_timeline_topic_count": deep_read.get("timeline_topics", 0),
                "last_run_finished_at": job_state.get("finished_at", ""),
                "last_run_available": bool(deep_read),
            }
            enricher = getattr(api, "_ENRICH", None)
            if enricher is not None:
                try:
                    payload.update(enricher.health())
                except Exception as exc:
                    payload["enrichment_health_error"] = str(exc)[:120]
            deep = getattr(api, "_DEEP_ARTICLE", None)
            if deep is not None:
                try:
                    payload["deep_article"] = deep.health()
                except Exception as exc:
                    payload["deep_article_health_error"] = str(exc)[:120]
            hist = getattr(api, "_HISTORY_TIMELINE", None)
            if hist is not None:
                try:
                    payload["history_timeline"] = hist.health()
                except Exception as exc:
                    payload["history_timeline_health_error"] = str(exc)[:120]
        return Response(
            json.dumps(payload, ensure_ascii=False),
            mimetype="application/json",
            headers=dict(NO_STORE_HEADERS),
        )

    @flask_app.route("/jobs/daily", methods=["POST"])
    def trigger_daily_job():
        """受保护的离线生成/补富化入口：立即返回 202，长耗时在线程内完成。"""
        if not job_token_ok():
            return job_response({"ok": False, "error": "unauthorized"}, 401)
        if not (api.ZHIHU_ACCESS_SECRET or api.MOCK_MODE):
            return job_response({"ok": False, "error": "generation secret is not configured"}, 503)
        payload = request.get_json(silent=True) or {}
        if not isinstance(payload, dict):
            return job_response({"ok": False, "error": "invalid JSON body"}, 400)
        enrich_only = payload.get("enrichOnly") is True
        trigger_source = "manual" if payload.get("manual") is True else "scheduled"
        scheduled_for = payload.get("scheduledFor")
        if not isinstance(scheduled_for, str) or len(scheduled_for) > 80:
            scheduled_for = None
        with api._STATE_LOCK:
            if api._JOB_STATE.get("running"):
                return job_response({"ok": True, "running": True, "started": False}, 202)
        try:
            api.threading.Thread(
                target=lambda enrich_only=enrich_only: api._scheduled_digest_job(
                    enrich_only=enrich_only, trigger_source=trigger_source,
                    scheduled_for=scheduled_for), daemon=True).start()
            return job_response({"ok": True, "running": True, "started": True}, 202)
        except Exception as exc:
            return job_response({"ok": False, "error": str(exc)[:300]}, 500)

    @flask_app.route("/jobs/daily/result", methods=["GET"])
    def daily_job_result():
        if not job_token_ok():
            return job_response({"ok": False, "error": "unauthorized"}, 401)
        with api._STATE_LOCK:
            state = dict(api._JOB_STATE)
        if state.get("running"):
            return job_response({
                "ok": False, "running": True, "error": "",
                "date": state.get("date", ""), "mode": state.get("mode", ""),
                "run_id": state.get("run_id", ""),
            }, 202)
        if not state.get("ok"):
            return job_response({
                "ok": False, "running": False,
                "error": state.get("error", "unknown job failure"),
                "finished_at": state.get("finished_at", ""),
                "mode": state.get("mode", ""), "run_id": state.get("run_id", ""),
            }, 500)
        return job_response({
            "ok": True,
            "running": False,
            "date": state.get("date", ""),
            "mode": state.get("mode", ""),
            "run_id": state.get("run_id", ""),
            "finished_at": state.get("finished_at", ""),
            "ok_items": api._count_ok(state.get("brief") or {}),
            "brief": state.get("brief"),
            "weekly": state.get("weekly"),
            "archive": state.get("archive"),
            "timeline": state.get("timeline"),
            "quota": state.get("quota"),
            "enrichment": state.get("enrichment"),
            "generation": state.get("generation"),
            "deep_article": state.get("deep_article"),
            "deep_read": state.get("deep_read"),
            "history_timeline": state.get("history_timeline"),
        })

    def state_report_response(result: dict):
        result = result if isinstance(result, dict) else {}
        return job_response({
            "ok": True,
            "state_reported": bool(result.get("reported")),
            "state_error": str(result.get("error") or "")[:300],
            "associated": result.get("associated"),
            "snapshot_id": result.get("snapshot_id"),
            "mirror_id": result.get("mirror_id"),
        })

    @flask_app.route("/jobs/publication", methods=["POST"])
    def publication_state_report():
        """上传函数逐对象回报；状态失败只影响审计结果，不回滚已上传 JSON。"""
        if not job_token_ok():
            return job_response({"ok": False, "error": "unauthorized"}, 401)
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict) or not str(payload.get("runId") or ""):
            return job_response({"ok": False, "error": "runId and JSON object are required"}, 400)
        return state_report_response(api._RUN_STATE.record_publication(payload))

    @flask_app.route("/jobs/mirror", methods=["POST"])
    def mirror_state_report():
        """独立镜像任务回报；允许无对应快照的、明确标记的验证/失败记录。"""
        if not job_token_ok():
            return job_response({"ok": False, "error": "unauthorized"}, 401)
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            return job_response({"ok": False, "error": "invalid JSON body"}, 400)
        return state_report_response(api._RUN_STATE.record_mirror(payload))

    @flask_app.route("/data.js")
    def data_js():
        try:
            brief = api.get_brief()
        except Exception as exc:
            api._log(f"/data.js 生成异常，输出最小兜底：{exc}")
            brief = api.load_fallback()
        payload = api._js_safe_json(json.dumps(brief, ensure_ascii=False))
        return _javascript("BRIEF_DATA", payload)

    @flask_app.route("/timeline.js")
    def timeline_js():
        """优先读取远程时间线；失败或未配置时回落本地文件/空结构。"""
        empty = {
            "generated_at": "", "archive_files": 0, "tracked_days": 0,
            "missing_dates": [], "topics": [],
        }
        remote_url = api.TIMELINE_REMOTE_URL.strip()
        data = api._fetch_remote_timeline(remote_url) if remote_url else None
        if data is None:
            try:
                local_data = json.loads(
                    (api.DATA_DIR / "topic_timeline.json").read_text(encoding="utf-8"))
                if not (isinstance(local_data, dict) and isinstance(local_data.get("topics"), list)):
                    raise ValueError("topic_timeline.json 顶层结构无效")
                data = local_data
            except Exception as exc:
                api._log(f"/timeline.js 文件不可用，安全回落空结构：{exc}")
                data = empty
        payload = api._js_safe_json(json.dumps(data, ensure_ascii=False))
        return _javascript("TIMELINE_DATA", payload)

    @flask_app.route("/archive/<issue_date>/")
    def archive_index(issue_date):
        if api.load_archive(issue_date) is None:
            return api.archive_not_found()
        return send_file(api.INDEX_PATH)

    @flask_app.route("/archive/<issue_date>/data.js")
    def archive_data_js(issue_date):
        data = api.load_archive(issue_date)
        if data is None:
            return api.archive_not_found()
        payload = api._js_safe_json(json.dumps(data, ensure_ascii=False))
        return _javascript("BRIEF_DATA", payload)

    @flask_app.route("/archive/<issue_date>/timeline.js")
    def archive_timeline_js(issue_date):
        if api.load_archive(issue_date) is None:
            return api.archive_not_found()
        return timeline_js()

    @flask_app.route("/archive/<issue_date>/assets/<path:filename>")
    def archive_assets(issue_date, filename):
        if api.load_archive(issue_date) is None:
            return api.archive_not_found()
        return assets(filename)

    @flask_app.route("/showcase/")
    def showcase_index():
        return send_file(api.INDEX_PATH)

    @flask_app.route("/showcase/data.js")
    def showcase_data_js():
        data = api.load_showcase()
        payload = "null" if data is None else api._js_safe_json(
            json.dumps(data, ensure_ascii=False))
        return _javascript("BRIEF_DATA", payload)

    @flask_app.route("/showcase/timeline.js")
    def showcase_timeline_js():
        return timeline_js()

    @flask_app.route("/showcase/assets/<path:filename>")
    def showcase_assets(filename):
        return assets(filename)

    @flask_app.route("/weekly/data.js")
    def weekly_data_js():
        """每周聚合只读接口：共享 JSON → 本地缓存 → 动态聚合。"""
        data = api._fetch_remote_data(
            "weekly",
            validator=lambda d: (
                isinstance(d, dict) and isinstance(d.get("dates"), list)
                and isinstance(d.get("type_counts"), dict)
                and isinstance(d.get("top_disputes"), list)
            ),
        )
        weekly_path = api.DATA_DIR / "weekly_latest.json"
        if data is None:
            try:
                if weekly_path.is_file():
                    candidate = json.loads(weekly_path.read_text(encoding="utf-8"))
                    if isinstance(candidate, dict) and isinstance(candidate.get("dates"), list) \
                            and isinstance(candidate.get("type_counts"), dict) \
                            and isinstance(candidate.get("top_disputes"), list):
                        data = candidate
            except (OSError, UnicodeError, json.JSONDecodeError) as exc:
                api._log(f"/weekly/data.js 缓存不可用，改为动态聚合：{exc}")
        if data is None:
            from jobs.weekly_digest import build_weekly_digest
            data = build_weekly_digest()
        payload = api._js_safe_json(json.dumps(data, ensure_ascii=False))
        return _javascript("WEEKLY_DATA", payload)

    def deep_read_json(data, status=200):
        return Response(
            json.dumps(data, ensure_ascii=False), status=status,
            mimetype="application/json", headers=dict(NO_STORE_HEADERS),
        )

    @flask_app.route("/deep-read/timeline.js")
    def deep_read_timeline_js():
        from backend.deep_read_read import load_timeline
        # 独立 HTML/file:// 需要完整快照；普通站点 JSON 使用轻量索引并懒加载详情。
        data = load_timeline(api, full=True)
        payload = api._js_safe_json(json.dumps(data, ensure_ascii=False))
        return _javascript("DEEP_READ_TIMELINE_DATA", payload)

    @flask_app.route("/deep-read/timeline.json")
    def deep_read_timeline_json():
        from backend.deep_read_read import load_timeline
        return deep_read_json(load_timeline(api))

    @flask_app.route("/deep-read/<topic_key>.json")
    def deep_read_topic_json(topic_key):
        from backend.deep_read_read import load_topic
        data = load_topic(api, topic_key)
        if data is None:
            return deep_read_json({"error": "reviewed deep-read topic not found"}, 404)
        return deep_read_json(data)
