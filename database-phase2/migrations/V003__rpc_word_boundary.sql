-- Phase 2 / V003: PostgreSQL ARE uses \m/\M, not \b, for word boundaries.
-- Keep the digest-only allow-list; fix its rejection of every ordinary SELECT.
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
        AND unquoted !~* '\m(CREATE|ALTER|DROP|TRUNCATE|GRANT|REVOKE|SET|RESET|COPY|DO|CALL|EXECUTE|PREPARE|DEALLOCATE|VACUUM|ANALYZE|LISTEN|NOTIFY|LOCK)\M'
        AND unquoted !~* '\m(pg_catalog|information_schema|pg_temp|set_config|pg_read_file|pg_sleep|dblink|current_user|session_user)\M'
        AND unquoted ~ '\mdigest\.(search_ingests|raw_search_items|topics|topic_events|event_sources|topic_candidate_links|viewpoints|viewpoint_sources|deep_read_publications|pipeline_runs|generation_candidates|publish_snapshots|publication_events|mirror_verifications)\M';
END;
$$;

CREATE OR REPLACE FUNCTION public.digest_service_query(sql TEXT)
RETURNS JSONB
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog,public
AS $$
DECLARE
    result JSONB;
BEGIN
    PERFORM public.digest_service_assert_role();
    IF NOT public.digest_service_statement_allowed(sql)
       OR sql !~ '^[[:space:]]*\mSELECT\M' OR position(';' IN rtrim(sql, '; ')) > 0 THEN
        RAISE EXCEPTION 'digest query is not allowed' USING ERRCODE = '42501';
    END IF;
    SET LOCAL statement_timeout = '10s';
    SET LOCAL lock_timeout = '3s';
    EXECUTE 'SELECT coalesce(jsonb_agg(to_jsonb(_digest_row)),''[]''::jsonb) FROM ('
            || sql || ') AS _digest_row' INTO result;
    RETURN result;
END;
$$;

REVOKE ALL ON FUNCTION public.digest_service_statement_allowed(TEXT) FROM PUBLIC,anon,authenticated;
REVOKE ALL ON FUNCTION public.digest_service_query(TEXT) FROM PUBLIC,anon,authenticated;
GRANT EXECUTE ON FUNCTION public.digest_service_statement_allowed(TEXT) TO service_role;
GRANT EXECUTE ON FUNCTION public.digest_service_query(TEXT) TO service_role;
