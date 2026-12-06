package repository

import (
	"context"
	"database/sql"
	"encoding/json"
	"errors"
	"reflect"
	"time"

	"github.com/Wei-Shaw/sub2api/internal/service"
)

func (r *accountRepository) CompareRepairPriority(ctx context.Context, expected, desired service.PrioritySchedulingConfig) error {
	db, ok := r.sql.(aiOpsBeginner)
	if !ok {
		return service.ErrRepairUnavailable
	}
	ctx, cancel := context.WithTimeout(ctx, 5*time.Second)
	defer cancel()
	tx, err := db.BeginTx(ctx, nil)
	if err != nil {
		return err
	}
	defer tx.Rollback()
	if _, err = tx.ExecContext(ctx, `SELECT pg_advisory_xact_lock(394029)`); err != nil {
		return err
	}
	if desired.Enabled {
		policy, err := readWorkbenchPolicy(ctx, tx)
		if err != nil {
			return err
		}
		if policy.Mode == "active" {
			return service.ErrRepairConflict
		}
	}
	// Establish the row via a conditional insert, then lock it. Concurrent
	// native upserts participate in the same PostgreSQL row lock.
	defaults := service.DefaultPrioritySchedulingConfig()
	initial, _ := json.Marshal(defaults)
	const key = "priority_scheduling_v1"
	const baseline = "u32_routing_priority_rollback"
	if _, err = tx.ExecContext(ctx, `INSERT INTO settings(key,value,updated_at) VALUES($1,$2,now()) ON CONFLICT(key) DO NOTHING`, key, string(initial)); err != nil {
		return err
	}
	var previous string
	if err = tx.QueryRowContext(ctx, `SELECT value FROM settings WHERE key=$1 FOR UPDATE`, key).Scan(&previous); err != nil {
		return err
	}
	current := defaults
	current.ErrorRateWeight = 0
	if json.Unmarshal([]byte(previous), &current) != nil || !reflect.DeepEqual(current, expected) {
		return service.ErrRepairConflict
	}
	if !expected.Enabled && desired.Enabled {
		_, err = tx.ExecContext(ctx, `INSERT INTO settings(key,value,updated_at) VALUES($1,$2,now()) ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=now()`, baseline, previous)
	} else if !desired.Enabled {
		var saved string
		err = tx.QueryRowContext(ctx, `SELECT value FROM settings WHERE key=$1 FOR UPDATE`, baseline).Scan(&saved)
		if errors.Is(err, sql.ErrNoRows) {
			return service.ErrRepairConflict
		}
		if err != nil {
			return err
		}
		original := defaults
		original.ErrorRateWeight = 0
		if json.Unmarshal([]byte(saved), &original) != nil || !reflect.DeepEqual(original, desired) {
			return service.ErrRepairConflict
		}
		_, err = tx.ExecContext(ctx, `DELETE FROM settings WHERE key=$1`, baseline)
	}
	if err != nil {
		return err
	}
	raw, _ := json.Marshal(desired)
	_, err = tx.ExecContext(ctx, `UPDATE settings SET value=$2,updated_at=now() WHERE key=$1`, key, string(raw))
	if err != nil {
		return err
	}
	return tx.Commit()
}
