-- Cover per-user dashboard totals and the platform breakdown without fetching wide usage rows.
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_usage_logs_user_dashboard_cover
    ON usage_logs (user_id, created_at)
    INCLUDE (input_tokens, output_tokens, cache_creation_tokens, cache_read_tokens,
             total_cost, actual_cost, duration_ms, group_id, account_id);
