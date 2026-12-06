package service

import (
	"context"
	"encoding/json"
	"io"
	"net/http"
	"strings"
	"testing"
	"time"

	"github.com/Wei-Shaw/sub2api/internal/pkg/ctxkey"
	"github.com/stretchr/testify/require"
)

type repairFixtureRepo struct {
	AccountRepository
	RepairRepository
	account *Account
	line    RepairScope
}

func (r *repairFixtureRepo) GetByID(_ context.Context, id int64) (*Account, error) {
	if id == r.account.ID {
		return r.account, nil
	}
	return nil, ErrRepairScope
}
func (r *repairFixtureRepo) GetOpenAITurnAdmission(ctx context.Context, id int64) (*Account, *Account, error) {
	a, err := r.GetByID(ctx, id)
	return a, nil, err
}
func (r *repairFixtureRepo) ReadRepairScope(context.Context, int64) (RepairScope, error) {
	return r.line, nil
}
func (r *repairFixtureRepo) PausedRepairAccounts(context.Context) (map[int64]struct{}, error) {
	return map[int64]struct{}{r.account.ID: {}}, nil
}

type repairProbeWire struct {
	HTTPUpstream
	t     *testing.T
	calls int
}

type failedRepairRead struct{ *repairFixtureRepo }

func (failedRepairRead) ReadRepairScope(context.Context, int64) (RepairScope, error) {
	return RepairScope{}, ErrRepairUnavailable
}
func (failedRepairRead) PausedRepairAccounts(context.Context) (map[int64]struct{}, error) {
	return nil, ErrRepairUnavailable
}

func TestU32RepairReadFailureFollowsAuthoritativePolicy(t *testing.T) {
	setRoutingTestProfile(t, "u32ai", "1")
	ctx := context.Background()
	g := RepairGroupID
	config := &prioritySettingStub{}
	s := &OpenAIGatewayService{accountRepo: failedRepairRead{&repairFixtureRepo{}}, requireLatestTurnAdmission: true, settingService: &SettingService{settingRepo: config}}
	require.NoError(t, s.scopedEligibility(ctx, 68, &g, RepairModel))
	_, _, err := s.applyRepairExclusions(ctx, &g, "", 0, 0, nil)
	require.NoError(t, err)
	on := DefaultPrioritySchedulingConfig()
	on.Enabled = true
	on.Mode = "experience"
	on.GroupIDs = []int64{g}
	on.Models = []string{RepairModel}
	raw, err := json.Marshal(on)
	require.NoError(t, err)
	require.NoError(t, config.Set(ctx, prioritySchedulingSettingKey, string(raw)))
	require.Error(t, s.scopedEligibility(ctx, 68, &g, RepairModel))
	_, _, err = s.applyRepairExclusions(ctx, &g, "", 0, 0, nil)
	require.Error(t, err)
}

const repairPassingResponse = `{"id":"resp_mock","model":"gpt-6.2-sol","status":"completed","usage":{"input_tokens":5,"output_tokens":1},"output":[{"type":"message","role":"assistant","content":[{"type":"output_text","text":"OK"}]}]}`

func (w *repairProbeWire) Do(req *http.Request, proxy string, id int64, concurrency int) (*http.Response, error) {
	w.calls++
	require.Equal(w.t, int64(68), id)
	require.Equal(w.t, "https://upstream.invalid/v1/responses", req.URL.String())
	require.True(w.t, HTTPUpstreamRedirectsDisabled(req.Context()))
	require.True(w.t, HTTPUpstreamPublicHostsOnly(req.Context()))
	require.Nil(w.t, req.GetBody)
	var obj map[string]any
	require.NoError(w.t, json.NewDecoder(req.Body).Decode(&obj))
	require.Equal(w.t, RepairModel, obj["model"])
	require.Equal(w.t, float64(64), obj["max_output_tokens"])
	require.Equal(w.t, false, obj["stream"])
	require.Empty(w.t, obj["tools"])
	return &http.Response{StatusCode: 200, Body: io.NopCloser(strings.NewReader(repairPassingResponse))}, nil
}

