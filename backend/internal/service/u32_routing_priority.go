package service

import (
	"context"
	"github.com/Wei-Shaw/sub2api/internal/pkg/siteprofile"
	"reflect"
	"slices"
	"time"
)

type RepairPriorityStore interface {
	CompareRepairPriority(context.Context, PrioritySchedulingConfig, PrioritySchedulingConfig) error
}

func IsRepairPriorityConfig(c PrioritySchedulingConfig) bool {
	if !siteprofile.RoutingPilot() {
		return false
	}
	return c.Enabled && c.Mode == "experience" && c.LatencyPenaltyMode == PriorityLatencyDeprioritize && slices.Equal(c.GroupIDs, []int64{RepairGroupID}) && slices.Equal(c.Models, []string{RepairModel})
}

func (s *OpenAIGatewayService) RepairPriority(ctx context.Context) (PrioritySchedulingConfig, error) {
	if !siteprofile.RoutingPilot() {
		return PrioritySchedulingConfig{}, ErrRepairScope
	}
	if s == nil || s.settingService == nil {
		return PrioritySchedulingConfig{}, ErrRepairUnavailable
	}
	return s.settingService.GetPrioritySchedulingConfig(ctx)
}
func (s *OpenAIGatewayService) SetRepairPriority(ctx context.Context, expected, desired PrioritySchedulingConfig) error {
	if !siteprofile.RoutingPilot() {
		return ErrRepairScope
	}
	if ValidatePrioritySchedulingConfig(expected) != nil || ValidatePrioritySchedulingConfig(desired) != nil || reflect.DeepEqual(expected, desired) {
		return ErrRepairScope
	}
	// Never replace another enabled policy. Only the exact server-recorded
	// disabled baseline may be restored by the restricted ops credential.
	if expected.Enabled && !IsRepairPriorityConfig(expected) || desired.Enabled && !IsRepairPriorityConfig(desired) || !expected.Enabled && !desired.Enabled {
		return ErrRepairScope
	}
	repo, ok := s.accountRepo.(RepairPriorityStore)
	if !ok || s.settingService == nil {
		return ErrRepairUnavailable
	}
	cache := &s.settingService.prioritySchedulingConfig
	cache.saveMu.Lock()
	defer cache.saveMu.Unlock()
	if err := repo.CompareRepairPriority(ctx, expected, desired); err != nil {
		return err
	}
	cache.mu.Lock()
	defer cache.mu.Unlock()
	cache.revision++
	cache.config = desired
	cache.expires = time.Now().Add(5 * time.Second)
	return nil
}
