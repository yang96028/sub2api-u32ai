package service

import "context"

type RepairBudget struct {
	DailyLimit          int64 `json:"daily_limit"`
	LifetimeLimitMicros int64 `json:"lifetime_limit_micros"`
}
type repairBudgetStore interface {
	ReadRepairBudget(context.Context) (RepairBudget, error)
	ChangeRepairBudget(context.Context, RepairBudget, RepairBudget) error
}

func (s *OpenAIGatewayService) GetRepairBudget(ctx context.Context) (RepairBudget, error) {
	db, ok := s.accountRepo.(repairBudgetStore)
	if !ok {
		return RepairBudget{}, ErrRepairUnavailable
	}
	return db.ReadRepairBudget(ctx)
}
func (s *OpenAIGatewayService) SetRepairBudget(ctx context.Context, expected, desired RepairBudget) error {
	db, ok := s.accountRepo.(repairBudgetStore)
	if !ok {
		return ErrRepairUnavailable
	}
	if desired.DailyLimit < 0 || desired.DailyLimit > 1_000_000 || desired.LifetimeLimitMicros < 0 || desired.LifetimeLimitMicros > 1_000_000_000_000 {
		return ErrRepairScope
	}
	return db.ChangeRepairBudget(ctx, expected, desired)
}
