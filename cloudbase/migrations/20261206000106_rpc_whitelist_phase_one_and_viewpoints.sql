-- Phase 1 接入 / V006: RPC 白名单补齐 Phase 1 四张表，观点表增加版本化标记。
-- crawl_runs / raw_hot_items / ai_tasks / ai_task_attempts 是热榜采集与 AI 任务
-- 记账的写入目标；viewpoints.is_current 标记当前生效观点版本，深读只读当前版本。

ALTER TABLE digest.viewpoints
    ADD COLUMN IF NOT EXISTS is_current BOOLEAN NOT NULL DEFAULT TRUE;
CREATE INDEX IF NOT EXISTS viewpoints_current_idx
    ON digest.viewpoints (topic_id) WHERE is_current;

CREATE OR REPLACE FUNCTION public.digest_service_statement_allowed(statement TEXT)
RETURNS BOOLEAN
LANGUAGE plpgsql
IMMUTABLE
SECURITY INVOKER
SET search_path = pg_catalog,public
AS $$
DECLARE
    unquoted TEXT;
BEGIN
    IF statement IS NULL OR length(statement) > 1000000 THEN
        RETURN FALSE;
    END IF;
    unquoted := regexp_replace(statement, '''(''''|[^''])*''', '''', 'g');
    RETURN unquoted ~ '^[[:space:]]*\m(SELECT|INSERT|UPDATE)\M'
        AND unquoted !~* '\m(CREATE|ALTER|DROP|TRUNCATE|GRANT|REVOKE|RESET|COPY|CALL|EXECUTE|PREPARE|DEALLOCATE|VACUUM|ANALYZE|LISTEN|NOTIFY|LOCK)\M'
        AND unquoted !~* '\m(pg_catalog|information_schema|pg_temp|set_config|pg_read_file|pg_sleep|dblink|current_user|session_user)\M'
        AND unquoted ~ '\mdigest\.(search_ingests|raw_search_items|topics|topic_events|event_sources|topic_candidate_links|viewpoints|viewpoint_sources|deep_read_publications|pipeline_runs|generation_candidates|publish_snapshots|publication_events|mirror_verifications|crawl_runs|raw_hot_items|ai_tasks|ai_task_attempts)\M';
END;
$$;
REVOKE ALL ON FUNCTION public.digest_service_statement_allowed(TEXT) FROM PUBLIC,anon,authenticated;
GRANT EXECUTE ON FUNCTION public.digest_service_statement_allowed(TEXT) TO service_role;
