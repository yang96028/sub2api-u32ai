CREATE TABLE IF NOT EXISTS u32_routing_scope (
    group_id bigint NOT NULL CHECK (group_id = 29),
    model text NOT NULL CHECK (model = 'gpt-6.2-sol'),
    account_id bigint NOT NULL REFERENCES accounts(id),
    revision bigint NOT NULL DEFAULT 0,
    state text NOT NULL DEFAULT 'active' CHECK (state IN ('active','system_paused')),
    max_request_micros bigint NOT NULL DEFAULT 0,
    valid_until timestamptz,
    route_fingerprint text NOT NULL DEFAULT '',
    updated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY(group_id,model,account_id)
);
CREATE TABLE IF NOT EXISTS u32_routing_operation (
    id text PRIMARY KEY,
    account_id bigint NOT NULL REFERENCES accounts(id),
    kind text NOT NULL,
    request_hash text NOT NULL,
    revision bigint NOT NULL,
    result jsonb NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS u32_routing_operation_scope ON u32_routing_operation(account_id,revision,kind,created_at DESC);
CREATE TABLE IF NOT EXISTS u32_routing_budget (
    id smallint PRIMARY KEY CHECK (id=1),
    daily_limit integer NOT NULL CHECK (daily_limit>=0),
    lifetime_limit_micros bigint NOT NULL CHECK (lifetime_limit_micros>=0)
);
INSERT INTO u32_routing_budget(id,daily_limit,lifetime_limit_micros) VALUES(1,96,10000000) ON CONFLICT (id) DO NOTHING;

-- A later native administrator edit owns the new policy. Drop only the
-- triplet quarantines from the superseded policy and fence its pending probes.
CREATE OR REPLACE FUNCTION u32_release_superseded_quarantines() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP='DELETE' OR NEW.value IS DISTINCT FROM OLD.value THEN
        UPDATE u32_routing_scope SET state='active', revision=revision+1, updated_at=now()
        WHERE group_id=29 AND model='gpt-6.2-sol' AND state='system_paused';
    END IF;
    RETURN NULL;
END
$$;
CREATE TRIGGER u32_routing_priority_change AFTER UPDATE OF value OR DELETE ON settings
    FOR EACH ROW WHEN (OLD.key='priority_scheduling_v1')
    EXECUTE FUNCTION u32_release_superseded_quarantines();
