-- Phase 2 / V002: reviewed publication and a server-only CloudBase RPC transport.
-- Public/static JSON remains the read path. Only service_role may use these RPCs.

CREATE TABLE digest.deep_read_publications (
    id                  BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    topic_id            BIGINT NOT NULL REFERENCES digest.topics(id) ON DELETE CASCADE,
    topic_key           TEXT NOT NULL REFERENCES digest.topics(topic_key) ON DELETE CASCADE,
    payload             JSONB NOT NULL,
    payload_sha256      TEXT NOT NULL CHECK (payload_sha256 ~ '^[0-9a-f]{64}$'),
    evidence_sha256     TEXT NOT NULL CHECK (evidence_sha256 ~ '^[0-9a-f]{64}$'),
    final_review        JSONB NOT NULL,
    review_status       TEXT NOT NULL CHECK (review_status IN ('pass','revise','reject')),
    is_current          BOOLEAN NOT NULL DEFAULT FALSE,
    evidence_changed_at TIMESTAMPTZ NOT NULL,
    reviewed_at         TIMESTAMPTZ NOT NULL,
    published_at        TIMESTAMPTZ,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    CHECK (payload->>'schema_version' = 'deep_read.v1'),
    CHECK (payload->'topic'->>'topic_key' = topic_key),
    CHECK ((review_status = 'pass' AND final_review->>'decision' = 'pass'
            AND jsonb_array_length(final_review->'issues') = 0)
           OR (review_status IN ('revise','reject') AND is_current = FALSE
               AND published_at IS NULL)),
    CHECK (NOT is_current OR (review_status = 'pass' AND published_at IS NOT NULL))
);
CREATE UNIQUE INDEX deep_read_one_current_topic
    ON digest.deep_read_publications(topic_id) WHERE is_current;
CREATE INDEX deep_read_review_queue
    ON digest.deep_read_publications(topic_key,evidence_sha256,review_status,created_at DESC);

GRANT USAGE ON SCHEMA digest TO service_role;
GRANT SELECT,INSERT,UPDATE,DELETE ON ALL TABLES IN SCHEMA digest TO service_role;
GRANT USAGE,SELECT ON ALL SEQUENCES IN SCHEMA digest TO service_role;

-- CloudBase currently does not enforce GRANT EXECUTE at its gateway. The explicit
-- JWT role check inside every SECURITY DEFINER function is therefore mandatory.
CREATE OR REPLACE FUNCTION public.digest_service_assert_role()
RETURNS VOID
LANGUAGE plpgsql
STABLE
SECURITY INVOKER
SET search_path = pg_catalog,public
AS $$
DECLARE
    claims TEXT := current_setting('request.jwt.claims', true);
BEGIN
    IF claims IS NULL OR claims = '' OR claims::jsonb->>'role' <> 'service_role' THEN
        RAISE EXCEPTION 'digest service_role required' USING ERRCODE = '42501';
    END IF;
END;
$$;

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
    -- Ignore literal contents when checking SQL syntax. Values are quoted by the
    -- fixed Python templates; RPC never accepts identifiers or caller templates.
    unquoted := regexp_replace(statement, '''(''''|[^''])*''', '''', 'g');
    RETURN unquoted ~ '^\s*(SELECT|INSERT|UPDATE)\b'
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
       OR sql !~ '^\s*SELECT\b' OR position(';' IN rtrim(sql, '; ')) > 0 THEN
        RAISE EXCEPTION 'digest query is not allowed' USING ERRCODE = '42501';
    END IF;
    SET LOCAL statement_timeout = '10s';
    SET LOCAL lock_timeout = '3s';
    EXECUTE 'SELECT coalesce(jsonb_agg(to_jsonb(_digest_row)),''[]''::jsonb) FROM ('
            || sql || ') AS _digest_row' INTO result;
    RETURN result;
END;
$$;

CREATE OR REPLACE FUNCTION public.digest_service_transaction(statements JSONB)
RETURNS JSONB
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog,public
AS $$
DECLARE
    statement TEXT;
    count INTEGER := 0;
BEGIN
    PERFORM public.digest_service_assert_role();
    IF jsonb_typeof(statements) <> 'array' OR jsonb_array_length(statements) > 250 THEN
        RAISE EXCEPTION 'digest transaction must contain at most 250 statements' USING ERRCODE = '22023';
    END IF;
    SET LOCAL statement_timeout = '20s';
    SET LOCAL lock_timeout = '3s';
    FOR statement IN SELECT jsonb_array_elements_text(statements) LOOP
        count := count + 1;
        IF NOT public.digest_service_statement_allowed(statement)
           OR position(';' IN rtrim(statement, '; ')) > 0 THEN
            RAISE EXCEPTION 'digest write statement is not allowed' USING ERRCODE = '42501';
        END IF;
        -- One RPC invocation is one PostgreSQL transaction. An exception rolls
        -- back every earlier statement; no BEGIN/COMMIT string splitting occurs.
        EXECUTE statement;
    END LOOP;
    RETURN jsonb_build_object('ok',TRUE,'statement_count',count);
END;
$$;

REVOKE ALL ON FUNCTION public.digest_service_assert_role() FROM PUBLIC,anon,authenticated;
REVOKE ALL ON FUNCTION public.digest_service_statement_allowed(TEXT) FROM PUBLIC,anon,authenticated;
REVOKE ALL ON FUNCTION public.digest_service_query(TEXT) FROM PUBLIC,anon,authenticated;
REVOKE ALL ON FUNCTION public.digest_service_transaction(JSONB) FROM PUBLIC,anon,authenticated;
GRANT EXECUTE ON FUNCTION public.digest_service_assert_role() TO service_role;
GRANT EXECUTE ON FUNCTION public.digest_service_statement_allowed(TEXT) TO service_role;
GRANT EXECUTE ON FUNCTION public.digest_service_query(TEXT) TO service_role;
GRANT EXECUTE ON FUNCTION public.digest_service_transaction(JSONB) TO service_role;
