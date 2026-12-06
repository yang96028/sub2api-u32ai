package service

import (
	"context"
	"testing"
	"time"

	"github.com/Wei-Shaw/sub2api/internal/pkg/ctxkey"
	"github.com/stretchr/testify/require"
)

func TestU32WorkbenchWebsocketTurnUsesCurrentPublicModel(t *testing.T) {
	setRoutingTestProfile(t, "u32ai", "1")
	group := RepairGroupID
	ctx, set := WithRepairWSPublicModel(context.WithValue(context.Background(), ctxkey.RequestedPublicModel, "initial-alias"), &group, "initial-alias")
	captured := context.WithValue(ctx, workbenchSelectionKey{}, &workbenchSelection{})
	require.False(t, inRepairPilot(captured, &group, RepairModel))
	set(RepairModel)
	require.True(t, inRepairPilot(captured, &group, "upstream-model-name"))
	set("other")
	require.False(t, inRepairPilot(captured, &group, RepairModel))
}

func TestU32WorkbenchHTTPChannelMappingKeepsPublicScope(t *testing.T) {
	setRoutingTestProfile(t, "u32ai", "1")
	group := RepairGroupID
	pilot := WithPrioritySchedulingObservation(context.Background(), &group, RepairModel, "responses")
	require.True(t, inRepairPilot(pilot, &group, "provider-model"))
	other := WithPrioritySchedulingObservation(context.Background(), &group, "other-model", "responses")
	require.False(t, inRepairPilot(other, &group, RepairModel))
	apiKeyMapped := context.WithValue(pilot, ctxkey.RequestedPublicModel, "key-alias")
	require.False(t, inRepairPilot(apiKeyMapped, &group, RepairModel))
}

func TestU32WorkbenchCandidateOrderAndShadow(t *testing.T) {
	setRoutingTestProfile(t, "u32ai", "1")
	now := time.Now()
	expired, fresh := now.Add(-time.Minute), now.Add(time.Hour)
	low, high := int64(3), int64(12)
	p := EmptyWorkbenchPolicy()
	p.Mode = "shadow"
	p.Accounts = []WorkbenchAccount{
		{1, "slow", &fresh, &low, false},
		{2, "normal", &fresh, &high, false},
		{3, "normal", &fresh, &low, false},
		{4, "normal", &expired, &low, false},
		{5, "blocked", nil, nil, true},
		{6, "normal", &fresh, nil, false},
	}
	require.True(t, p.valid())
	require.True(t, p.CanProbe(4))
	require.False(t, p.CanProbe(5))
	require.False(t, p.CanProbe(7))
	require.Equal(t, []int64{3, 2, 6, 1}, p.ordered([]int64{1, 2, 3, 4, 5, 6, 7}, now))
	state := &workbenchSelection{policy: p}
	accounts := []*Account{{ID: 1}, {ID: 2}, {ID: 3, Concurrency: 1}, {ID: 4}, {ID: 5}, {ID: 6}}
	state.observePool(accounts, map[int64]*AccountLoadInfo{3: {CurrentConcurrency: 1}})
	s := &OpenAIGatewayService{}
	s.recordWorkbench(state, &AccountSelectionResult{Account: accounts[0]}, OpenAIAccountScheduleDecision{Layer: "native"})
	r := s.WorkbenchObservations()
	require.Len(t, r, 1)
	require.Equal(t, int64(1), r[0].Actual)
	require.Equal(t, int64(2), *r[0].Suggested)
	p.Mode = "active"
	state.policy = p
	ctx := context.WithValue(context.Background(), workbenchSelectionKey{}, state)
	scheduler := defaultOpenAIAccountScheduler{service: s}
	plan := scheduler.buildOpenAIAccountLoadPlan(ctx, OpenAIAccountScheduleRequest{}, accounts, nil)
	var order []int64
	for _, v := range plan.selectionOrder {
		order = append(order, v.account.ID)
	}
	require.Equal(t, []int64{3, 2, 6, 1}, order)
	allowed, why := scheduler.isAccountRequestCompatibleReason(ctx, accounts[4], OpenAIAccountScheduleRequest{})
	require.False(t, allowed)
	require.Equal(t, "workbench_ineligible", why)
	p.Accounts = append(p.Accounts, p.Accounts[0])
	require.False(t, p.valid())
	p = EmptyWorkbenchPolicy()
	p.Model = ""
	require.False(t, p.valid())
}

type workbenchFixtureRepo struct {
	*repairFixtureRepo
	p   WorkbenchPolicy
	err error
}

func (r *workbenchFixtureRepo) ReadWorkbenchPolicy(context.Context) (WorkbenchPolicy, error) {
	return r.p, r.err
}
func (r *workbenchFixtureRepo) CompareWorkbenchPolicy(context.Context, int64, WorkbenchPolicy) (WorkbenchPolicy, error) {
	return WorkbenchPolicy{}, ErrRepairUnavailable
}

func TestU32WorkbenchLiveAdmissionReadsLatestPolicy(t *testing.T) {
	setRoutingTestProfile(t, "u32ai", "1")
	a := &Account{ID: 5, Platform: PlatformOpenAI, Type: AccountTypeAPIKey, Status: StatusActive, Schedulable: true, GroupIDs: []int64{29, 18}}
	repo := &workbenchFixtureRepo{repairFixtureRepo: &repairFixtureRepo{account: a}, p: EmptyWorkbenchPolicy()}
	repo.p.Mode = "active"
	until := time.Now().Add(time.Hour)
	repo.p.Accounts = []WorkbenchAccount{{AccountID: 5, Tier: "normal", QualityValidUntil: &until}}
	s := &OpenAIGatewayService{accountRepo: repo}
	c, _, err := s.workbenchSelectionContext(context.Background())
	require.NoError(t, err)
	require.True(t, selectedWorkbench(c).policy.allowed(a.ID, time.Now()))
	repo.p.Accounts = nil
	_, err = s.admitOpenAITurnWithGroup(c, a, RepairModel, RepairGroupID, true)
	require.ErrorContains(t, err, "workbench_ineligible")
	_, err = s.admitOpenAITurnWithGroup(c, a, RepairModel, 18, true)
	require.NoError(t, err)
	_, err = s.admitOpenAITurnWithGroup(WithOpenAIImageGenerationIntent(c), a, RepairModel, RepairGroupID, true)
	require.NoError(t, err)
	repo.err = ErrRepairUnavailable
	_, err = s.admitOpenAITurnWithGroup(c, a, RepairModel, RepairGroupID, true)
	require.ErrorContains(t, err, "latest_state_unavailable")
}

func TestU32WorkbenchQualityNeedsGradedTerminal(t *testing.T) {
	const expected = `{"count":17,"first":"RRU"}`
	for _, test := range []struct{ answer, state string }{
		{`{"first":"RRU","count":17}`, "passed"},
		{`{"first":"URR","count":17}`, "failed"},
		{`{"first":"RRU"}`, "unknown"},
		{`OK`, "unknown"},
		{`{"count":"17","first":"RRU"}`, "unknown"},
	} {
		state, _ := gradeWorkbenchQuality(expected, test.answer)
		require.Equal(t, test.state, state)
	}
}