func TestU32RepairScopeAndBoundedProbe(t *testing.T) {
	setRoutingTestProfile(t, "u32ai", "1")
	ctx := context.Background()
	group := RepairGroupID
	other := int64(21)
	until := time.Now().Add(time.Hour)
	a := &Account{ID: 68, Platform: PlatformOpenAI, Type: AccountTypeAPIKey, Status: StatusActive, Schedulable: true, Concurrency: 1, GroupIDs: []int64{group, other}, Credentials: map[string]any{"api_key": "unit-fixture", "base_url": "https://upstream.invalid"}}
	repo := &repairFixtureRepo{account: a, line: RepairScope{State: "system_paused", Revision: 2, ValidUntil: &until, MaxCostMicros: 1200}}
	w := &repairProbeWire{t: t}
	s := &OpenAIGatewayService{accountRepo: repo, httpUpstream: w, concurrencyService: NewConcurrencyService(stubConcurrencyCache{})}
	addr, protocol, fp, err := s.repairTarget(a)
	require.NoError(t, err)
	repo.line.Fingerprint = fp
	require.Error(t, s.scopedEligibility(ctx, a.ID, &group, RepairModel))
	require.NoError(t, s.scopedEligibility(ctx, a.ID, &other, RepairModel))
	require.NoError(t, s.scopedEligibility(ctx, a.ID, &group, "other-model"))
	alias := context.WithValue(ctx, ctxkey.RequestedPublicModel, "other-model")
	require.NoError(t, s.scopedEligibility(alias, a.ID, &group, RepairModel))
	_, _, err = s.applyRepairExclusions(ctx, &group, "", a.ID, 0, nil)
	require.Error(t, err)
	original := map[int64]struct{}{123: {}}
	_, excluded, err := s.applyRepairExclusions(ctx, &group, "", 0, 0, original)
	require.NoError(t, err)
	require.Contains(t, excluded, a.ID)
	require.NotContains(t, original, a.ID)
	_, err = s.admitOpenAITurnWithGroup(ctx, a, RepairModel, group, true)
	require.Error(t, err)
	_, err = s.admitOpenAITurnWithGroup(ctx, a, RepairModel, other, true)
	require.NoError(t, err)
	out := RepairOutcome{State: "unknown", Revision: 2, ChargedMicros: 1200}
	s.runRepairProbe(ctx, a, addr, protocol, fp, &out)
	require.Equal(t, "passed", out.State, out.Reason)
	require.Equal(t, 1, w.calls)
	require.Equal(t, int64(1200), out.ChargedMicros)
	require.True(t, a.Schedulable)
	require.Equal(t, "system_paused", repo.line.State)
	a.Schedulable = false
	out = RepairOutcome{State: "unknown", Revision: 2, ChargedMicros: 1200}
	s.runRepairProbe(ctx, a, addr, protocol, fp, &out)
	require.Equal(t, "blocked", out.State)
	require.Zero(t, out.ChargedMicros)
	require.Equal(t, 1, w.calls)
	require.False(t, a.Schedulable)
	a.Credentials["api_key"] = "rotated-fixture"
	line, err := s.GetRepairScope(ctx, a.ID)
	require.NoError(t, err)
	require.False(t, line.ProbeSupported)
}

func TestU32RepairProbeEvidence(t *testing.T) {
	require.True(t, validRepairProbeResponse([]byte(repairPassingResponse), "responses"))
	for _, p := range [][2]string{{"completed", "incomplete"}, {"gpt-6.2-sol", "other"}, {"\"OK\"", "\"OKish\""}, {"\"output_tokens\":1", "\"output_tokens\":65"}, {"\"assistant\"", "\"tool\""}} {
		require.False(t, validRepairProbeResponse([]byte(strings.Replace(repairPassingResponse, p[0], p[1], 1)), "responses"))
	}
	require.True(t, validRepairProbeResponse([]byte(`{"id":"c","model":"gpt-6.2-sol","usage":{"prompt_tokens":3,"completion_tokens":1},"choices":[{"finish_reason":"stop","message":{"role":"assistant","content":"OK"}}]}`), "chat"))
}
func TestU32RepairPriorityScope(t *testing.T) {
	setRoutingTestProfile(t, "u32ai", "1")
	cfg := DefaultPrioritySchedulingConfig()
	cfg.Enabled = true
	cfg.Mode = "experience"
	cfg.GroupIDs = []int64{29}
	cfg.Models = []string{RepairModel}
	require.True(t, IsRepairPriorityConfig(cfg))
	cfg.GroupIDs = nil
	require.False(t, IsRepairPriorityConfig(cfg))
	cfg.GroupIDs = []int64{29, 21}
	require.False(t, IsRepairPriorityConfig(cfg))
}
