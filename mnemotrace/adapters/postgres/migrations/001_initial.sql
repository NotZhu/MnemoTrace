CREATE DOMAIN mnemotrace.epoch_seconds AS double precision
    CHECK (VALUE >= -62135596800 AND VALUE < 253402300800);

CREATE TYPE mnemotrace.epoch_range AS RANGE (
    subtype = double precision,
    subtype_diff = pg_catalog.float8mi
);

CREATE TABLE mnemotrace.accounts (
    owner_id text COLLATE "C" PRIMARY KEY,
    default_space_id text COLLATE "C" NOT NULL
);

CREATE TABLE mnemotrace.spaces (
    space_id text COLLATE "C" PRIMARY KEY,
    owner_id text COLLATE "C" NOT NULL REFERENCES mnemotrace.accounts,
    name text NOT NULL,
    created_at mnemotrace.epoch_seconds NOT NULL,
    timezone text NOT NULL CHECK (timezone <> ''),
    purge_generation bigint NOT NULL DEFAULT 0,
    fact_revision bigint NOT NULL DEFAULT 0,
    memory_decay boolean NOT NULL DEFAULT false,
    profile_auto_refresh boolean NOT NULL DEFAULT false,
    profile_next_transition_at mnemotrace.epoch_seconds,
    session_summary_enabled boolean NOT NULL DEFAULT false,
    mcp_enabled_tools text[],
    mcp_instructions text CHECK (char_length(mcp_instructions) <= 4000),
    UNIQUE (owner_id, space_id)
);

ALTER TABLE mnemotrace.accounts ADD CONSTRAINT accounts_default_space_fkey
    FOREIGN KEY (owner_id, default_space_id)
    REFERENCES mnemotrace.spaces (owner_id, space_id) DEFERRABLE INITIALLY DEFERRED;

CREATE INDEX spaces_profile_next_transition
    ON mnemotrace.spaces (profile_next_transition_at, space_id)
    WHERE profile_auto_refresh AND profile_next_transition_at IS NOT NULL;

CREATE TABLE mnemotrace.api_keys (
    key_id text COLLATE "C" PRIMARY KEY,
    owner_id text COLLATE "C" NOT NULL REFERENCES mnemotrace.accounts,
    secret_hash bytea NOT NULL UNIQUE CHECK (octet_length(secret_hash) = 32),
    created_at timestamptz NOT NULL DEFAULT statement_timestamp(),
    revoked_at timestamptz
);

CREATE INDEX api_keys_by_owner ON mnemotrace.api_keys (owner_id, key_id);

CREATE TABLE mnemotrace.console_sessions (
    console_session_id text COLLATE "C" PRIMARY KEY,
    token_hash bytea NOT NULL UNIQUE CHECK (octet_length(token_hash) = 32),
    api_key_id text COLLATE "C" NOT NULL REFERENCES mnemotrace.api_keys (key_id),
    expires_at timestamptz NOT NULL
);

CREATE INDEX console_sessions_by_expiry
    ON mnemotrace.console_sessions (expires_at, console_session_id);

-- 运行角色可签发和查验会话，密钥 ID 仍由密钥管理角色读取。
CREATE FUNCTION mnemotrace.issue_console_session(
    session_id text, session_hash bytea, key_hash bytea
) RETURNS TABLE (console_session_id text, owner_id text, default_space_id text)
LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog, pg_temp
AS $$
    WITH issued AS (
        INSERT INTO mnemotrace.console_sessions AS session
            (console_session_id, token_hash, api_key_id, expires_at)
        SELECT session_id, session_hash, key_id, statement_timestamp() + interval '8 hours'
        FROM mnemotrace.api_keys
        WHERE secret_hash = key_hash AND revoked_at IS NULL
        RETURNING session.console_session_id, session.api_key_id
    )
    SELECT issued.console_session_id, key.owner_id, account.default_space_id
    FROM issued
    JOIN mnemotrace.api_keys AS key ON key.key_id = issued.api_key_id
    JOIN mnemotrace.accounts AS account ON account.owner_id = key.owner_id
$$;

