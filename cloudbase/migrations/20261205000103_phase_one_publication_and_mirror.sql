-- Phase 1 / V003: upload evidence, mirror verification and publication audit.

CREATE TABLE digest.publish_snapshots (
    id                      BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    candidate_id            BIGINT REFERENCES digest.generation_candidates(id) ON DELETE SET NULL,
    pipeline_run_id         BIGINT REFERENCES digest.pipeline_runs(id) ON DELETE SET NULL,
    publication_version     INTEGER NOT NULL DEFAULT 1 CHECK (publication_version > 0),
    brief_date              DATE NOT NULL,
    status                  TEXT NOT NULL
                            CHECK (status IN ('generated', 'uploading', 'uploaded', 'verified', 'failed', 'imported')),
    content_sha256          TEXT NOT NULL CHECK (content_sha256 ~ '^[0-9a-f]{64}$'),
    manifest                JSONB NOT NULL DEFAULT '{}'::jsonb,
    brief_object_key        TEXT,
    current_object_key      TEXT,
    weekly_object_key       TEXT,
    origin_data_md5         TEXT CHECK (origin_data_md5 IS NULL OR origin_data_md5 ~ '^[0-9a-f]{32}$'),
    is_current              BOOLEAN NOT NULL DEFAULT FALSE,
    code_revision           TEXT,
    created_at              TIMESTAMPTZ NOT NULL DEFAULT now(),
    uploaded_at             TIMESTAMPTZ,
    verified_at             TIMESTAMPTZ,
    superseded_at           TIMESTAMPTZ,
    error                   TEXT,
    UNIQUE (candidate_id, publication_version),
    CHECK (is_current = FALSE OR status = 'verified')
);

CREATE UNIQUE INDEX publish_snapshots_one_current_uq
    ON digest.publish_snapshots (is_current)
    WHERE is_current = TRUE;
CREATE INDEX publish_snapshots_run_idx ON digest.publish_snapshots (pipeline_run_id);
CREATE INDEX publish_snapshots_status_idx ON digest.publish_snapshots (status, created_at DESC);
CREATE INDEX publish_snapshots_date_idx ON digest.publish_snapshots (brief_date, created_at DESC);

CREATE TABLE digest.publication_events (
    id                  BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    pipeline_run_id     BIGINT REFERENCES digest.pipeline_runs(id) ON DELETE CASCADE,
    snapshot_id         BIGINT REFERENCES digest.publish_snapshots(id) ON DELETE CASCADE,
    stage               TEXT NOT NULL
                        CHECK (stage IN ('candidate', 'upload', 'origin_verify', 'mirror_verify',
                                         'current_pointer', 'rollback', 'import')),
    outcome             TEXT NOT NULL CHECK (outcome IN ('started', 'succeeded', 'skipped', 'failed')),
    reason_code         TEXT,
    reason_detail       TEXT,
    actor               TEXT NOT NULL,
    request_id          TEXT,
    details             JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    CHECK (reason_code IS NULL OR reason_code ~ '^[a-z0-9_]+$')
);

CREATE INDEX publication_events_run_idx
    ON digest.publication_events (pipeline_run_id, created_at);
CREATE INDEX publication_events_snapshot_idx
    ON digest.publication_events (snapshot_id, created_at);
CREATE INDEX publication_events_failure_idx
    ON digest.publication_events (outcome, reason_code, created_at DESC);

CREATE TABLE digest.mirror_verifications (
    id                  BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    -- 独立镜像任务可能找不到对应上传快照；保留 NULL 并在 details 标记 unmatched。
    snapshot_id         BIGINT REFERENCES digest.publish_snapshots(id) ON DELETE CASCADE,
    pipeline_run_id     BIGINT REFERENCES digest.pipeline_runs(id) ON DELETE SET NULL,
    target_url          TEXT NOT NULL,
    trigger_source      TEXT NOT NULL CHECK (trigger_source IN ('scheduled', 'manual', 'import', 'unknown')),
    scheduled_for       TIMESTAMPTZ,
    attempt_no          INTEGER NOT NULL DEFAULT 1 CHECK (attempt_no > 0),
    status              TEXT NOT NULL CHECK (status IN ('running', 'verified', 'failed', 'skipped')),
    expected_sha256     TEXT CHECK (expected_sha256 IS NULL OR expected_sha256 ~ '^[0-9a-f]{64}$'),
    actual_sha256       TEXT CHECK (actual_sha256 IS NULL OR actual_sha256 ~ '^[0-9a-f]{64}$'),
    expected_md5        TEXT CHECK (expected_md5 IS NULL OR expected_md5 ~ '^[0-9a-f]{32}$'),
    actual_md5          TEXT CHECK (actual_md5 IS NULL OR actual_md5 ~ '^[0-9a-f]{32}$'),
    http_status         INTEGER CHECK (http_status IS NULL OR http_status BETWEEN 100 AND 599),
    checked_files       JSONB NOT NULL DEFAULT '[]'::jsonb,
    file_count          INTEGER CHECK (file_count IS NULL OR file_count >= 0),
    details             JSONB NOT NULL DEFAULT '{}'::jsonb,
    started_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    finished_at         TIMESTAMPTZ,
    error               TEXT,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (snapshot_id, target_url, attempt_no),
    CHECK (finished_at IS NULL OR finished_at >= started_at),
    CHECK (
        status <> 'verified'
        OR (expected_sha256 IS NOT NULL AND expected_sha256 = actual_sha256)
        OR (expected_md5 IS NOT NULL AND expected_md5 = actual_md5)
    )
);

CREATE INDEX mirror_verifications_snapshot_idx
    ON digest.mirror_verifications (snapshot_id, created_at DESC);
CREATE INDEX mirror_verifications_schedule_idx
    ON digest.mirror_verifications (scheduled_for, status);
CREATE INDEX mirror_verifications_status_idx
    ON digest.mirror_verifications (status, created_at DESC);
