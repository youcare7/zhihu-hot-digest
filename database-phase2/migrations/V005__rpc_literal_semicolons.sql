-- Phase 2 / V005: semicolons inside source JSON are data, not SQL delimiters.
CREATE OR REPLACE FUNCTION public.digest_service_single_statement(statement TEXT)
RETURNS BOOLEAN
LANGUAGE plpgsql
IMMUTABLE
SECURITY INVOKER
SET search_path = pg_catalog,public
AS $$
DECLARE
    unquoted TEXT;
BEGIN
    IF statement IS NULL THEN RETURN FALSE; END IF;
    unquoted := regexp_replace(statement, '''(''''|[^''])*''', '''', 'g');
    RETURN position(';' IN rtrim(unquoted, '; ')) = 0;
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
       OR sql !~ '^[[:space:]]*\mSELECT\M'
       OR NOT public.digest_service_single_statement(sql) THEN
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
           OR NOT public.digest_service_single_statement(statement) THEN
            RAISE EXCEPTION 'digest write statement is not allowed' USING ERRCODE = '42501';
        END IF;
        EXECUTE statement;
    END LOOP;
    RETURN jsonb_build_object('ok',TRUE,'statement_count',count);
END;
$$;

REVOKE ALL ON FUNCTION public.digest_service_single_statement(TEXT) FROM PUBLIC,anon,authenticated;
REVOKE ALL ON FUNCTION public.digest_service_query(TEXT) FROM PUBLIC,anon,authenticated;
REVOKE ALL ON FUNCTION public.digest_service_transaction(JSONB) FROM PUBLIC,anon,authenticated;
GRANT EXECUTE ON FUNCTION public.digest_service_single_statement(TEXT) TO service_role;
GRANT EXECUTE ON FUNCTION public.digest_service_query(TEXT) TO service_role;
GRANT EXECUTE ON FUNCTION public.digest_service_transaction(JSONB) TO service_role;
