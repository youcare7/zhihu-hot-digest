-- Phase 2 / V004: permit fixed UPSERT and UPDATE SET syntax.
-- Statement heads remain SELECT/INSERT/UPDATE only, delimiters remain forbidden;
-- DO and SET are harmless inside those statements and must not block normal writes.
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
        AND unquoted ~ '\mdigest\.(search_ingests|raw_search_items|topics|topic_events|event_sources|topic_candidate_links|viewpoints|viewpoint_sources|deep_read_publications|pipeline_runs|generation_candidates|publish_snapshots|publication_events|mirror_verifications)\M';
END;
$$;
REVOKE ALL ON FUNCTION public.digest_service_statement_allowed(TEXT) FROM PUBLIC,anon,authenticated;
GRANT EXECUTE ON FUNCTION public.digest_service_statement_allowed(TEXT) TO service_role;
