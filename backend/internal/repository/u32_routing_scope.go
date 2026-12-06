package repository

import (
	"context"
	"database/sql"
	"encoding/json"
	"errors"
	"time"

	"github.com/Wei-Shaw/sub2api/internal/service"
)

var _ service.RepairRepository = (*accountRepository)(nil)

func readRepairScope(ctx context.Context, q sqlQueryer, id int64) (service.RepairScope, error) {
	s := service.RepairScope{GroupID: service.RepairGroupID, Model: service.RepairModel, AccountID: id, State: "active"}
	err := scanSingleRow(ctx, q, `SELECT state, revision,max_request_micros,valid_until,route_fingerprint,updated_at FROM u32_routing_scope WHERE group_id=$1 AND model=$2 AND account_id=$3`, []any{s.GroupID, s.Model, id}, &s.State, &s.Revision, &s.MaxCostMicros, &s.ValidUntil, &s.Fingerprint, &s.UpdatedAt)
	if errors.Is(err, sql.ErrNoRows) {
		err = nil
	}
	return s, err
}
func (r *accountRepository) ReadRepairScope(ctx context.Context, id int64) (service.RepairScope, error) {
	return readRepairScope(ctx, r.sql, id)
}

func (r *accountRepository) PausedRepairAccounts(ctx context.Context) (map[int64]struct{}, error) {
	rows, err := r.sql.QueryContext(ctx, `SELECT account_id FROM u32_routing_scope WHERE group_id=$1 AND model=$2 AND state='system_paused'`, service.RepairGroupID, service.RepairModel)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	out := map[int64]struct{}{}
	for rows.Next() {
		var id int64
		if err := rows.Scan(&id); err != nil {
			return nil, err
		}
		out[id] = struct{}{}
	}
	return out, rows.Err()
}

func (r *accountRepository) FindRepairOperation(ctx context.Context, id int64, operation string) (out service.RepairOutcome, err error) {
	var raw []byte
	var expired bool
	err = scanSingleRow(ctx, r.sql, `SELECT result,created_at<now()-interval '2 minutes' FROM u32_routing_operation WHERE id=$1 AND account_id=$2 AND kind='probe'`, []any{operation, id}, &raw, &expired)
	if errors.Is(err, sql.ErrNoRows) {
		return out, service.ErrRepairOperationMissing
	}
	if err != nil {
		return out, err
	}
	err = json.Unmarshal(raw, &out)
	if expired && out.State == "unknown" && out.Reason == "reserved_dispatch_unconfirmed" {
		out.Reason = "dispatch_result_unconfirmed"
	}
	return out, err
}

