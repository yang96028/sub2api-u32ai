package service

import (
	"context"
	"github.com/Wei-Shaw/sub2api/internal/pkg/siteprofile"
	"slices"
	"sort"
	"sync"
	"time"

	"github.com/Wei-Shaw/sub2api/internal/pkg/ctxkey"
)

const WorkbenchPolicyKey = "u32_workbench_policy_v1"

func OverlapsWorkbenchPilot(config PrioritySchedulingConfig) bool {
	if !siteprofile.RoutingPilot() {
		return false
	}
	group := RepairGroupID
	return config.applies(&group, RepairModel)
}

type WorkbenchAccount struct {
	AccountID          int64      `json:"account_id"`
	Tier               string     `json:"tier"`
	QualityValidUntil  *time.Time `json:"quality_valid_until,omitempty"`
	ExpectedCostMicros *int64     `json:"expected_cost_micros"`
	ManualHold         bool       `json:"manual_hold"`
}

type WorkbenchPolicy struct {
	Revision int64              `json:"revision"`
	GroupID  int64              `json:"group_id"`
	Model    string             `json:"model"`
	Mode     string             `json:"mode"`
	Accounts []WorkbenchAccount `json:"accounts"`
}

type WorkbenchPolicyStore interface {
	ReadWorkbenchPolicy(context.Context) (WorkbenchPolicy, error)
	CompareWorkbenchPolicy(context.Context, int64, WorkbenchPolicy) (WorkbenchPolicy, error)
}

func EmptyWorkbenchPolicy() WorkbenchPolicy {
	return WorkbenchPolicy{GroupID: RepairGroupID, Model: RepairModel, Mode: "off", Accounts: []WorkbenchAccount{}}
}

func (p WorkbenchPolicy) valid() bool {
	if !MatchesRepairPilot(p.GroupID, p.Model) || (p.Mode != "active" && p.Mode != "shadow" && p.Mode != "off") || len(p.Accounts) > 1000 {
		return false
	}
	seen := make(map[int64]bool, len(p.Accounts))
	for _, a := range p.Accounts {
		if a.AccountID <= 0 || seen[a.AccountID] || (a.ExpectedCostMicros != nil && *a.ExpectedCostMicros < 0) {
			return false
		}
		if a.Tier != "blocked" && (a.Tier != "normal" && a.Tier != "slow" || a.QualityValidUntil == nil || a.ManualHold) {
			return false
		}
		seen[a.AccountID] = true
	}
	return true
}

func (p WorkbenchPolicy) entry(id int64) (WorkbenchAccount, bool) {
	for _, a := range p.Accounts {
		if a.AccountID == id {
			return a, true
		}
	}
	return WorkbenchAccount{}, false
}

func (a WorkbenchAccount) available(now time.Time) bool {
	return !a.ManualHold && (a.Tier == "normal" || a.Tier == "slow") && a.QualityValidUntil != nil && now.Before(*a.QualityValidUntil)
}

func (p WorkbenchPolicy) allowed(id int64, now time.Time) bool {
	a, ok := p.entry(id)
	return ok && a.available(now)
}

func (p WorkbenchPolicy) CanProbe(id int64) bool {
	a, ok := p.entry(id)
	return (p.Mode == "active" || p.Mode == "shadow") && ok && !a.ManualHold
}

func (p WorkbenchPolicy) HasAvailableAccount(now time.Time) bool {
	for _, entry := range p.Accounts {
		if entry.available(now) {
			return true
		}
	}
	return false
}

// Source order is retained for identical costs so the native scheduler can
// resolve ties using current capacity. Unknown costs sort after known prices.
func (p WorkbenchPolicy) ordered(ids []int64, now time.Time) []int64 {
	index := make(map[int64]WorkbenchAccount, len(p.Accounts))
	for _, a := range p.Accounts {
		if a.available(now) {
			index[a.AccountID] = a
		}
	}
	out := make([]int64, 0, len(ids))
	for _, id := range ids {
		if _, ok := index[id]; ok {
			out = append(out, id)
		}
	}
	sort.SliceStable(out, func(i, j int) bool {
		a, b := index[out[i]], index[out[j]]
		if a.Tier != b.Tier {
			return a.Tier == "normal"
		}
		if b.ExpectedCostMicros == nil {
			return a.ExpectedCostMicros != nil
		}
		return a.ExpectedCostMicros != nil && *a.ExpectedCostMicros < *b.ExpectedCostMicros
	})
	return out
}