CREATE FUNCTION mnemotrace.read_console_session(
    session_hash bytea
) RETURNS TABLE (console_session_id text, owner_id text, default_space_id text)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp
AS $$
    SELECT session.console_session_id, key.owner_id, account.default_space_id
    FROM mnemotrace.console_sessions AS session
    JOIN mnemotrace.api_keys AS key ON key.key_id = session.api_key_id
    JOIN mnemotrace.accounts AS account ON account.owner_id = key.owner_id
    WHERE session.token_hash = session_hash
        AND session.expires_at > statement_timestamp()
        AND key.revoked_at IS NULL
$$;

REVOKE EXECUTE ON FUNCTION mnemotrace.issue_console_session(text, bytea, bytea),
    mnemotrace.read_console_session(bytea) FROM PUBLIC;

CREATE TABLE mnemotrace.sessions (
    space_id text COLLATE "C" REFERENCES mnemotrace.spaces NOT NULL,
    session_id text COLLATE "C" NOT NULL,
    created_at timestamptz NOT NULL DEFAULT statement_timestamp(),
    PRIMARY KEY (space_id, session_id)
);

CREATE INDEX sessions_by_creation ON mnemotrace.sessions
    (space_id, created_at DESC, session_id);

-- 仅保留已擦除会话标识的摘要，防止迟到的写入重新创建会话。
CREATE TABLE mnemotrace.erased_sessions (
    space_id text COLLATE "C" NOT NULL REFERENCES mnemotrace.spaces ON DELETE CASCADE,
    session_hash bytea NOT NULL CHECK (octet_length(session_hash) = 32),
    PRIMARY KEY (space_id, session_hash)
);

CREATE TABLE mnemotrace.messages (
    space_id text COLLATE "C" REFERENCES mnemotrace.spaces NOT NULL,
    message_id text COLLATE "C" NOT NULL,
    session_id text COLLATE "C" NOT NULL,
    append_seq bigint GENERATED ALWAYS AS IDENTITY,
    role text NOT NULL,
    content text NOT NULL,
    sent_at mnemotrace.epoch_seconds,
    created_at mnemotrace.epoch_seconds NOT NULL,
    PRIMARY KEY (space_id, message_id),
    FOREIGN KEY (space_id, session_id) REFERENCES mnemotrace.sessions
);

CREATE INDEX messages_session_tail
    ON mnemotrace.messages (space_id, session_id, append_seq DESC);

CREATE TABLE mnemotrace.entities (
    space_id text COLLATE "C" REFERENCES mnemotrace.spaces NOT NULL,
    entity_id text COLLATE "C" NOT NULL,
    name_key text COLLATE "C" NOT NULL,
    name text NOT NULL,
    entity_type text NOT NULL DEFAULT 'Entity',
    created_at mnemotrace.epoch_seconds NOT NULL DEFAULT extract(epoch FROM statement_timestamp()),
    PRIMARY KEY (space_id, entity_id),
    CHECK (entity_type IN ('User', 'Entity', 'Location', 'Organization')),
    CHECK (entity_type <> 'User' OR (name = '用户' AND name_key = '用户'))
);

CREATE UNIQUE INDEX entities_user_unique
    ON mnemotrace.entities (space_id) WHERE entity_type = 'User';
CREATE UNIQUE INDEX entities_name_unique
    ON mnemotrace.entities (space_id, name_key) WHERE entity_type <> 'User';

-- 首签角色仅可写入刚创建的空间所需的固定用户。
CREATE VIEW mnemotrace.user_nodes AS
    SELECT * FROM mnemotrace.entities WHERE entity_type = 'User'
    WITH CASCADED CHECK OPTION;

CREATE DOMAIN mnemotrace.time_precision AS text
    CHECK (VALUE IN ('YEAR','MONTH','WEEK','DAY','HOUR','MINUTE','SECOND'));

CREATE FUNCTION mnemotrace.valid_schedule(data jsonb)
RETURNS boolean LANGUAGE plpgsql IMMUTABLE STRICT AS $$
DECLARE
    part jsonb;
