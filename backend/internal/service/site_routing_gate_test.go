package service

import (
	"context"
	"testing"

	"github.com/Wei-Shaw/sub2api/internal/pkg/siteprofile"
	"github.com/stretchr/testify/require"
)

// Only call from serial tests. Setenv also rejects parallel tests and ancestors.
func setRoutingTestProfile(t *testing.T, site, pilot string) {
	t.Helper()
	t.Setenv("SITE_U32_ROUTING_PILOT", pilot)
	previous := siteprofile.BuildSite
	t.Cleanup(func() { siteprofile.BuildSite = previous })
	siteprofile.BuildSite = site
}

func TestInactiveSiteRoutingDoesNotUseGroup29Pilot(t *testing.T) {
	for _, tt := range []struct{ name, site, pilot string }{
		{"x32_ignores_copied_flag", "x32ai", "1"},
		{"u32_requires_opt_in", "u32ai", ""},
	} {
		t.Run(tt.name, func(t *testing.T) {
			setRoutingTestProfile(t, tt.site, tt.pilot)
			const groupID, accountID int64 = 29, 68
			const model = "gpt-6.2-sol"
			group := groupID
			account := &Account{ID: accountID, Platform: PlatformOpenAI, Type: AccountTypeAPIKey, Status: StatusActive, Schedulable: true, GroupIDs: []int64{group}}
			repo := &workbenchFixtureRepo{repairFixtureRepo: &repairFixtureRepo{account: account, line: RepairScope{State: "system_paused"}}, err: ErrRepairUnavailable}
			s := &OpenAIGatewayService{accountRepo: repo, requireLatestTurnAdmission: true}
			ctx := context.Background()

			require.False(t, MatchesRepairPilot(group, model))
			require.True(t, s.repairCandidateAllowed(ctx, accountID, &group, model))
			excluded := map[int64]struct{}{99: {}}
			next, got, err := s.applyRepairExclusions(ctx, &group, "", accountID, 0, excluded)
			require.NoError(t, err)
			require.Equal(t, excluded, got)
			require.NotContains(t, got, accountID)
			require.Nil(t, next.Value(repairSelectionSnapshot{}))
			_, state, err := s.workbenchSelectionContext(ctx)
			require.NoError(t, err)
			require.Nil(t, state)
			admitted, err := s.admitOpenAITurnWithGroup(ctx, account, model, group, true)
			require.NoError(t, err)
			require.Equal(t, accountID, admitted.ID)

			_, err = s.GetRepairScope(ctx, accountID)
			require.ErrorIs(t, err, ErrRepairScope)
			_, err = s.SetWorkbenchPolicy(ctx, 0, EmptyWorkbenchPolicy())
			require.ErrorIs(t, err, ErrRepairScope)
			cfg := DefaultPrioritySchedulingConfig()
			cfg.Enabled, cfg.Mode = true, "experience"
			cfg.GroupIDs, cfg.Models = []int64{group}, []string{model}
			require.False(t, IsRepairPriorityConfig(cfg))
		})
	}
}
