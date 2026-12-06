"""Phase 2 Zhihu search archival and deterministic topic/event persistence.

Only exact source identities are merged deterministically.  Embedding recall
creates proposed candidate links and never changes topic/event membership.
All values are rendered as SQL literals; identifiers and templates are fixed.
"""
from __future__ import annotations

import copy
import datetime as dt
import hashlib
import json
import math
import re
from typing import Any
from urllib.parse import urlparse

from .cloudbase_state import CloudBaseSqlTransport, render_sql
from .run_state import canonical_bytes, sha256_json

CN_TZ = dt.timezone(dt.timedelta(hours=8))
QUESTION_RE = re.compile(r"/question/(\d+)")
ANSWER_RE = re.compile(r"/answer/(\d+)")


def utc_now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat()


def clean_text(value: Any) -> str:
    return str(value).strip() if value is not None else ""


def normalized_title(value: Any) -> str:
    return re.sub(r"\s+", " ", clean_text(value)).casefold()


def http_url(value: Any) -> str | None:
    text = clean_text(value)
    try:
        parsed = urlparse(text)
    except ValueError:
        return None
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        return None
    return text


def identity_url(value: Any) -> str | None:
    url = http_url(value)
    if not url:
        return None
    parsed = urlparse(url)
    return f"{parsed.scheme.lower()}://{parsed.netloc.lower()}{parsed.path.rstrip('/')}"


def first_value(item: dict, names: tuple[str, ...]) -> Any:
    for name in names:
        if item.get(name) not in (None, ""):
            return item[name]
    return None


def optional_int(value: Any) -> int | None:
    if value in (None, "") or isinstance(value, bool):
        return None
    try:
        number = int(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if number >= 0 else None


def parse_source_time(value: Any) -> dict[str, str | None]:
    """Parse a source's own timestamp; callers must not treat it as occurrence time."""
    if value in (None, ""):
        return {"at": None, "on": None, "precision": "unknown"}
    parsed: dt.datetime | None = None
    precision = "second"
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        try:
            stamp = float(value)
            if abs(stamp) > 10_000_000_000:
                stamp /= 1000
            parsed = dt.datetime.fromtimestamp(stamp, dt.timezone.utc)
        except (ValueError, OverflowError, OSError):
            return {"at": None, "on": None, "precision": "unknown"}
    else:
        text = clean_text(value)
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
            try:
                parsed = dt.datetime.strptime(text, fmt).replace(tzinfo=CN_TZ)
                precision = "second" if fmt.endswith("%S") else "minute"
                break
            except ValueError:
                pass
        if parsed is None:
            try:
                if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
                    day = dt.date.fromisoformat(text)
                    return {"at": None, "on": day.isoformat(), "precision": "day"}
                parsed = dt.datetime.fromisoformat(text.replace("Z", "+00:00"))
                precision = "second" if re.search(r"\d{2}:\d{2}:\d{2}", text) else "minute"
            except ValueError:
                return {"at": None, "on": None, "precision": "unknown"}
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=CN_TZ)
    return {
        "at": parsed.isoformat(),
        "on": parsed.astimezone(CN_TZ).date().isoformat(),
        "precision": precision,
    }


