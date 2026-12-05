-- Phase 2 / V001: Zhihu search evidence, topic timelines and viewpoint provenance.
-- Applied only through CloudBase's migration history to the explicit test instance.

CREATE EXTENSION IF NOT EXISTS vector WITH SCHEMA public;

CREATE TABLE digest.search_ingests (
    id                  BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    ingest_key          TEXT NOT NULL UNIQUE,
    provider            TEXT NOT NULL DEFAULT 'zhihu',
    endpoint            TEXT NOT NULL DEFAULT '/api/v1/content/zhihu_search',
    query_text          TEXT NOT NULL CHECK (length(btrim(query_text)) > 0),
    requested_count     INTEGER NOT NULL CHECK (requested_count > 0),
    captured_at         TIMESTAMPTZ NOT NULL,
    status              TEXT NOT NULL CHECK (status IN ('received', 'processed', 'failed')),
    raw_payload         JSONB NOT NULL,
    raw_payload_sha256  TEXT NOT NULL CHECK (raw_payload_sha256 ~ '^[0-9a-f]{64}$'),
    item_count          INTEGER NOT NULL DEFAULT 0 CHECK (item_count >= 0),
    acceptance_only     BOOLEAN NOT NULL DEFAULT FALSE,
    details             JSONB NOT NULL DEFAULT '{}'::jsonb,
    error               TEXT,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX search_ingests_query_idx
    ON digest.search_ingests (query_text, captured_at DESC);
CREATE INDEX search_ingests_acceptance_idx
    ON digest.search_ingests (acceptance_only, created_at DESC);

CREATE TABLE digest.raw_search_items (
    id                      BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    search_ingest_id        BIGINT NOT NULL REFERENCES digest.search_ingests(id) ON DELETE CASCADE,
    position                INTEGER NOT NULL CHECK (position > 0),
    item_key                TEXT NOT NULL,
    question_id             TEXT,
    answer_id               TEXT,
    title                   TEXT NOT NULL DEFAULT '',
    url                     TEXT,
    content_text            TEXT NOT NULL DEFAULT '',
    author_name             TEXT,
    vote_up_count           INTEGER CHECK (vote_up_count IS NULL OR vote_up_count >= 0),
    authority_level         TEXT,
    source_updated_at       TIMESTAMPTZ,
    source_updated_on       DATE,
    source_time_precision   TEXT NOT NULL DEFAULT 'unknown'
                            CHECK (source_time_precision IN ('unknown', 'day', 'minute', 'second')),
    raw_payload             JSONB NOT NULL,
    raw_payload_sha256      TEXT NOT NULL CHECK (raw_payload_sha256 ~ '^[0-9a-f]{64}$'),
    embedding               vector(1024),
    embedding_model         TEXT,
    embedding_input_sha256  TEXT CHECK (embedding_input_sha256 IS NULL OR embedding_input_sha256 ~ '^[0-9a-f]{64}$'),
    created_at              TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (search_ingest_id, position),
    UNIQUE (search_ingest_id, item_key),
    CHECK (
        (source_time_precision = 'unknown' AND source_updated_at IS NULL AND source_updated_on IS NULL)
        OR (source_time_precision = 'day' AND source_updated_at IS NULL AND source_updated_on IS NOT NULL)
        OR (source_time_precision IN ('minute', 'second') AND source_updated_at IS NOT NULL)
    ),
    CHECK (
        (embedding IS NULL AND embedding_model IS NULL AND embedding_input_sha256 IS NULL)
        OR (embedding IS NOT NULL AND embedding_model IS NOT NULL AND embedding_input_sha256 IS NOT NULL)
    )
);

CREATE INDEX raw_search_items_question_idx
    ON digest.raw_search_items (question_id, id);
CREATE INDEX raw_search_items_answer_idx
    ON digest.raw_search_items (answer_id, id)
    WHERE answer_id IS NOT NULL;
CREATE INDEX raw_search_items_hash_idx
    ON digest.raw_search_items (raw_payload_sha256, id);
CREATE INDEX raw_search_items_embedding_idx
    ON digest.raw_search_items USING hnsw (embedding vector_cosine_ops);

CREATE TABLE digest.topics (
    id                      BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    topic_key               TEXT NOT NULL UNIQUE,
    title                   TEXT NOT NULL CHECK (length(btrim(title)) > 0),
    normalized_title        TEXT NOT NULL,
    summary                 TEXT NOT NULL DEFAULT '',
    main_claim              TEXT NOT NULL DEFAULT '',
    secondary_claim         TEXT NOT NULL DEFAULT '',
    discussion_prompt       TEXT NOT NULL DEFAULT '',
    discussion_url          TEXT,
    ai_provenance           JSONB NOT NULL DEFAULT '{}'::jsonb,
    embedding               vector(1024),
    embedding_model         TEXT,
    embedding_input_sha256  TEXT CHECK (embedding_input_sha256 IS NULL OR embedding_input_sha256 ~ '^[0-9a-f]{64}$'),
    created_at              TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at              TIMESTAMPTZ NOT NULL DEFAULT now(),
    CHECK (
        (embedding IS NULL AND embedding_model IS NULL AND embedding_input_sha256 IS NULL)
        OR (embedding IS NOT NULL AND embedding_model IS NOT NULL AND embedding_input_sha256 IS NOT NULL)
    )
);

CREATE INDEX topics_normalized_title_idx ON digest.topics (normalized_title, updated_at DESC);

CREATE TABLE digest.topic_events (
    id                  BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    topic_id            BIGINT NOT NULL REFERENCES digest.topics(id) ON DELETE CASCADE,
    event_key           TEXT NOT NULL,
    identity_key        TEXT NOT NULL UNIQUE,
    title               TEXT NOT NULL CHECK (length(btrim(title)) > 0),
    summary             TEXT NOT NULL DEFAULT '',
    occurred_at         TIMESTAMPTZ,
    occurred_on         DATE,
    occurred_precision  TEXT NOT NULL DEFAULT 'unknown'
                        CHECK (occurred_precision IN ('unknown', 'day', 'minute', 'second')),
    ai_provenance       JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (topic_id, event_key),
    CHECK (
        (occurred_precision = 'unknown' AND occurred_at IS NULL AND occurred_on IS NULL)
        OR (occurred_precision = 'day' AND occurred_at IS NULL AND occurred_on IS NOT NULL)
        OR (occurred_precision IN ('minute', 'second') AND occurred_at IS NOT NULL)
    )
);

CREATE INDEX topic_events_timeline_idx
    ON digest.topic_events (topic_id, occurred_on, occurred_at, id);
CREATE INDEX topic_events_precision_idx
    ON digest.topic_events (occurred_precision, occurred_on);

CREATE TABLE digest.event_sources (
    id                  BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    event_id            BIGINT NOT NULL REFERENCES digest.topic_events(id) ON DELETE CASCADE,
    raw_search_item_id  BIGINT NOT NULL REFERENCES digest.raw_search_items(id) ON DELETE CASCADE,
    relation            TEXT NOT NULL DEFAULT 'primary'
                        CHECK (relation IN ('primary', 'supporting', 'related')),
    source_order        INTEGER NOT NULL DEFAULT 1 CHECK (source_order > 0),
    evidence_note       TEXT NOT NULL DEFAULT '',
    created_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (event_id, raw_search_item_id)
);

CREATE INDEX event_sources_item_idx ON digest.event_sources (raw_search_item_id, event_id);

CREATE TABLE digest.topic_candidate_links (
    id                  BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    raw_search_item_id  BIGINT NOT NULL REFERENCES digest.raw_search_items(id) ON DELETE CASCADE,
    topic_id            BIGINT NOT NULL REFERENCES digest.topics(id) ON DELETE CASCADE,
    event_id            BIGINT REFERENCES digest.topic_events(id) ON DELETE CASCADE,
    method              TEXT NOT NULL
                        CHECK (method IN ('exact_question', 'exact_answer', 'exact_url',
                                          'exact_payload', 'embedding', 'ai', 'manual')),
    status              TEXT NOT NULL CHECK (status IN ('proposed', 'accepted', 'rejected')),
    similarity_score    DOUBLE PRECISION CHECK (similarity_score IS NULL OR similarity_score BETWEEN -1 AND 1),
    evidence            JSONB NOT NULL DEFAULT '{}'::jsonb,
    reason_code         TEXT,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    decided_at          TIMESTAMPTZ,
    UNIQUE (raw_search_item_id, topic_id, method),
    CHECK (reason_code IS NULL OR reason_code ~ '^[a-z0-9_]+$'),
    CHECK (method <> 'embedding' OR similarity_score IS NOT NULL),
    CHECK (status = 'proposed' OR decided_at IS NOT NULL)
);

CREATE INDEX topic_candidate_links_review_idx
    ON digest.topic_candidate_links (status, method, similarity_score DESC, created_at DESC);
CREATE INDEX topic_candidate_links_topic_idx
    ON digest.topic_candidate_links (topic_id, status, created_at DESC);

CREATE TABLE digest.viewpoints (
    id                  BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    topic_id            BIGINT NOT NULL REFERENCES digest.topics(id) ON DELETE CASCADE,
    viewpoint_key       TEXT NOT NULL,
    label               TEXT NOT NULL CHECK (length(btrim(label)) > 0),
    claim               TEXT NOT NULL CHECK (length(btrim(claim)) > 0),
    stance              TEXT NOT NULL DEFAULT 'other'
                        CHECK (stance IN ('main', 'secondary', 'a', 'b', 'other')),
    sort_order          INTEGER NOT NULL DEFAULT 1 CHECK (sort_order > 0),
    ai_provenance       JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (topic_id, viewpoint_key)
);

CREATE INDEX viewpoints_topic_idx ON digest.viewpoints (topic_id, sort_order, id);

CREATE TABLE digest.viewpoint_sources (
    id                  BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    viewpoint_id        BIGINT NOT NULL REFERENCES digest.viewpoints(id) ON DELETE CASCADE,
    raw_search_item_id  BIGINT NOT NULL REFERENCES digest.raw_search_items(id) ON DELETE CASCADE,
    relation            TEXT NOT NULL DEFAULT 'supports'
                        CHECK (relation IN ('supports', 'quotes', 'context')),
    excerpt             TEXT NOT NULL DEFAULT '',
    created_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (viewpoint_id, raw_search_item_id)
);

CREATE INDEX viewpoint_sources_item_idx
    ON digest.viewpoint_sources (raw_search_item_id, viewpoint_id);