func (s *OpenAIGatewayService) WorkbenchPolicy(ctx context.Context) (WorkbenchPolicy, error) {
	if !siteprofile.RoutingPilot() {
		return EmptyWorkbenchPolicy(), nil
	}
	if s != nil {
		if repo, ok := s.accountRepo.(WorkbenchPolicyStore); ok {
			p, err := repo.ReadWorkbenchPolicy(ctx)
			if err == nil && !p.valid() {
				return WorkbenchPolicy{}, ErrRepairUnavailable
			}
			return p, err
		}
	}
	return WorkbenchPolicy{}, ErrRepairUnavailable
}

func (s *OpenAIGatewayService) SetWorkbenchPolicy(ctx context.Context, expected int64, p WorkbenchPolicy) (WorkbenchPolicy, error) {
	if !siteprofile.RoutingPilot() {
		return WorkbenchPolicy{}, ErrRepairScope
	}
	if expected < 0 || !p.valid() {
		return WorkbenchPolicy{}, ErrRepairScope
	}
	if s != nil {
		if repo, ok := s.accountRepo.(WorkbenchPolicyStore); ok {
			return repo.CompareWorkbenchPolicy(ctx, expected, p)
		}
	}
	return WorkbenchPolicy{}, ErrRepairUnavailable
}

type workbenchSelectionKey struct{}
type workbenchSelection struct {
	policy       WorkbenchPolicy
	requestID    string
	candidates   []int64
	poolObserved bool
}

func selectedWorkbench(ctx context.Context) *workbenchSelection {
	state, _ := ctx.Value(workbenchSelectionKey{}).(*workbenchSelection)
	return state
}

func workbenchActive(ctx context.Context) bool {
	state := selectedWorkbench(ctx)
	return state != nil && state.policy.Mode == "active"
}

func (state *workbenchSelection) observePool(accounts []*Account, load map[int64]*AccountLoadInfo) {
	state.candidates = nil
	state.poolObserved = true
	for _, a := range accounts {
		if a == nil {
			continue
		}
		info := load[a.ID]
		if info != nil && (info.LoadRate >= 100 || a.Concurrency > 0 && info.CurrentConcurrency >= a.Concurrency) {
			continue
		}
		state.candidates = append(state.candidates, a.ID)
	}
}

func (s *OpenAIGatewayService) workbenchSelectionContext(ctx context.Context) (context.Context, *workbenchSelection, error) {
	if _, ok := s.accountRepo.(WorkbenchPolicyStore); !ok && !s.requireLatestTurnAdmission {
		return ctx, nil, nil
	}
	read, cancel := context.WithTimeout(ctx, time.Second)
	defer cancel()
	p, err := s.WorkbenchPolicy(read)
	if err != nil {
		return ctx, nil, denyOpenAITurn("latest_state_unavailable")
	}
	if p.Mode == "off" {
		return ctx, nil, nil
	}
	id, _ := ctx.Value(ctxkey.RequestID).(string)
	if len(id) > 128 {
		id = ""
	}
	state := &workbenchSelection{policy: p, requestID: id}
	return context.WithValue(ctx, workbenchSelectionKey{}, state), state, nil
}

type WorkbenchObservation struct {
	RequestID  string    `json:"request_id,omitempty"`
	Acquired   bool      `json:"acquired"`
	At         time.Time `json:"at"`
	Revision   int64     `json:"revision"`
	Actual     int64     `json:"actual_account_id"`
	Suggested  *int64    `json:"suggested_account_id"`
	Comparable bool      `json:"comparable"`
	Layer      string    `json:"layer"`
	Candidates []int64   `json:"eligible_account_ids"`
}
type workbenchObservations struct {
	mu   sync.Mutex
	rows []WorkbenchObservation
}

func (s *OpenAIGatewayService) recordWorkbench(state *workbenchSelection, result *AccountSelectionResult, decision OpenAIAccountScheduleDecision) {
	row := WorkbenchObservation{At: time.Now().UTC(), Revision: state.policy.Revision, Layer: decision.Layer, RequestID: state.requestID}
	if result != nil && result.Account != nil {
		row.Actual = result.Account.ID
		row.Acquired = result.Acquired
	}
	if state.poolObserved {
		row.Comparable = true
		row.Candidates = state.candidates
		ordered := state.policy.ordered(state.candidates, row.At)
		if len(ordered) > 0 {
			row.Suggested = &ordered[0]
		}
	}
	s.workbenchHistory.mu.Lock()
	defer s.workbenchHistory.mu.Unlock()
	rows := s.workbenchHistory.rows
	if len(rows) >= 512 {
		copy(rows, rows[1:])
		rows = rows[:len(rows)-1]
	}
	s.workbenchHistory.rows = append(rows, row)
}

func (s *OpenAIGatewayService) WorkbenchObservations() []WorkbenchObservation {
	s.workbenchHistory.mu.Lock()
	defer s.workbenchHistory.mu.Unlock()
	return slices.Clone(s.workbenchHistory.rows)
}
