-- Phase 1 / V002: generated candidates, rejection reasons and AI attempts.

CREATE TABLE digest.generation_candidates (
    id                      BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    pipeline_run_id         BIGINT NOT NULL REFERENCES digest.pipeline_runs(id) ON DELETE CASCADE,
    crawl_run_id            BIGINT REFERENCES digest.crawl_runs(id) ON DELETE SET NULL,
    brief_date              DATE NOT NULL,
    candidate_type          TEXT NOT NULL CHECK (candidate_type IN ('full', 'enrichOnly', 'import')),
    source                  TEXT NOT NULL,
    generated_at            TIMESTAMPTZ,
    generated_at_precision  TEXT NOT NULL DEFAULT 'unknown'
                            CHECK (generated_at_precision IN ('second', 'minute', 'unknown')),
    source_archived_at      TIMESTAMPTZ,
    payload                 JSONB NOT NULL,
    payload_object_key      TEXT,
    payload_sha256          TEXT NOT NULL CHECK (payload_sha256 ~ '^[0-9a-f]{64}$'),
    old_payload_sha256      TEXT CHECK (old_payload_sha256 IS NULL OR old_payload_sha256 ~ '^[0-9a-f]{64}$'),
    old_generated_at        TIMESTAMPTZ,
    old_coverage            INTEGER CHECK (old_coverage IS NULL OR old_coverage >= 0),
    new_coverage            INTEGER CHECK (new_coverage IS NULL OR new_coverage >= 0),
    old_ok_count            INTEGER CHECK (old_ok_count IS NULL OR old_ok_count >= 0),
    new_ok_count            INTEGER CHECK (new_ok_count IS NULL OR new_ok_count >= 0),
    old_hot_signature       JSONB NOT NULL DEFAULT '[]'::jsonb,
    new_hot_signature       JSONB NOT NULL DEFAULT '[]'::jsonb,
    guard_stats             JSONB NOT NULL DEFAULT '{}'::jsonb,
    decision                TEXT NOT NULL CHECK (decision IN ('pending', 'accepted', 'rejected', 'reused', 'imported')),
    skip_reason_code        TEXT,
    skip_reason_detail      TEXT,
    cooldown_seconds        INTEGER CHECK (cooldown_seconds IS NULL OR cooldown_seconds >= 0),
    created_at              TIMESTAMPTZ NOT NULL DEFAULT now(),
    CHECK (generated_at IS NOT NULL OR generated_at_precision = 'unknown'),
    CHECK (skip_reason_code IS NULL OR skip_reason_code ~ '^[a-z0-9_]+$'),
    CHECK (decision NOT IN ('rejected', 'reused') OR skip_reason_code IS NOT NULL)
);

CREATE INDEX generation_candidates_run_idx
    ON digest.generation_candidates (pipeline_run_id, created_at);
CREATE INDEX generation_candidates_decision_idx
    ON digest.generation_candidates (decision, skip_reason_code, created_at DESC);
CREATE INDEX generation_candidates_date_idx
    ON digest.generation_candidates (brief_date, created_at DESC);

CREATE TABLE digest.ai_tasks (
    id                  BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    pipeline_run_id     BIGINT NOT NULL REFERENCES digest.pipeline_runs(id) ON DELETE CASCADE,
    candidate_id        BIGINT REFERENCES digest.generation_candidates(id) ON DELETE SET NULL,
    depends_on_task_id  BIGINT REFERENCES digest.ai_tasks(id) ON DELETE SET NULL,
    task_type           TEXT NOT NULL,
    idempotency_key     TEXT NOT NULL UNIQUE,
    status              TEXT NOT NULL CHECK (status IN ('pending', 'running', 'succeeded', 'skipped', 'failed')),
    input_hash          TEXT,
    quota_resource      TEXT,
    quota_stage         TEXT,
    skip_reason_code    TEXT,
    error               TEXT,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    started_at          TIMESTAMPTZ,
    finished_at         TIMESTAMPTZ,
    CHECK (finished_at IS NULL OR started_at IS NULL OR finished_at >= started_at)
);

CREATE INDEX ai_tasks_run_idx ON digest.ai_tasks (pipeline_run_id, created_at);
CREATE INDEX ai_tasks_claim_idx ON digest.ai_tasks (status, created_at);
CREATE INDEX ai_tasks_candidate_idx ON digest.ai_tasks (candidate_id);

CREATE TABLE digest.ai_task_attempts (
    id                  BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    task_id             BIGINT NOT NULL REFERENCES digest.ai_tasks(id) ON DELETE CASCADE,
    attempt_no          INTEGER NOT NULL CHECK (attempt_no > 0),
    status              TEXT NOT NULL CHECK (status IN ('running', 'succeeded', 'skipped', 'failed')),
    model               TEXT,
    prompt_version      TEXT,
    input_payload       JSONB,
    output_payload      JSONB,
    input_object_key    TEXT,
    output_object_key   TEXT,
    input_sha256        TEXT CHECK (input_sha256 IS NULL OR input_sha256 ~ '^[0-9a-f]{64}$'),
    output_sha256       TEXT CHECK (output_sha256 IS NULL OR output_sha256 ~ '^[0-9a-f]{64}$'),
    quota_before        JSONB NOT NULL DEFAULT '{}'::jsonb,
    quota_after         JSONB NOT NULL DEFAULT '{}'::jsonb,
    reservation         JSONB NOT NULL DEFAULT '{}'::jsonb,
    token_input         INTEGER CHECK (token_input IS NULL OR token_input >= 0),
    token_output        INTEGER CHECK (token_output IS NULL OR token_output >= 0),
    started_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    finished_at         TIMESTAMPTZ,
    duration_ms         INTEGER CHECK (duration_ms IS NULL OR duration_ms >= 0),
    skip_reason_code    TEXT,
    error               TEXT,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (task_id, attempt_no),
    CHECK (finished_at IS NULL OR finished_at >= started_at)
);

CREATE INDEX ai_task_attempts_status_idx
    ON digest.ai_task_attempts (status, created_at DESC);
