-- Phase 1 / V001: ingestion evidence and top-level run state.
-- This file is executed inside the migration runner's transaction.

CREATE SCHEMA IF NOT EXISTS digest;

CREATE TABLE digest.crawl_runs (
    id                      BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    brief_date              DATE,
    source                  TEXT NOT NULL CHECK (source IN ('live', 'archive_import')),
    status                  TEXT NOT NULL CHECK (status IN ('success', 'partial', 'failed', 'imported')),
    captured_at             TIMESTAMPTZ,
    capture_time_precision  TEXT NOT NULL DEFAULT 'unknown'
                            CHECK (capture_time_precision IN ('second', 'minute', 'day', 'unknown')),
    is_demo                 BOOLEAN NOT NULL DEFAULT FALSE,
    is_fallback             BOOLEAN NOT NULL DEFAULT FALSE,
    is_curated              BOOLEAN NOT NULL DEFAULT FALSE,
    payload_kind            TEXT NOT NULL CHECK (payload_kind IN ('hot_list_response', 'archive_document')),
    raw_payload             JSONB NOT NULL,
    raw_payload_sha256      TEXT NOT NULL CHECK (raw_payload_sha256 ~ '^[0-9a-f]{64}$'),
    raw_payload_object_key  TEXT,
    import_key              TEXT,
    request_id              TEXT,
    error                   TEXT,
    created_at              TIMESTAMPTZ NOT NULL DEFAULT now(),
    CHECK (captured_at IS NOT NULL OR capture_time_precision = 'unknown')
);

CREATE UNIQUE INDEX crawl_runs_import_key_uq
    ON digest.crawl_runs (import_key)
    WHERE import_key IS NOT NULL;
CREATE INDEX crawl_runs_brief_date_idx ON digest.crawl_runs (brief_date, created_at DESC);
CREATE INDEX crawl_runs_flags_idx ON digest.crawl_runs (is_demo, is_fallback, is_curated);

CREATE TABLE digest.raw_hot_items (
    id                  BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    crawl_run_id        BIGINT NOT NULL REFERENCES digest.crawl_runs(id) ON DELETE CASCADE,
    position            INTEGER NOT NULL CHECK (position > 0),
    rank                INTEGER CHECK (rank IS NULL OR rank > 0),
    rank_source         TEXT NOT NULL DEFAULT 'source' CHECK (rank_source IN ('source', 'position')),
    title               TEXT NOT NULL,
    question_url        TEXT,
    question_id         TEXT,
    payload_kind        TEXT NOT NULL CHECK (payload_kind IN ('hot_item', 'archive_item')),
    payload             JSONB NOT NULL,
    payload_sha256      TEXT NOT NULL CHECK (payload_sha256 ~ '^[0-9a-f]{64}$'),
    missing_fields      JSONB NOT NULL DEFAULT '[]'::jsonb,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (crawl_run_id, position)
);

CREATE INDEX raw_hot_items_question_idx ON digest.raw_hot_items (question_id, crawl_run_id);
CREATE INDEX raw_hot_items_url_idx ON digest.raw_hot_items (question_url);

CREATE TABLE digest.pipeline_runs (
    id                      BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    crawl_run_id            BIGINT REFERENCES digest.crawl_runs(id) ON DELETE SET NULL,
    trigger_source          TEXT NOT NULL CHECK (trigger_source IN ('scheduled', 'manual', 'import', 'unknown')),
    mode                    TEXT NOT NULL CHECK (mode IN ('daily', 'enrichOnly', 'import')),
    status                  TEXT NOT NULL CHECK (status IN ('running', 'succeeded', 'skipped', 'failed', 'imported')),
    final_outcome           TEXT NOT NULL DEFAULT 'pending'
                            CHECK (final_outcome IN ('pending', 'published', 'reused', 'skipped', 'failed', 'imported')),
    brief_date              DATE,
    scheduled_for           TIMESTAMPTZ,
    started_at              TIMESTAMPTZ,
    finished_at             TIMESTAMPTZ,
    job_finished_at_raw     TEXT,
    service_version         TEXT,
    code_revision           TEXT,
    request_id              TEXT,
    skip_reason_code        TEXT,
    skip_reason_detail      TEXT,
    error                   TEXT,
    quota_before            JSONB NOT NULL DEFAULT '{}'::jsonb,
    quota_after             JSONB NOT NULL DEFAULT '{}'::jsonb,
    details                 JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at              TIMESTAMPTZ NOT NULL DEFAULT now(),
    CHECK (skip_reason_code IS NULL OR skip_reason_code ~ '^[a-z0-9_]+$'),
    CHECK (finished_at IS NULL OR started_at IS NULL OR finished_at >= started_at)
);

CREATE INDEX pipeline_runs_status_idx ON digest.pipeline_runs (status, final_outcome, created_at DESC);
CREATE INDEX pipeline_runs_schedule_idx ON digest.pipeline_runs (scheduled_for);
CREATE INDEX pipeline_runs_crawl_idx ON digest.pipeline_runs (crawl_run_id);
CREATE UNIQUE INDEX pipeline_runs_request_id_uq
    ON digest.pipeline_runs (request_id)
    WHERE request_id IS NOT NULL;