BEGIN
    IF jsonb_typeof(data) <> 'object'
       OR NOT data ?& ARRAY['start','end','deadline']
       OR data - ARRAY['start','end','deadline'] <> '{}'::jsonb
       OR (data->'start' = 'null'::jsonb AND data->'deadline' = 'null'::jsonb)
    THEN RETURN false; END IF;
    FOR part IN SELECT value FROM jsonb_each(data) LOOP
        IF part = 'null'::jsonb THEN CONTINUE; END IF;
        IF jsonb_typeof(part) <> 'object'
           OR part - ARRAY['value','precision'] <> '{}'::jsonb
           OR jsonb_typeof(part->'value') IS DISTINCT FROM 'number'
           OR jsonb_typeof(part->'precision') IS DISTINCT FROM 'string'
        THEN RETURN false; END IF;
        PERFORM (part->>'value')::mnemotrace.epoch_seconds,
                (part->>'precision')::mnemotrace.time_precision;
    END LOOP;
    RETURN data->'end' = 'null'::jsonb OR (
        data->'start' <> 'null'::jsonb AND
        (data#>>'{start,value}')::double precision < (data#>>'{end,value}')::double precision
    );
END;
$$;

CREATE TABLE mnemotrace.facts (
    space_id text COLLATE "C" REFERENCES mnemotrace.spaces NOT NULL,
    fact_id text COLLATE "C" NOT NULL,
    subject_id text COLLATE "C" NOT NULL,
    predicate text COLLATE "C" NOT NULL,
    object_entity_id text COLLATE "C",
    object_value text,
    text text NOT NULL,
    kind text NOT NULL CHECK (kind IN ('STATE','EVENT','PLAN')),
    schedule jsonb CHECK (schedule IS NULL OR (kind = 'PLAN' AND mnemotrace.valid_schedule(schedule))),
    valid_at_precision mnemotrace.time_precision,
    invalid_at_precision mnemotrace.time_precision,
    valid_at mnemotrace.epoch_seconds,
    invalid_at mnemotrace.epoch_seconds,
    created_at mnemotrace.epoch_seconds NOT NULL,
    expired_at mnemotrace.epoch_seconds,
    labels text[] NOT NULL,
    sensitive boolean NOT NULL,
    source text NOT NULL,
    profile_groups text[] NOT NULL DEFAULT '{}',
    PRIMARY KEY (space_id, fact_id),
    FOREIGN KEY (space_id, subject_id) REFERENCES mnemotrace.entities,
    FOREIGN KEY (space_id, object_entity_id) REFERENCES mnemotrace.entities,
    CHECK (num_nonnulls(object_entity_id, object_value) = 1),
    CHECK ((invalid_at IS NULL) = (expired_at IS NULL)),
    CHECK ((valid_at IS NULL) = (valid_at_precision IS NULL)),
    CHECK ((invalid_at IS NULL) = (invalid_at_precision IS NULL)),
    CHECK (valid_at < invalid_at),
    CHECK (created_at <= expired_at),
    CHECK (cardinality(profile_groups) <= 4 AND array_position(profile_groups, NULL) IS NULL
        AND profile_groups <@ ARRAY['basic', 'communication_preferences', 'preferences', 'constraints']::text[])
);

CREATE INDEX facts_timeline
    ON mnemotrace.facts (space_id, created_at DESC, fact_id);
CREATE INDEX facts_event_timeline
    ON mnemotrace.facts (space_id, valid_at DESC, fact_id)
    WHERE valid_at IS NOT NULL;
CREATE INDEX facts_slot
    ON mnemotrace.facts (space_id, subject_id, predicate, created_at DESC, fact_id);
CREATE INDEX facts_cutoff
    ON mnemotrace.facts (space_id, invalid_at) WHERE invalid_at IS NOT NULL;
CREATE INDEX facts_edges_out
    ON mnemotrace.facts (space_id, subject_id, valid_at DESC NULLS LAST, fact_id)
    WHERE object_entity_id IS NOT NULL;
CREATE INDEX facts_edges_in
    ON mnemotrace.facts (space_id, object_entity_id, valid_at DESC NULLS LAST, fact_id)
    WHERE object_entity_id IS NOT NULL;
CREATE INDEX facts_labels ON mnemotrace.facts USING gin (labels);
CREATE INDEX facts_text_pgroonga ON mnemotrace.facts USING pgroonga (
    space_id public.pgroonga_text_term_search_ops_v2,
    text public.pgroonga_text_full_text_search_ops_v2
) WITH (
    plugins = 'token_filters/stem',
    tokenizer = 'TokenBigram',
    full_text_search_normalizer = 'NormalizerNFKC150',
    prefix_search_normalizer = '',
    token_filters = 'TokenFilterStem'
);
CREATE INDEX facts_profile_validity_1
    ON mnemotrace.facts USING gist (space_id public.gist_text_ops, subject_id public.gist_text_ops,
        mnemotrace.epoch_range(valid_at, invalid_at, '[)'))
    WHERE source = 'extracted' AND NOT sensitive
      AND profile_groups @> ARRAY['basic']::text[];
CREATE INDEX facts_profile_validity_2
    ON mnemotrace.facts USING gist (space_id public.gist_text_ops, subject_id public.gist_text_ops,
        mnemotrace.epoch_range(valid_at, invalid_at, '[)'))
    WHERE source = 'extracted' AND NOT sensitive
      AND profile_groups @> ARRAY['communication_preferences']::text[];
CREATE INDEX facts_profile_validity_3
    ON mnemotrace.facts USING gist (space_id public.gist_text_ops, subject_id public.gist_text_ops,
        mnemotrace.epoch_range(valid_at, invalid_at, '[)'))
    WHERE source = 'extracted' AND NOT sensitive
      AND profile_groups @> ARRAY['preferences']::text[];
CREATE INDEX facts_profile_validity_4
    ON mnemotrace.facts USING gist (space_id public.gist_text_ops, subject_id public.gist_text_ops,
        mnemotrace.epoch_range(valid_at, invalid_at, '[)'))
    WHERE source = 'extracted' AND NOT sensitive
      AND profile_groups @> ARRAY['constraints']::text[];
CREATE INDEX facts_profile_activation_1
    ON mnemotrace.facts (space_id, subject_id, valid_at)
    WHERE source = 'extracted' AND NOT sensitive AND valid_at IS NOT NULL
      AND profile_groups @> ARRAY['basic']::text[];
CREATE INDEX facts_profile_activation_2
    ON mnemotrace.facts (space_id, subject_id, valid_at)
    WHERE source = 'extracted' AND NOT sensitive AND valid_at IS NOT NULL
      AND profile_groups @> ARRAY['communication_preferences']::text[];
CREATE INDEX facts_profile_activation_3
    ON mnemotrace.facts (space_id, subject_id, valid_at)
    WHERE source = 'extracted' AND NOT sensitive AND valid_at IS NOT NULL
      AND profile_groups @> ARRAY['preferences']::text[];
CREATE INDEX facts_profile_activation_4
    ON mnemotrace.facts (space_id, subject_id, valid_at)
    WHERE source = 'extracted' AND NOT sensitive AND valid_at IS NOT NULL
      AND profile_groups @> ARRAY['constraints']::text[];
CREATE INDEX facts_profile_expiry_1
    ON mnemotrace.facts (space_id, subject_id, invalid_at)
    WHERE source = 'extracted' AND NOT sensitive AND invalid_at IS NOT NULL
      AND profile_groups @> ARRAY['basic']::text[];
CREATE INDEX facts_profile_expiry_2
    ON mnemotrace.facts (space_id, subject_id, invalid_at)
    WHERE source = 'extracted' AND NOT sensitive AND invalid_at IS NOT NULL
      AND profile_groups @> ARRAY['communication_preferences']::text[];
CREATE INDEX facts_profile_expiry_3
    ON mnemotrace.facts (space_id, subject_id, invalid_at)
    WHERE source = 'extracted' AND NOT sensitive AND invalid_at IS NOT NULL
      AND profile_groups @> ARRAY['preferences']::text[];
CREATE INDEX facts_profile_expiry_4
    ON mnemotrace.facts (space_id, subject_id, invalid_at)
    WHERE source = 'extracted' AND NOT sensitive AND invalid_at IS NOT NULL
      AND profile_groups @> ARRAY['constraints']::text[];

CREATE TABLE mnemotrace.fact_provenance (
    space_id text COLLATE "C" NOT NULL,
    fact_id text COLLATE "C" NOT NULL,
    position integer NOT NULL,
    message_id text COLLATE "C" NOT NULL,
    PRIMARY KEY (space_id, fact_id, position),
    UNIQUE (space_id, fact_id, message_id),
    FOREIGN KEY (space_id, fact_id) REFERENCES mnemotrace.facts ON DELETE CASCADE,
    FOREIGN KEY (space_id, message_id) REFERENCES mnemotrace.messages
);

CREATE INDEX fact_provenance_message
    ON mnemotrace.fact_provenance (space_id, message_id, fact_id);

CREATE TABLE mnemotrace.fact_salience (
    space_id text COLLATE "C" NOT NULL,
    fact_id text COLLATE "C" NOT NULL,
    salience double precision NOT NULL CHECK (salience BETWEEN 1.0 AND 3.0),
    last_access mnemotrace.epoch_seconds,
    PRIMARY KEY (space_id, fact_id),
    FOREIGN KEY (space_id, fact_id) REFERENCES mnemotrace.facts ON DELETE CASCADE,
    CONSTRAINT fact_salience_last_access_required CHECK (salience <= 1.0 OR last_access IS NOT NULL)
);

CREATE TABLE mnemotrace.embedding_spaces (
    space_id text COLLATE "C" REFERENCES mnemotrace.spaces NOT NULL,
    embedding_space text COLLATE "C" NOT NULL,
    dim integer NOT NULL CHECK (dim > 0),
    PRIMARY KEY (space_id, embedding_space),
    UNIQUE (space_id, embedding_space, dim)
);

CREATE TABLE mnemotrace.fact_vectors (
    space_id text COLLATE "C" NOT NULL,
    embedding_space text COLLATE "C" NOT NULL,
    fact_id text COLLATE "C" NOT NULL,
    dim integer NOT NULL,
    embedding public.vector NOT NULL,
    PRIMARY KEY (space_id, embedding_space, fact_id),
    FOREIGN KEY (space_id, fact_id) REFERENCES mnemotrace.facts ON DELETE CASCADE,
    FOREIGN KEY (space_id, embedding_space, dim)
        REFERENCES mnemotrace.embedding_spaces (space_id, embedding_space, dim),
    CHECK (public.vector_dims(embedding) = dim),
    CHECK (public.vector_norm(embedding) > 0)
);

CREATE INDEX fact_vectors_fact ON mnemotrace.fact_vectors (space_id, fact_id);

CREATE TABLE mnemotrace.remember_operations (
    operation_id text COLLATE "C" PRIMARY KEY,
    space_id text COLLATE "C" NOT NULL,
    session_id text COLLATE "C" NOT NULL,
    enqueue_order bigint GENERATED ALWAYS AS IDENTITY,
    request_hash bytea NOT NULL CHECK (octet_length(request_hash) = 32),
    messages jsonb,
    status text NOT NULL DEFAULT 'queued'
        CHECK (status IN ('queued', 'running', 'succeeded', 'failed')),
    attempts integer NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    created_at timestamptz NOT NULL DEFAULT statement_timestamp(),
    updated_at timestamptz NOT NULL DEFAULT statement_timestamp(),
    next_retry_at timestamptz,
    lease_token text,
    lease_until timestamptz,
    message_ids text[],
    fact_change_count integer CHECK (fact_change_count >= 0),
    error_code text,
    error_stage text CHECK (error_stage IN ('extraction', 'embedding', 'adjudication', 'publish')),
    CONSTRAINT remember_operations_space_operation_key UNIQUE (space_id, operation_id),
    FOREIGN KEY (space_id, session_id)
        REFERENCES mnemotrace.sessions (space_id, session_id) ON DELETE CASCADE,
    CHECK ((status IN ('queued', 'running')) = (messages IS NOT NULL)),
    CHECK ((status = 'running') = (lease_token IS NOT NULL)),
    CHECK ((status = 'running') = (lease_until IS NOT NULL)),
    CHECK (status = 'queued' OR next_retry_at IS NULL),
    CHECK ((status = 'succeeded') = (message_ids IS NOT NULL)),
    CHECK ((status = 'succeeded') = (fact_change_count IS NOT NULL)),
    CHECK ((status = 'failed') = (error_code IS NOT NULL)),
    CHECK (status = 'failed' OR error_stage IS NULL)
);

CREATE INDEX remember_operations_by_session ON mnemotrace.remember_operations
    (space_id, session_id, enqueue_order DESC);
CREATE INDEX remember_operations_pending_by_session ON mnemotrace.remember_operations
    (space_id, session_id, enqueue_order) WHERE status IN ('queued', 'running');
CREATE INDEX remember_operations_pending ON mnemotrace.remember_operations
    (enqueue_order) WHERE status IN ('queued', 'running');
CREATE INDEX remember_operations_by_space_order
    ON mnemotrace.remember_operations (space_id, enqueue_order DESC);
CREATE INDEX remember_operations_by_status_order
    ON mnemotrace.remember_operations (space_id, status, enqueue_order DESC);

-- 写入任务随会话擦除时保留幂等键哈希，拒绝迟到的请求重放。
CREATE TABLE mnemotrace.remember_receipts (
    space_id text COLLATE "C" NOT NULL REFERENCES mnemotrace.spaces ON DELETE CASCADE,
    key_hash bytea NOT NULL CHECK (octet_length(key_hash) = 32),
    remember_id text COLLATE "C",
    PRIMARY KEY (space_id, key_hash),
    FOREIGN KEY (space_id, remember_id)
        REFERENCES mnemotrace.remember_operations (space_id, operation_id)
        ON DELETE SET NULL (remember_id)
);

CREATE INDEX receipts_by_operation
    ON mnemotrace.remember_receipts (space_id, remember_id)
    WHERE remember_id IS NOT NULL;

CREATE TABLE mnemotrace.fact_changes (
    space_id text COLLATE "C" NOT NULL,
    fact_id text COLLATE "C" NOT NULL,
    cursor bigint GENERATED ALWAYS AS IDENTITY,
    changed_at mnemotrace.epoch_seconds NOT NULL,
    before jsonb,
    after jsonb NOT NULL,
    source_message_ids text[] NOT NULL,
    operation_id text COLLATE "C",
    PRIMARY KEY (space_id, fact_id, cursor),
    FOREIGN KEY (space_id, fact_id) REFERENCES mnemotrace.facts ON DELETE CASCADE,
    CONSTRAINT fact_changes_operation_in_space
        FOREIGN KEY (space_id, operation_id)
        REFERENCES mnemotrace.remember_operations (space_id, operation_id)
        ON DELETE SET NULL (operation_id)
);

CREATE INDEX fact_changes_sources
    ON mnemotrace.fact_changes USING gin (source_message_ids);
CREATE INDEX fact_changes_by_space_cursor ON mnemotrace.fact_changes (space_id, cursor);
CREATE INDEX fact_changes_by_operation
    ON mnemotrace.fact_changes (operation_id, space_id, cursor DESC)
    WHERE operation_id IS NOT NULL;

CREATE TABLE mnemotrace.fact_change_triggers (
    space_id text COLLATE "C" NOT NULL,
    fact_id text COLLATE "C" NOT NULL,
    cursor bigint NOT NULL,
    position integer NOT NULL CHECK (position >= 0),
    trigger_fact_id text COLLATE "C" NOT NULL,
    valid_end mnemotrace.epoch_seconds NOT NULL,
    valid_end_precision mnemotrace.time_precision NOT NULL,
    source_message_ids text[] NOT NULL,
    PRIMARY KEY (space_id, fact_id, cursor, position),
    FOREIGN KEY (space_id, fact_id, cursor)
        REFERENCES mnemotrace.fact_changes ON DELETE CASCADE,
    FOREIGN KEY (space_id, trigger_fact_id) REFERENCES mnemotrace.facts
);

CREATE INDEX fact_change_triggers_cause
    ON mnemotrace.fact_change_triggers (space_id, trigger_fact_id);

CREATE TABLE mnemotrace.fact_current_cutoffs (
    space_id text COLLATE "C" NOT NULL,
    fact_id text COLLATE "C" NOT NULL,
    cursor bigint NOT NULL,
    position integer NOT NULL,
    PRIMARY KEY (space_id, fact_id),
    FOREIGN KEY (space_id, fact_id, cursor, position)
        REFERENCES mnemotrace.fact_change_triggers ON DELETE CASCADE
);

CREATE TABLE mnemotrace.space_purge_keys (
    space_id text COLLATE "C" REFERENCES mnemotrace.spaces ON DELETE CASCADE,
    key_hash bytea NOT NULL CHECK (octet_length(key_hash) = 32),
    PRIMARY KEY (space_id, key_hash)
);

CREATE TABLE mnemotrace.profiles (
    space_id text COLLATE "C" PRIMARY KEY REFERENCES mnemotrace.spaces,
    data jsonb NOT NULL,
    updated_at mnemotrace.epoch_seconds NOT NULL
);

CREATE TABLE mnemotrace.profile_refreshes (
    space_id text COLLATE "C" PRIMARY KEY REFERENCES mnemotrace.spaces ON DELETE CASCADE,
    request_version bigint NOT NULL DEFAULT 1 CHECK (request_version > 0),
    status text NOT NULL DEFAULT 'queued'
        CHECK (status IN ('idle', 'queued', 'running', 'succeeded', 'failed')),
    available_at timestamptz DEFAULT statement_timestamp(),
    attempts integer NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    lease_token text,
    lease_until timestamptz,
    error_code text,
    trigger_kind text NOT NULL DEFAULT 'manual' CHECK (trigger_kind IN ('manual', 'auto')),
    auto_started boolean NOT NULL DEFAULT false,
    followup_at timestamptz,
    CHECK ((status = 'queued') = (available_at IS NOT NULL)),
    CHECK ((status = 'running') = (lease_token IS NOT NULL)),
    CHECK ((status = 'running') = (lease_until IS NOT NULL)),
    CHECK ((status = 'failed') = (error_code IS NOT NULL)),
    CHECK (followup_at IS NULL OR status IN ('queued', 'running'))
);

CREATE INDEX profile_refreshes_pending ON mnemotrace.profile_refreshes
    ((COALESCE(available_at, lease_until)), space_id)
    WHERE status IN ('queued', 'running');

CREATE TABLE mnemotrace.profile_group_refreshes (
    space_id text COLLATE "C" REFERENCES mnemotrace.spaces ON DELETE CASCADE NOT NULL,
    group_name text NOT NULL CHECK (group_name IN ('basic', 'communication_preferences', 'preferences', 'constraints')),
    target_revision bigint NOT NULL DEFAULT 0,
    published_revision bigint NOT NULL DEFAULT 0,
    transition_at mnemotrace.epoch_seconds,
    PRIMARY KEY (space_id, group_name),
    CHECK (target_revision >= published_revision AND published_revision >= 0)
);

CREATE TABLE mnemotrace.session_summaries (
    space_id text COLLATE "C" NOT NULL,
    session_id text COLLATE "C" NOT NULL,
    summary_text text CHECK (char_length(summary_text) <= 2000),
    covered_through_seq bigint CHECK (covered_through_seq > 0),
    updated_at timestamptz,
    eligible_through_seq bigint NOT NULL CHECK (eligible_through_seq > 0),
    target_seq bigint,
    status text NOT NULL CHECK (status IN ('idle', 'queued', 'running', 'failed')),
    available_at timestamptz,
    followup_at timestamptz,
    attempts integer NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    lease_token text,
    lease_until timestamptz,
    error_code text,
    PRIMARY KEY (space_id, session_id),
    FOREIGN KEY (space_id, session_id) REFERENCES mnemotrace.sessions ON DELETE CASCADE,
    CHECK ((summary_text IS NULL) = (covered_through_seq IS NULL)),
    CHECK ((updated_at IS NULL) = (covered_through_seq IS NULL)),
    CHECK (covered_through_seq <= eligible_through_seq),
    CHECK (target_seq > COALESCE(covered_through_seq, 0) AND target_seq <= eligible_through_seq),
    CHECK (target_seq IS NULL OR status IN ('queued', 'running')),
    CHECK (followup_at IS NULL OR target_seq IS NOT NULL),
    CHECK ((status = 'queued') = (available_at IS NOT NULL)),
    CHECK ((status = 'running') = (lease_token IS NOT NULL)),
    CHECK ((status = 'running') = (lease_until IS NOT NULL)),
    CHECK (status <> 'running' OR target_seq IS NOT NULL),
    CHECK ((status = 'failed') = (error_code IS NOT NULL))
);

CREATE INDEX session_summaries_pending ON mnemotrace.session_summaries
    ((COALESCE(available_at, lease_until)), space_id, session_id)
    WHERE status IN ('queued', 'running');
