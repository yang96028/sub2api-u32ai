package repository

import (
	"context"
	"database/sql"
	"time"

	"github.com/Wei-Shaw/sub2api/internal/service"
)

func readRepairBudget(ctx context.Context, q sqlQueryer) (b service.RepairBudget, err error) {
	err = scanSingleRow(ctx, q, `SELECT daily_limit,lifetime_limit_micros FROM u32_routing_budget WHERE id=1`, nil, &b.DailyLimit, &b.LifetimeLimitMicros)
	return
}
func (r *accountRepository) ReadRepairBudget(ctx context.Context) (service.RepairBudget, error) {
	return readRepairBudget(ctx, r.sql)
}

const repairSpendSQL = `SELECT COUNT(*) FILTER(WHERE created_at >= date_trunc('day',now() AT TIME ZONE 'Asia/Shanghai') AT TIME ZONE 'Asia/Shanghai' AND COALESCE(result->>'cost_basis','') <> 'not_dispatched'),COALESCE(SUM((result->>'charged_micros')::bigint),0) FROM u32_routing_operation WHERE kind='probe'`

// Called under the same transaction lock as reservation and budget changes, so
// concurrent submissions cannot spend the same remaining funds or daily slot.
func admitRepairBudget(ctx context.Context, tx *sql.Tx, maxCost int64) error {
	b, err := readRepairBudget(ctx, tx)
	if err != nil {
		return err
	}
	var count, spent int64
	if err = tx.QueryRowContext(ctx, repairSpendSQL).Scan(&count, &spent); err != nil {
		return err
	}
	if count >= b.DailyLimit || maxCost > b.LifetimeLimitMicros-spent {
		return service.ErrRepairBlocked
	}
	return nil
}
func (r *accountRepository) ChangeRepairBudget(ctx context.Context, expected, desired service.RepairBudget) error {
	db, ok := r.sql.(aiOpsBeginner)
	if !ok {
		return service.ErrRepairUnavailable
	}
	ctx, cancel := context.WithTimeout(ctx, 4*time.Second)
	defer cancel()
	tx, err := db.BeginTx(ctx, nil)
	if err != nil {
		return err
	}
	defer tx.Rollback()
	if _, err = tx.ExecContext(ctx, `SELECT pg_advisory_xact_lock(394029)`); err != nil {
		return err
	}
	current, err := readRepairBudget(ctx, tx)
	if err != nil {
		return err
	}
	if current != expected {
		return service.ErrRepairConflict
	}
	var count, spent int64
	if err = tx.QueryRowContext(ctx, repairSpendSQL).Scan(&count, &spent); err != nil {
		return err
	}
	if desired.LifetimeLimitMicros < spent {
		return service.ErrRepairBlocked
	}
	_, err = tx.ExecContext(ctx, `UPDATE u32_routing_budget SET daily_limit=$1,lifetime_limit_micros=$2 WHERE id=1`, desired.DailyLimit, desired.LifetimeLimitMicros)
	if err != nil {
		return err
	}
	return tx.Commit()
}
