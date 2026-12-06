package repository

import (
	"context"
	"database/sql"
	"errors"
	"fmt"
)

const dashboardUsageCoverMigration = "405_u32_dashboard_usage_cover_notx.sql"
const dashboardUsageCoverIndex = "idx_usage_logs_user_dashboard_cover"
const dashboardUsageCoverDefinition = "CREATE INDEX " + dashboardUsageCoverIndex + " ON public.usage_logs USING btree (user_id, created_at) INCLUDE (input_tokens, output_tokens, cache_creation_tokens, cache_read_tokens, total_cost, actual_cost, duration_ms, group_id, account_id)"

// The U32AI index was created operationally before this migration was shipped.
// IF NOT EXISTS alone could silently accept an unrelated or invalid index and
// label the migration applied. Verify the exact catalog definition and state.
func verifyDashboardCoverIndex(ctx context.Context, db migrationConnection, allowAbsent bool) error {
	var definition string
	var ready bool
	err := db.QueryRowContext(ctx, `SELECT pg_catalog.pg_get_indexdef(c.oid), i.indisvalid AND i.indisready AND i.indislive
		FROM pg_catalog.pg_class c
		JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
		LEFT JOIN pg_catalog.pg_index i ON i.indexrelid = c.oid
		WHERE n.nspname = 'public' AND c.relname = $1`, dashboardUsageCoverIndex).Scan(&definition, &ready)
	if allowAbsent && errors.Is(err, sql.ErrNoRows) {
		return nil
	}
	if err != nil {
		return fmt.Errorf("verify dashboard usage covering index: %w", err)
	}
	if !ready || definition != dashboardUsageCoverDefinition {
		return errors.New("dashboard usage covering index is invalid or has an unexpected definition; manual review required")
	}
	return nil
}