def normalize_item(item: dict, position: int) -> dict[str, Any]:
    url = http_url(first_value(item, ("Url", "URL", "url", "QuestionUrl", "question_url")))
    question_id = clean_text(first_value(item, ("QuestionId", "QuestionID", "question_id")))
    answer_id = clean_text(first_value(item, ("AnswerId", "AnswerID", "answer_id")))
    if url:
        question_id = question_id or (QUESTION_RE.search(url).group(1) if QUESTION_RE.search(url) else "")
        answer_id = answer_id or (ANSWER_RE.search(url).group(1) if ANSWER_RE.search(url) else "")
    payload_hash = sha256_json(item)
    canonical = identity_url(url)
    # 存储规范化 URL（剥离 utm_* 等跟踪参数）：同一链接不同参数不再产生无法匹配的碎片，
    # 原始 URL 完整保留在 raw_payload 中。
    url = canonical or url
    if answer_id:
        item_key = "answer:" + answer_id
    elif question_id:
        item_key = "question:" + question_id
    elif canonical:
        item_key = "url:" + canonical
    else:
        item_key = "payload:" + payload_hash
    updated = parse_source_time(first_value(item, ("EditTime", "UpdatedAt", "updated_at")))
    return {
        "position": position,
        "item_key": item_key,
        "question_id": question_id or None,
        "answer_id": answer_id or None,
        "title": clean_text(first_value(item, ("Title", "title", "QuestionTitle"))),
        "url": url,
        "content_text": clean_text(first_value(item, ("ContentText", "content_text", "Excerpt"))),
        "author_name": clean_text(first_value(item, ("AuthorName", "author_name"))) or None,
        "vote_up_count": optional_int(first_value(item, ("VoteUpCount", "vote_up_count"))),
        "authority_level": clean_text(first_value(item, ("AuthorityLevel", "authority_level"))) or None,
        "source_updated_at": updated["at"],
        "source_updated_on": updated["on"],
        "source_time_precision": updated["precision"],
        "raw_payload": copy.deepcopy(item),
        "raw_payload_sha256": payload_hash,
    }


def embedding_input(item: dict) -> str:
    text = item["title"] + "\n" + item["content_text"]
    return text.strip()[:2000] or item["item_key"][:2000]


def vector_sql_value(vector: list[float] | None) -> str | None:
    if vector is None:
        return None
    if len(vector) != 1024 or any(not math.isfinite(float(value)) for value in vector):
        raise ValueError("a finite 1024-dimensional vector is required")
    return "[" + ",".join(format(float(value), ".17g") for value in vector) + "]"


def viewpoint_key_for(topic_key: str, label: str, claim: str) -> str:
    """viewpoint 键的唯一计算入口：持久化与候选合成必须复用同一实现。"""
    return "view-" + hashlib.sha256(canonical_bytes({
        "topic_key": topic_key, "label": label, "claim": claim,
    })).hexdigest()[:24]


def _topic_identity(item: dict) -> str:
    """话题归属键：与单条素材键（item_key）分离，决定归并粒度。

    同一问题的所有回答共享 question 归属，不再逐回答裂变成孤立 topic；
    专栏等无 question_id 的按规范化 URL 归并；两者都缺时按载荷哈希归并。
    """
    if item["question_id"]:
        return "question:" + item["question_id"]
    if item["answer_id"]:
        return "answer:" + item["answer_id"]
    canonical = identity_url(item["url"])
    if canonical:
        return "url:" + canonical
    return "payload:" + item["raw_payload_sha256"]


