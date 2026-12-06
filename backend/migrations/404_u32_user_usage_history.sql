-- Display-only history. No billing, wallet, or upstream aggregation triggers.
CREATE TABLE u32_usage_history (LIKE usage_logs INCLUDING DEFAULTS);
ALTER TABLE u32_usage_history ALTER COLUMN id DROP DEFAULT;
ALTER TABLE u32_usage_history ADD COLUMN history_counted boolean NOT NULL DEFAULT true;
ALTER TABLE u32_usage_history ADD CONSTRAINT u32_usage_history_owner CHECK (user_id = 29);
ALTER TABLE u32_usage_history ADD PRIMARY KEY (id, created_at);
CREATE INDEX u32_usage_history_created_idx ON u32_usage_history (created_at DESC, id DESC);

-- Mirror writes before normal deletion or partition expiry can remove the source.
CREATE FUNCTION u32_copy_usage_history() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'UPDATE' THEN
        DELETE FROM u32_usage_history WHERE id = OLD.id AND created_at = OLD.created_at;
    END IF;
    INSERT INTO u32_usage_history
    SELECT (jsonb_populate_record(NULL::u32_usage_history, to_jsonb(NEW) || '{"history_counted":true}'::jsonb)).*
    ON CONFLICT DO NOTHING;
    RETURN NEW;
END;
$$;
CREATE TRIGGER u32_copy_usage_history AFTER INSERT OR UPDATE ON usage_logs
FOR EACH ROW WHEN (NEW.user_id = 29) EXECUTE FUNCTION u32_copy_usage_history();
INSERT INTO u32_usage_history SELECT u.*, true FROM usage_logs u WHERE u.user_id = 29;

DO $$
BEGIN
    IF to_regclass('legacy_newapi_usage_logs') IS NULL THEN
        RETURN;
    END IF;
    INSERT INTO u32_usage_history (
        id, user_id, api_key_id, account_id, request_id, upstream_request_id, model,
        requested_model, input_tokens, output_tokens, cache_creation_tokens, cache_read_tokens,
        actual_cost, total_cost, rate_multiplier, duration_ms, stream, created_at,
        inbound_endpoint, billing_mode, history_counted
    )
    SELECT -l.source_log_id, l.target_user_id, COALESCE(k.target_api_key_id, 0), 0,
           NULLIF(meta.j->>'request_id', ''), NULLIF(meta.j->>'upstream_request_id', ''),
           COALESCE(l.model_name, ''), NULLIF(l.model_name, ''), COALESCE(l.prompt_tokens, 0),
           COALESCE(l.completion_tokens, 0), COALESCE(l.legacy_cache_creation_tokens, 0),
           COALESCE(l.legacy_cache_read_tokens, 0), cost.actual,
           CASE WHEN l.log_type = 2 AND ratio.value > 0 THEN cost.actual / ratio.value ELSE cost.actual END,
           COALESCE(NULLIF(ratio.value, 0), 1), l.legacy_duration_ms, COALESCE(meta.j->>'is_stream' = 'true', false),
           to_timestamp(l.source_created_at), NULLIF(details.j->>'request_path', ''),
           CASE WHEN details.j->>'billing_mode' = 'tiered_expr' THEN 'token' END, l.log_type = 2
    FROM legacy_newapi_usage_logs l
    LEFT JOIN legacy_newapi_token_mappings k ON k.source_token_id = l.source_token_id AND k.target_user_id = l.target_user_id
    CROSS JOIN LATERAL (SELECT l.source_metadata::jsonb AS j) meta
    CROSS JOIN LATERAL (SELECT CASE jsonb_typeof(meta.j->'other')
        WHEN 'object' THEN meta.j->'other'
        WHEN 'string' THEN CASE WHEN pg_input_is_valid(meta.j->>'other', 'jsonb') THEN (meta.j->>'other')::jsonb END END AS j) details
    CROSS JOIN LATERAL (SELECT CASE
        WHEN jsonb_typeof(details.j->'user_group_ratio') = 'number' AND (details.j->>'user_group_ratio')::numeric BETWEEN 0.0001 AND 10000
            THEN (details.j->>'user_group_ratio')::numeric
        WHEN jsonb_typeof(details.j->'group_ratio') = 'number' AND (details.j->>'group_ratio')::numeric BETWEEN 0.0001 AND 10000
            THEN (details.j->>'group_ratio')::numeric END AS value) ratio
    CROSS JOIN LATERAL (SELECT CASE WHEN l.log_type = 2 THEN l.quota::numeric / 500000 ELSE 0 END AS actual) cost
    WHERE l.target_user_id = 29 AND l.source_log_id > 0
    ON CONFLICT DO NOTHING;
END;
$$;