func (r *accountRepository) BeginRepair(ctx context.Context, id int64, kind string, c service.RepairChange, hash, fp string) (out service.RepairOutcome, dispatch bool, err error) {
	db, ok := r.sql.(aiOpsBeginner)
	if !ok {
		return out, false, service.ErrRepairUnavailable
	}
	ctx, cancel := context.WithTimeout(ctx, 5*time.Second)
	defer cancel()
	tx, err := db.BeginTx(ctx, nil)
	if err != nil {
		return out, false, err
	}
	defer tx.Rollback()
	// Serialize rare control actions, including operation ID collisions and row creation.
	if _, err = tx.ExecContext(ctx, `SELECT pg_advisory_xact_lock(394029)`); err != nil {
		return out, false, err
	}
	var oldHash string
	var oldID int64
	var raw []byte
	err = tx.QueryRowContext(ctx, `SELECT request_hash,account_id,result FROM u32_routing_operation WHERE id=$1`, c.OperationID).Scan(&oldHash, &oldID, &raw)
	if err == nil {
		if hash != oldHash || oldID != id {
			return out, false, service.ErrRepairConflict
		}
		err = json.Unmarshal(raw, &out)
		return out, false, err
	}
	if !errors.Is(err, sql.ErrNoRows) {
		return out, false, err
	}
	// Every write requires current group membership even when the caller's earlier read was stale.
	var schedulable bool
	err = tx.QueryRowContext(ctx, `SELECT (a.schedulable AND a.status='active') FROM accounts a JOIN account_groups g ON g.account_id=a.id WHERE a.id=$1 AND g.group_id=$2 AND a.deleted_at IS NULL FOR SHARE OF a,g`, id, service.RepairGroupID).Scan(&schedulable)
	if errors.Is(err, sql.ErrNoRows) {
		return out, false, service.ErrRepairScope
	}
	if err != nil {
		return out, false, err
	}
	var value string
	err = tx.QueryRowContext(ctx, `SELECT value FROM settings WHERE key='priority_scheduling_v1' FOR SHARE`).Scan(&value)
	if err != nil && !errors.Is(err, sql.ErrNoRows) {
		return out, false, err
	}
	if c.Workbench && kind != "contract" {
		policy, readErr := readWorkbenchPolicy(ctx, tx)
		if readErr != nil {
			return out, false, readErr
		}
		if kind != "probe" || !policy.CanProbe(id) {
			return out, false, service.ErrRepairBlocked
		}
	} else if kind != "contract" {
		var cfg service.PrioritySchedulingConfig
		if json.Unmarshal([]byte(value), &cfg) != nil || !service.IsRepairPriorityConfig(cfg) {
			return out, false, service.ErrRepairBlocked
		}
	}
	s, err := readRepairScope(ctx, tx, id)
	if err != nil {
		return out, false, err
	}
	if s.Revision != *c.ExpectedRevision {
		return out, false, service.ErrRepairConflict
	}
	out = service.RepairOutcome{GroupID: s.GroupID, AccountID: id, Model: s.Model, Revision: s.Revision, OperationID: c.OperationID, State: s.State}
	out.Workbench = c.Workbench
	out.ProbeKind = c.ProbeKind
	now := time.Now().UTC()
	switch kind {
	case "state":
		if !schedulable || s.State == c.State {
			return out, false, service.ErrRepairBlocked
		}
		if c.State == "active" {
			var passed bool
			err = tx.QueryRowContext(ctx, `SELECT COALESCE((SELECT result->>'state'='passed' FROM u32_routing_operation WHERE account_id=$1 AND revision=$2 AND kind='probe' AND COALESCE(result->>'workbench','false')='false' AND created_at>now()-interval '5 minutes' ORDER BY created_at DESC,id DESC LIMIT 1),false)`, id, s.Revision).Scan(&passed)
			if err != nil {
				return out, false, err
			}
			if !passed || fp == "" || fp != s.Fingerprint || s.ValidUntil == nil || !s.ValidUntil.After(now) {
				return out, false, service.ErrRepairBlocked
			}
		}
		if c.State == "system_paused" && (fp == "" || fp != s.Fingerprint || s.ValidUntil == nil || !s.ValidUntil.After(now.Add(time.Minute))) {
			return out, false, service.ErrRepairBlocked
		}
		s.State = c.State
	case "contract":
		s.MaxCostMicros = c.MaxRequestMicros
		s.ValidUntil = c.ValidUntil
		s.Fingerprint = fp
	case "probe":
		if c.Workbench && c.ProbeKind == "quality" {
			var approved bool
			err = tx.QueryRowContext(ctx, `SELECT COALESCE((SELECT COALESCE(result->>'workbench','false')='true' FROM u32_routing_operation WHERE kind='contract' AND account_id=$1 ORDER BY revision DESC LIMIT 1),false)`, id).Scan(&approved)
			if err != nil {
				return out, false, err
			}
			if !approved {
				return out, false, service.ErrRepairBlocked
			}
		}
		var investigating bool
		err = tx.QueryRowContext(ctx, `SELECT EXISTS(SELECT 1 FROM u32_routing_operation WHERE account_id=$1 AND revision=$2 AND kind='probe' AND result->>'reason'='reserved_dispatch_unconfirmed' AND created_at>now()-interval '2 minutes')`, id, s.Revision).Scan(&investigating)
		if err != nil {
			return out, false, err
		}
		if investigating {
			return out, false, service.ErrRepairBlocked
		}
		if err = admitRepairBudget(ctx, tx, c.MaxCostMicros); err != nil {
			return out, false, err
		}
		if !schedulable || !c.Workbench && s.State != "system_paused" || s.Fingerprint == "" || fp != s.Fingerprint || s.ValidUntil == nil || !s.ValidUntil.After(now.Add(25*time.Second)) || s.MaxCostMicros <= 0 || s.MaxCostMicros != c.MaxCostMicros {
			return out, false, service.ErrRepairBlocked
		}
		out.State = "unknown"
		out.Reason = "reserved_dispatch_unconfirmed"
		out.ChargedMicros = c.MaxCostMicros
		out.MaxCostMicros = c.MaxCostMicros
		out.CostBasis = "contract_ceiling"
		dispatch = true
	default:
		return out, false, service.ErrRepairScope
	}
	if kind != "probe" {
		s.Revision++
		out.Revision = s.Revision
		out.State = s.State
		_, err = tx.ExecContext(ctx, `INSERT INTO u32_routing_scope(group_id,model,account_id,revision,state,max_request_micros,valid_until,route_fingerprint) VALUES($1,$2,$3,$4,$5,$6,$7,$8) ON CONFLICT (group_id,model,account_id) DO UPDATE SET revision=EXCLUDED.revision,state=EXCLUDED.state,max_request_micros=EXCLUDED.max_request_micros,valid_until=EXCLUDED.valid_until,route_fingerprint=EXCLUDED.route_fingerprint,updated_at=now()`, s.GroupID, s.Model, s.AccountID, s.Revision, s.State, s.MaxCostMicros, s.ValidUntil, s.Fingerprint)
		if err != nil {
			return out, false, err
		}
	}
	raw, err = json.Marshal(out)
	if err != nil {
		return out, false, err
	}
	_, err = tx.ExecContext(ctx, `INSERT INTO u32_routing_operation(id,account_id,kind,request_hash,revision,result) VALUES($1,$2,$3,$4,$5,$6)`, c.OperationID, id, kind, hash, out.Revision, string(raw))
	if err != nil {
		return out, false, err
	}
	return out, dispatch, tx.Commit()
}

func (r *accountRepository) FinishRepairProbe(ctx context.Context, out service.RepairOutcome) error {
	raw, err := json.Marshal(out)
	if err != nil {
		return err
	}
	res, err := r.sql.ExecContext(ctx, `UPDATE u32_routing_operation SET result=$2 WHERE id=$1 AND account_id=$3 AND kind='probe' AND revision=$4 AND result->>'reason'='reserved_dispatch_unconfirmed'`, out.OperationID, string(raw), out.AccountID, out.Revision)
	if err != nil {
		return err
	}
	n, err := res.RowsAffected()
	if err != nil {
		return err
	}
	if n != 1 {
		return service.ErrRepairConflict
	}
	return nil
}