class ZhihuTopicArchive:
    """CloudBase PostgreSQL implementation of the Phase 2 ingestion contract."""

    def __init__(self, transport: CloudBaseSqlTransport, *, embedder: Any = None,
                 logger: Any = None, link_reviewer: Any = None,
                 ai_link_max_per_capture: int = 3) -> None:
        self.transport = transport
        self.embedder = embedder
        self.link_reviewer = link_reviewer
        self.ai_link_max_per_capture = max(0, min(10, int(ai_link_max_per_capture)))
        self.log = logger or (lambda _message: None)

    def _query(self, template: str, params: tuple | list = ()) -> list[dict]:
        rows = self.transport.query(render_sql(template, params))
        if not isinstance(rows, list):
            raise RuntimeError("CloudBase query transport returned a non-list result")
        return rows

    def _write(self, statements: list[str]) -> None:
        if not statements:
            return
        if hasattr(self.transport, "execute_statements"):
            self.transport.execute_statements(statements)
            return
        self.transport.execute("BEGIN;" + "".join(
            statement.rstrip().rstrip(";") + ";" for statement in statements
        ) + "COMMIT;")

    @staticmethod
    def _find_template(method: str) -> tuple[str, Any]:
        templates = {
            "exact_question": ("ri.question_id=%s", "question_id"),
            "exact_answer": ("ri.answer_id=%s", "answer_id"),
            "exact_url": ("ri.url=%s", "url"),
            "exact_payload": ("ri.raw_payload_sha256=%s", "raw_payload_sha256"),
        }
        return templates[method]

    def _existing_event(self, item: dict) -> tuple[str, str, str] | None:
        methods = []
        if item["question_id"]:
            methods.append("exact_question")
        if item["answer_id"]:
            methods.append("exact_answer")
        if item["url"]:
            methods.append("exact_url")
        if not methods:
            methods.append("exact_payload")
        for method in methods:
            condition, field = self._find_template(method)
            if method == "exact_url":
                # 规范化匹配：新数据存 identity_url（去参数）；同时兼容迁移前
                # 残留的带 utm_* 参数原始 URL，同链接不再因参数差异无法归并。
                canonical = identity_url(item["url"])
                values = [canonical] if canonical else []
                if item["url"] and item["url"] != canonical:
                    values.append(item["url"])
                if not values:
                    continue
                condition = "ri.url IN (" + ",".join(["%s"] * len(values)) + ")"
            else:
                values = [item[field]]
            rows = self._query(
                "SELECT e.identity_key,t.topic_key FROM digest.topic_events e "
                "JOIN digest.event_sources es ON es.event_id=e.id "
                "JOIN digest.raw_search_items ri ON ri.id=es.raw_search_item_id "
                "JOIN digest.topics t ON t.id=e.topic_id "
                f"WHERE {condition} ORDER BY e.id LIMIT 1",
                values,
            )
            if rows:
                return rows[0]["identity_key"], rows[0]["topic_key"], method
        return None

    def capture(self, payload: dict, *, query: str, count: int,
                ingest_key: str | None = None, captured_at: str | None = None,
                acceptance_only: bool = False, details: dict | None = None,
                anchor_question_id: str | None = None,
                anchor_title: str | None = None) -> dict:
        if not isinstance(payload, dict):
            raise ValueError("search Data payload must be an object")
        query = clean_text(query)
        if not query or isinstance(count, bool) or not isinstance(count, int) or count <= 0:
            raise ValueError("a non-empty query and positive count are required")
        captured_at = captured_at or utc_now()
        # Validate the real capture timestamp before using it in an idempotency key.
        parsed_capture = dt.datetime.fromisoformat(captured_at.replace("Z", "+00:00"))
        if parsed_capture.tzinfo is None:
            raise ValueError("captured_at must include a timezone")
        raw_hash = sha256_json(payload)
        ingest_key = clean_text(ingest_key) or "search:" + hashlib.sha256(canonical_bytes({
            "query": query, "count": count, "captured_at": captured_at,
            "raw_payload_sha256": raw_hash,
        })).hexdigest()
        existing = self._query(
            "SELECT id,item_count,raw_payload_sha256 FROM digest.search_ingests WHERE ingest_key=%s",
            (ingest_key,),
        )
        if existing:
            row = existing[0]
            if row.get("raw_payload_sha256") != raw_hash:
                raise ValueError("ingest_key is already associated with a different payload")
            return {
                "ingest_id": int(row["id"]), "ingest_key": ingest_key,
                "raw_payload_sha256": raw_hash, "item_count": int(row["item_count"]),
                "deduplicated": True,
            }

        source_items = payload.get("Items")
        source_items = source_items if isinstance(source_items, list) else []
        items = [normalize_item(item, index) for index, item in enumerate(source_items, 1)
                 if isinstance(item, dict)]
        seen_keys: dict[str, int] = {}
        for item in items:
            base = item["item_key"]
            seen_keys[base] = seen_keys.get(base, 0) + 1
            if seen_keys[base] > 1:
                item["item_key"] = f"{base}:position:{item['position']}"

        metadata = copy.deepcopy(details) or {}
        metadata["ignored_non_object_items"] = len(source_items) - len(items)
        anchor = clean_text(anchor_question_id) or None
        clean_anchor_title = re.sub(r"\s*[-–—]\s*知乎\s*$", "", clean_text(anchor_title)).strip()
        if anchor:
            # 记录原热榜问题与干净标题；其他搜索结果仍保持独立话题归属。
            metadata["anchor_question_id"] = anchor
        if clean_anchor_title:
            metadata["anchor_title"] = clean_anchor_title
        vectors: list[list[float] | None] = [None] * len(items)
        if self.embedder is not None and items:
            try:
                embedded = self.embedder.embed_many([embedding_input(item) for item in items])
                if len(embedded) != len(items):
                    raise ValueError("embedding response count mismatch")
                vectors = embedded
            except Exception as exc:
                metadata["embedding_error"] = f"{type(exc).__name__}: {exc}"[:500]
                self.log("搜索归档：向量生成失败，原始结果仍入库且向量保持 NULL")

        assignments: list[tuple[dict, str, str, str]] = []
        # 批内映射：本批数据提交前数据库还看不到，必须先按「话题归属键」在内存里
        # 归并，否则同一问题的多条回答会各自用 answer:<id> 裂变成孤立 topic。
        batch_identities: dict[str, tuple[str, str]] = {}   # identity -> (topic_key, event_key)
        batch_questions: dict[str, str] = {}                # question_id -> identity
        batch_urls: dict[str, str] = {}                     # canonical url -> identity
        for item in items:
            identity = _topic_identity(item)
            default_method = (
                "exact_question" if item["question_id"] else
                "exact_answer" if item["answer_id"] else
                "exact_url" if item["url"] else "exact_payload"
            )
            question_id = item["question_id"]
            canonical_url = identity_url(item["url"])
            if question_id and question_id in batch_questions:
                identity = batch_questions[question_id]
            elif canonical_url and canonical_url in batch_urls:
                identity = batch_urls[canonical_url]
            if identity in batch_identities:
                topic_key, event_key = batch_identities[identity]
                method = default_method
            else:
                found = self._existing_event(item)
                if found:
                    identity, topic_key, method = found
                else:
                    topic_key = "topic-" + hashlib.sha256(identity.encode("utf-8")).hexdigest()[:24]
                    method = default_method
                event_key = "event-" + hashlib.sha256(identity.encode("utf-8")).hexdigest()[:24]
                batch_identities[identity] = (topic_key, event_key)
            if question_id:
                batch_questions.setdefault(question_id, identity)
            if canonical_url:
                batch_urls.setdefault(canonical_url, identity)
            assignments.append((item, topic_key, event_key, method))

        statements = [render_sql(
            "INSERT INTO digest.search_ingests "
            "(ingest_key,query_text,requested_count,captured_at,status,raw_payload,"
            "raw_payload_sha256,item_count,acceptance_only,details) "
            "VALUES (%s,%s,%s,%s,'received',%s,%s,0,%s,%s) ON CONFLICT DO NOTHING",
            [ingest_key, query, count, captured_at, payload, raw_hash,
             bool(acceptance_only), metadata],
        )]
        raw_columns = (
            "position", "item_key", "question_id", "answer_id", "title", "url",
            "content_text", "author_name", "vote_up_count", "authority_level",
            "source_updated_at", "source_updated_on", "source_time_precision",
            "raw_payload", "raw_payload_sha256",
        )
        for (item, topic_key, event_key, method), vector in zip(assignments, vectors):
            input_hash = hashlib.sha256(embedding_input(item).encode("utf-8")).hexdigest() if vector is not None else None
            model = getattr(self.embedder, "model", None) if vector is not None else None
            values = [item[name] for name in raw_columns]
            values.extend([vector_sql_value(vector), model, input_hash, ingest_key])
            placeholders = ",".join(["%s"] * (len(raw_columns) + 3))
            statements.append(render_sql(
                "INSERT INTO digest.raw_search_items (search_ingest_id,"
                + ",".join(raw_columns)
                + ",embedding,embedding_model,embedding_input_sha256) "
                "SELECT id," + placeholders + " FROM digest.search_ingests WHERE ingest_key=%s "
                "ON CONFLICT DO NOTHING",
                values,
            ))
            anchored = bool(anchor and clean_anchor_title and item["question_id"] == anchor)
            title = clean_anchor_title if anchored else (item["title"] or query)
            conflict = (
                "ON CONFLICT (topic_key) DO UPDATE SET title=EXCLUDED.title,"
                "normalized_title=EXCLUDED.normalized_title,updated_at=now()"
                if anchored else "ON CONFLICT (topic_key) DO NOTHING"
            )
            statements.append(render_sql(
                "INSERT INTO digest.topics (topic_key,title,normalized_title,embedding,"
                "embedding_model,embedding_input_sha256) VALUES (%s,%s,%s,%s::vector,%s,%s) "
                + conflict,
                [topic_key, title, normalized_title(title), vector_sql_value(vector), model, input_hash],
            ))
            statements.append(render_sql(
                "INSERT INTO digest.topic_events (topic_id,event_key,identity_key,title,"
                "occurred_precision) SELECT id,%s,%s,%s,'unknown' FROM digest.topics "
                "WHERE topic_key=%s ON CONFLICT DO NOTHING",
                [event_key, identity, title, topic_key],
            ))
            statements.append(render_sql(
                "INSERT INTO digest.event_sources (event_id,raw_search_item_id,relation) "
                "SELECT e.id,ri.id,'primary' FROM digest.topic_events e,digest.raw_search_items ri "
                "WHERE e.identity_key=%s AND ri.search_ingest_id=(SELECT id FROM digest.search_ingests "
                "WHERE ingest_key=%s) AND ri.item_key=%s ON CONFLICT DO NOTHING",
                [identity, ingest_key, item["item_key"]],
            ))
            statements.append(render_sql(
                "INSERT INTO digest.topic_candidate_links "
                "(raw_search_item_id,topic_id,event_id,method,status,evidence,decided_at) "
                "SELECT ri.id,t.id,e.id,%s,'accepted',%s,now() "
                "FROM digest.raw_search_items ri,digest.topics t,digest.topic_events e "
                "WHERE ri.search_ingest_id=(SELECT id FROM digest.search_ingests WHERE ingest_key=%s) "
                "AND ri.item_key=%s AND t.topic_key=%s AND e.identity_key=%s "
                "ON CONFLICT DO NOTHING",
                [method, {"identity_key": identity, "deterministic": True},
                 ingest_key, item["item_key"], topic_key, identity],
            ))
        statements.append(render_sql(
            "UPDATE digest.search_ingests SET status='processed',item_count=%s,details=%s "
            "WHERE ingest_key=%s",
            [len(items), metadata, ingest_key],
        ))
        self._write(statements)
        saved = self._query(
            "SELECT id,item_count FROM digest.search_ingests WHERE ingest_key=%s",
            (ingest_key,),
        )
        if not saved:
            raise RuntimeError("search ingest was not readable after commit")
        result = {
            "ingest_id": int(saved[0]["id"]), "ingest_key": ingest_key,
            "raw_payload_sha256": raw_hash, "item_count": int(saved[0]["item_count"]),
            "deduplicated": False,
            "embedding_status": "failed" if metadata.get("embedding_error") else
                                ("stored" if self.embedder is not None and items else "not_requested"),
        }
        if self.embedder is not None and self.link_reviewer is not None and not acceptance_only:
            try:
                result["topic_link_review"] = self.review_capture_links(int(saved[0]["id"]))
            except Exception as exc:
                # 原始搜索证据已经安全提交；候选审核失败绝不影响主生成或重复写入。
                self.log(f"跨问题候选审核失败（保持未归并）：{type(exc).__name__}: {exc}"[:400])
                result["topic_link_review"] = {"accepted": 0, "rejected": 0,
                                                   "failed": 1, "status": "failed"}
        return result

    def recall_embedding_candidates(self, raw_search_item_id: int, *, limit: int = 5,
                                    minimum_score: float = 0.75) -> list[dict]:
        if not 0 <= minimum_score <= 1 or not 1 <= limit <= 50:
            raise ValueError("invalid recall limit or score threshold")
        rows = self._query(
            "SELECT t.topic_key,t.title,"
            "MAX(1-(candidate.embedding <=> source.embedding)) AS similarity_score "
            "FROM digest.raw_search_items source "
            "JOIN digest.raw_search_items candidate ON candidate.id<>source.id "
            "AND candidate.embedding IS NOT NULL "
            "JOIN digest.topic_candidate_links accepted ON accepted.raw_search_item_id=candidate.id "
            "AND accepted.status='accepted' JOIN digest.topics t ON t.id=accepted.topic_id "
            "WHERE source.id=%s AND source.embedding IS NOT NULL "
            "AND NOT EXISTS (SELECT 1 FROM digest.topic_candidate_links own "
            "WHERE own.raw_search_item_id=source.id AND own.topic_id=t.id AND own.status='accepted') "
            "GROUP BY t.id,t.topic_key,t.title ORDER BY similarity_score DESC LIMIT " + str(limit),
            (raw_search_item_id,),
        )
        proposed = []
        statements = []
        for row in rows:
            score = float(row["similarity_score"])
            if not math.isfinite(score) or score < minimum_score:
                continue
            score = max(-1.0, min(1.0, score))
            proposed.append({"topic_key": row["topic_key"], "title": row["title"],
                             "similarity_score": score, "status": "proposed"})
            statements.append(render_sql(
                "INSERT INTO digest.topic_candidate_links "
                "(raw_search_item_id,topic_id,method,status,similarity_score,evidence) "
                "SELECT %s,id,'embedding','proposed',%s,%s FROM digest.topics WHERE topic_key=%s "
                "ON CONFLICT (raw_search_item_id,topic_id,method) DO NOTHING",
                [raw_search_item_id, score, {"recall_only": True, "requires_review": True},
                 row["topic_key"]],
            ))
        self._write(statements)
        return proposed

    def review_capture_links(self, ingest_id: int) -> dict:
        """Review only unique high-confidence recall hits, with hard per-capture bounds."""
        result = {"status": "completed", "attempted": 0, "accepted": 0,
                  "rejected": 0, "ambiguous": 0, "failed": 0}
        limit = self.ai_link_max_per_capture
        if self.link_reviewer is None or limit <= 0:
            result["status"] = "disabled"
            return result
        source_rows = self._query(
            "SELECT id,left(title,500) AS title,left(content_text,4000) AS content_text,"
            "question_id,url FROM digest.raw_search_items WHERE search_ingest_id=%s "
            "ORDER BY position,id LIMIT 20",
            (ingest_id,),
        )
        for source in source_rows:
            if result["attempted"] >= limit:
                break
            raw_id = int(source["id"])
            candidates = self.recall_embedding_candidates(
                raw_id, limit=3, minimum_score=0.88)
            if not candidates:
                continue
            if len(candidates) != 1:
                result["ambiguous"] += 1
                continue
            candidate = candidates[0]
            target_rows = self._query(
                "SELECT e.id AS event_id,e.identity_key FROM digest.topic_events e "
                "JOIN digest.topics t ON t.id=e.topic_id WHERE t.topic_key=%s ORDER BY e.id LIMIT 1",
                (candidate["topic_key"],),
            )
            if not target_rows:
                result["failed"] += 1
                continue
            samples = self._query(
                "SELECT ri.id AS raw_item_id,left(ri.title,500) AS title,"
                "left(ri.content_text,2500) AS content_text,ri.question_id,ri.url "
                "FROM digest.topic_candidate_links link "
                "JOIN digest.raw_search_items ri ON ri.id=link.raw_search_item_id "
                "JOIN digest.topics t ON t.id=link.topic_id "
                "WHERE t.topic_key=%s AND link.status='accepted' AND ri.id<>%s "
                "ORDER BY ri.id LIMIT 3",
                (candidate["topic_key"], raw_id),
            )
            context = {
                "source": source,
                "candidate_topic": {
                    "topic_key": candidate["topic_key"], "title": candidate["title"],
                    "similarity_score": candidate["similarity_score"], "evidence": samples,
                },
                "rule": "只有同一具体事件或问题才能 accept；相似领域、人物或措辞必须 reject",
            }
            result["attempted"] += 1
            try:
                decision, review_provenance = self.link_reviewer.review_topic_link(context)
            except Exception as exc:
                result["failed"] += 1
                self.log(f"跨问题候选 Kimi 审核失败（保持 proposed）：{type(exc).__name__}: {exc}"[:300])
                continue
            accepted = decision["decision"] == "accept"
            event_id = int(target_rows[0]["event_id"]) if accepted else None
            statements = []
            if accepted:
                statements.append(render_sql(
                    "INSERT INTO digest.event_sources (event_id,raw_search_item_id,relation) "
                    "VALUES (%s,%s,'related') ON CONFLICT DO NOTHING",
                    (event_id, raw_id),
                ))
            evidence = {
                "source_raw_item_id": raw_id, "target_topic_key": candidate["topic_key"],
                "similarity_score": candidate["similarity_score"],
                "reason": decision["reason"], "review": review_provenance,
            }
            statements.append(render_sql(
                "INSERT INTO digest.topic_candidate_links "
                "(raw_search_item_id,topic_id,event_id,method,status,similarity_score,"
                "evidence,reason_code,decided_at) "
                "SELECT %s,id,%s,'ai',%s,%s,%s,%s,now() FROM digest.topics WHERE topic_key=%s "
                "ON CONFLICT (raw_search_item_id,topic_id,method) DO UPDATE SET "
                "event_id=EXCLUDED.event_id,status=EXCLUDED.status,"
                "similarity_score=EXCLUDED.similarity_score,evidence=EXCLUDED.evidence,"
                "reason_code=EXCLUDED.reason_code,decided_at=EXCLUDED.decided_at",
                (raw_id, event_id, "accepted" if accepted else "rejected",
                 candidate["similarity_score"], evidence,
                 "ai_accepted" if accepted else "ai_rejected", candidate["topic_key"]),
            ))
            self._write(statements)
            result["accepted" if accepted else "rejected"] += 1
        return result

    def apply_ai_analysis(self, topic_key: str, analysis: dict, *, provenance: dict) -> None:
        """Persist reviewed/model-produced fields without inventing missing evidence."""
        if not isinstance(analysis, dict) or not isinstance(provenance, dict) or not provenance:
            raise ValueError("analysis and non-empty provenance are required")
        topics = self._query("SELECT id FROM digest.topics WHERE topic_key=%s", (topic_key,))
        if not topics:
            raise ValueError("unknown_topic")
        topic_id = int(topics[0]["id"])
        discussion = analysis.get("discussion") if isinstance(analysis.get("discussion"), dict) else {}
        statements = [render_sql(
            "UPDATE digest.topics SET summary=%s,main_claim=%s,secondary_claim=%s,"
            "discussion_prompt=%s,discussion_url=%s,ai_provenance=%s,updated_at=now() WHERE id=%s",
            [clean_text(analysis.get("summary")), clean_text(analysis.get("main_claim")),
             clean_text(analysis.get("secondary_claim")), clean_text(discussion.get("prompt")),
             http_url(discussion.get("url")), provenance, topic_id],
        )]
        events = analysis.get("events") or []
        if not isinstance(events, list):
            raise ValueError("events must be an array")
        known_events = self._query(
            "SELECT event_key FROM digest.topic_events WHERE topic_id=%s", (topic_id,),
        )
        known_keys = {row["event_key"] for row in known_events}
        for event in events:
            if not isinstance(event, dict) or event.get("event_key") not in known_keys:
                raise ValueError("analysis event_key does not belong to the topic")
            assignments = ["ai_provenance=%s", "updated_at=now()"]
            values: list[Any] = [provenance]
            for field in ("title", "summary"):
                value = clean_text(event.get(field)) if field in event else None
                if field == "title" and not value:
                    continue  # An empty AI title must not erase the source title.
                if value is not None:
                    assignments.insert(0, f"{field}=%s")
                    values.insert(0, value)
            if "occurred_at" in event or "occurred_on" in event:
                raw_time = event.get("occurred_at") or event.get("occurred_on")
                parsed = parse_source_time(raw_time)
                if parsed["precision"] == "unknown":
                    raise ValueError("a supplied occurrence time must be valid")
                assignments[0:0] = ["occurred_at=%s", "occurred_on=%s", "occurred_precision=%s"]
                values[0:0] = [parsed["at"], parsed["on"], parsed["precision"]]
            values.extend([topic_id, event["event_key"]])
            statements.append(render_sql(
                "UPDATE digest.topic_events SET " + ",".join(assignments)
                + " WHERE topic_id=%s AND event_key=%s", values,
            ))
        viewpoints = analysis.get("viewpoints") or []
        if not isinstance(viewpoints, list):
            raise ValueError("viewpoints must be an array")
        allowed_source_rows = self._query(
            "SELECT DISTINCT ri.id FROM digest.raw_search_items ri "
            "JOIN digest.event_sources es ON es.raw_search_item_id=ri.id "
            "JOIN digest.topic_events e ON e.id=es.event_id WHERE e.topic_id=%s",
            (topic_id,),
        )
        allowed_sources = {int(row["id"]) for row in allowed_source_rows}
        # 观点版本化：新一轮分析入库前，把同话题旧观点统一置为非当前，
        # 避免措辞微调导致新旧观点叠加导出（DDL 有默认值，历史行均为当前版本）。
        statements.append(render_sql(
            "UPDATE digest.viewpoints SET is_current=FALSE,updated_at=now() "
            "WHERE topic_id=%s AND is_current=TRUE",
            (topic_id,),
        ))
        for index, viewpoint in enumerate(viewpoints, 1):
            if not isinstance(viewpoint, dict) or not clean_text(viewpoint.get("label")) or not clean_text(viewpoint.get("claim")):
                raise ValueError("each viewpoint requires a label and claim")
            source_ids = viewpoint.get("source_item_ids") or []
            if not isinstance(source_ids, list):
                raise ValueError("source_item_ids must be an array")
            source_ids = [int(value) for value in source_ids]
            if not set(source_ids).issubset(allowed_sources):
                raise ValueError("viewpoint evidence must belong to the same topic")
            viewpoint_key = viewpoint_key_for(topic_key, viewpoint["label"], viewpoint["claim"])
            stance = viewpoint.get("stance") or "other"
            if stance not in ("main", "secondary", "a", "b", "other"):
                raise ValueError("invalid viewpoint stance")
            statements.append(render_sql(
                "INSERT INTO digest.viewpoints (topic_id,viewpoint_key,label,claim,stance,"
                "sort_order,ai_provenance,is_current) VALUES (%s,%s,%s,%s,%s,%s,%s,TRUE) "
                "ON CONFLICT (topic_id,viewpoint_key) DO UPDATE SET label=EXCLUDED.label,"
                "claim=EXCLUDED.claim,stance=EXCLUDED.stance,sort_order=EXCLUDED.sort_order,"
                "ai_provenance=EXCLUDED.ai_provenance,is_current=TRUE,updated_at=now()",
                [topic_id, viewpoint_key, clean_text(viewpoint["label"]),
                 clean_text(viewpoint["claim"]), stance, index, provenance],
            ))
            for source_id in source_ids:
                statements.append(render_sql(
                    "INSERT INTO digest.viewpoint_sources (viewpoint_id,raw_search_item_id,relation,excerpt) "
                    "SELECT id,%s,'supports',%s FROM digest.viewpoints WHERE topic_id=%s AND viewpoint_key=%s "
                    "ON CONFLICT DO NOTHING",
                    [source_id, clean_text(viewpoint.get("excerpt")), topic_id, viewpoint_key],
                ))
        self._write(statements)
