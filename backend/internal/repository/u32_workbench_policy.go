package repository

import (
	"context"
	"database/sql"
	"encoding/json"
	"errors"
	"time"

	"github.com/Wei-Shaw/sub2api/internal/service"
)

func readWorkbenchPolicy(ctx context.Context, q sqlQueryer) (service.WorkbenchPolicy, error) {
	var raw []byte
	err := scanSingleRow(ctx, q, `SELECT value FROM settings WHERE key=$1`, []any{service.WorkbenchPolicyKey}, &raw)
	if errors.Is(err, sql.ErrNoRows) {
		return service.EmptyWorkbenchPolicy(), nil
	}
	var policy service.WorkbenchPolicy
	if err == nil {
		err = json.Unmarshal(raw, &policy)
	}
	return policy, err
}

func (r *accountRepository) ReadWorkbenchPolicy(ctx context.Context) (service.WorkbenchPolicy, error) {
	return readWorkbenchPolicy(ctx, r.sql)
}

func (r *accountRepository) CompareWorkbenchPolicy(ctx context.Context, expected int64, p service.WorkbenchPolicy) (service.WorkbenchPolicy, error) {
	db, ok := r.sql.(aiOpsBeginner)
	if !ok {
		return p, service.ErrRepairUnavailable
	}
	ctx, cancel := context.WithTimeout(ctx, 5*time.Second)
	defer cancel()
	tx, err := db.BeginTx(ctx, nil)
	if err != nil {
		return p, err
	}
	defer tx.Rollback()
	// The same lock serializes old repair calls, probe reservations and both policy writers.
	if _, err = tx.ExecContext(ctx, `SELECT pg_advisory_xact_lock(394029)`); err != nil {
		return p, err
	}
	current, err := readWorkbenchPolicy(ctx, tx)
	if err != nil {
		return p, err
	}
	if current.Revision != expected {
		return p, service.ErrRepairConflict
	}
	if p.Mode == "active" {
		if current.Mode != "active" && (current.Mode != "shadow" || !p.HasAvailableAccount(time.Now())) {
			return p, service.ErrRepairBlocked
		}
		var native string
		err = tx.QueryRowContext(ctx, `SELECT value FROM settings WHERE key='priority_scheduling_v1' FOR SHARE`).Scan(&native)
		if err != nil && !errors.Is(err, sql.ErrNoRows) {
			return p, err
		}
		if err == nil {
			var config service.PrioritySchedulingConfig
			if json.Unmarshal([]byte(native), &config) != nil || service.OverlapsWorkbenchPilot(config) {
				return p, service.ErrRepairConflict
			}
		}
		if current.Mode != "active" {
			var paused bool
			if err = tx.QueryRowContext(ctx, `SELECT EXISTS (SELECT 1 FROM u32_routing_scope WHERE group_id=$1 AND model=$2 AND state='system_paused')`, p.GroupID, p.Model).Scan(&paused); err != nil {
				return p, err
			}
			if paused {
				return p, service.ErrRepairConflict
			}
		}
	}
	if len(p.Accounts) > 0 {
		rows, err := tx.QueryContext(ctx, `SELECT g.account_id FROM account_groups g JOIN accounts a ON a.id=g.account_id WHERE g.group_id=$1 AND a.deleted_at IS NULL FOR SHARE OF g,a`, p.GroupID)
		if err != nil {
			return p, err
		}
		members := map[int64]bool{}
		for rows.Next() {
			var id int64
			if err = rows.Scan(&id); err != nil {
				rows.Close()
				return p, err
			}
			members[id] = true
		}
		err = rows.Err()
		rows.Close()
		if err != nil {
			return p, err
		}
		for _, a := range p.Accounts {
			if !members[a.AccountID] {
				return p, service.ErrRepairScope
			}
		}
	}
	p.Revision = expected + 1
	raw, err := json.Marshal(p)
	if err != nil {
		return p, err
	}
	_, err = tx.ExecContext(ctx, `INSERT INTO settings(key,value,updated_at) VALUES($1,$2,now()) ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=now()`, service.WorkbenchPolicyKey, string(raw))
	if err != nil {
		return p, err
	}
	return p, tx.Commit()
}
