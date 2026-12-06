package service

import (
	"context"
	"time"

	"github.com/Wei-Shaw/sub2api/internal/pkg/siteprofile"
)

type repairSelectionSnapshot struct{}

func (s *OpenAIGatewayService) repairCandidateAllowed(ctx context.Context, id int64, group *int64, model string) bool {
	if !inRepairPilot(ctx, group, model) {
		return true
	}
	if paused, ok := ctx.Value(repairSelectionSnapshot{}).(map[int64]struct{}); ok {
		_, blocked := paused[id]
		return !blocked
	}
	return s.scopedEligibility(ctx, id, group, model) == nil
}

func (s *OpenAIGatewayService) applyRepairExclusions(ctx context.Context, group *int64, previous string, sticky, guardian int64, excluded map[int64]struct{}) (context.Context, map[int64]struct{}, error) {
	if !siteprofile.RoutingPilot() {
		return ctx, excluded, nil
	}
	repo, err := s.repairRepo()
	if err != nil && !s.requireLatestTurnAdmission {
		return ctx, excluded, nil
	}
	if err != nil {
		return ctx, nil, denyOpenAITurn("latest_state_unavailable")
	}
	readCtx, cancel := context.WithTimeout(ctx, time.Second)
	defer cancel()
	paused, err := repo.PausedRepairAccounts(readCtx)
	if err != nil {
		if s.repairDisabledInNativeConfig(ctx) {
			return ctx, excluded, nil
		}
		return ctx, nil, denyOpenAITurn("latest_state_unavailable")
	}
	ctx = context.WithValue(ctx, repairSelectionSnapshot{}, paused)
	if len(paused) == 0 {
		return ctx, excluded, nil
	}
	for _, id := range []int64{sticky, guardian, openAISameAccountRetryFromContext(ctx).accountID} {
		if _, blocked := paused[id]; blocked {
			return ctx, nil, denyOpenAITurn("scoped_system_pause")
		}
	}
	if previous != "" {
		store := s.getOpenAIWSStateStore()
		if store == nil {
			return ctx, nil, denyOpenAITurn("latest_state_unavailable")
		}
		owner, err := store.GetResponseAccount(readCtx, derefGroupID(group), previous)
		if err != nil || owner <= 0 {
			return ctx, nil, denyOpenAITurn("latest_state_unavailable")
		}
		if _, blocked := paused[owner]; blocked {
			return ctx, nil, denyOpenAITurn("scoped_system_pause")
		}
	}
	result := make(map[int64]struct{}, len(excluded)+len(paused))
	for id := range excluded {
		result[id] = struct{}{}
	}
	for id := range paused {
		result[id] = struct{}{}
	}
	return ctx, result, nil
}
