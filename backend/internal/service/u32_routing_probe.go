package service

import (
	"bytes"
	"context"
	"crypto/rand"
	"encoding/json"
	"io"
	"net/http"
	"reflect"
	"strings"
	"time"
)

// This path sends one bounded text request directly to the bound account. It
// has no fallback transport, token refresh, health reset or recovery callback.
func (s *OpenAIGatewayService) runRepairProbe(ctx context.Context, a *Account, target, protocol, fp string, out *RepairOutcome) {
	block := func(reason string) {
		out.State = "blocked"
		out.Reason = reason
		out.ChargedMicros = 0
		out.CostBasis = "not_dispatched"
	}
	ctx, cancel := context.WithTimeout(ctx, 20*time.Second)
	defer cancel()
	if s.concurrencyService == nil || s.httpUpstream == nil {
		block("admission_unavailable")
		return
	}
	slot, err := s.concurrencyService.AcquireAccountSlot(ctx, a.ID, a.Concurrency)
	if err != nil || slot == nil || !slot.Acquired {
		block("account_busy")
		return
	}
	defer slot.ReleaseFunc()
	group := RepairGroupID
	ctx = s.withOpenAIQuotaAutoPauseContext(ctx)
	ctx = s.withOpenAIProfitControlGate(ctx, &group)
	// Do not run quota mutation, clear a native restriction, or bypass group membership.
	latest, err := s.admitOpenAITurnWithGroupNative(ctx, a, RepairModel, group, true)
	if err != nil || latest == nil || !isOpenAICompatibleAccountEligibleForRequestBeforeProfit(ctx, latest, &group, PlatformOpenAI, RepairModel, false, "") ||
		s.isOpenAIAccountRequestRuntimeBlocked(latest, RepairModel, false) || s.isOpenAIProxyStreamQuarantined(ctx, latest) || s.openAIGroupRequiresPrivacySet(ctx, &group) && !latest.IsPrivacySet() {
		block("native_admission")
		return
	}
	if veto, _ := openAIProfitControlVetoReason(ctx, latest); veto {
		block("native_profit_control")
		return
	}
	if s.settingService != nil && EvaluateAccountSchedulingThreshold(latest, s.settingService.GetAccountSchedulingThresholds(ctx), time.Now()).ShouldPause {
		block("native_threshold")
		return
	}
	_, _, freshFP, err := s.repairTarget(latest)
	if err != nil || fp != freshFP {
		block("route_changed")
		return
	}
	scope, err := s.GetRepairScope(ctx, a.ID)
	if err != nil || scope.Revision != out.Revision || !out.Workbench && scope.State != "system_paused" || !scope.ProbeSupported || scope.MaxCostMicros != out.ChargedMicros {
		block("scope_changed")
		return
	}
	if out.Workbench {
		policy, readErr := s.WorkbenchPolicy(ctx)
		if readErr != nil || !policy.CanProbe(a.ID) {
			block("workbench_policy_changed")
			return
		}
	}
	prompt, limit := "Reply with exactly OK.", 64
	var expected string
	if out.ProbeKind == "quality" {
		questions, genErr := generateQualityRandomSamples(&PelicanTestConfig{ParallelCount: 1, QuestionKind: QualityRandomQuestionKind, Quality: &QualityPolicy{}}, rand.Reader)
		if genErr != nil {
			block("question_unavailable")
			return
		}
		prompt, expected, limit = questions[0].Prompt, questions[0].Quality.ExpectedAnswer, 1024
		out.QuestionID = questions[0].RandomQuestion.ID
	}
	if err = s.acquireOpenAIRPMForSend(ctx, latest); err != nil {
		block("rpm_limit")
		return
	}
	payload := map[string]any{"model": RepairModel, "stream": false}
	if protocol == "responses" {
		payload["input"] = prompt
		payload["max_output_tokens"] = limit
		payload["store"] = false
		payload["tools"] = []any{}
	} else {
		payload["messages"] = []map[string]string{{"role": "user", "content": prompt}}
		payload["max_completion_tokens"] = limit
		payload["n"] = 1
	}
	raw, _ := json.Marshal(payload)
	ctx = WithHTTPUpstreamRedirectsDisabled(WithHTTPUpstreamPublicHostsOnly(WithHTTPUpstreamProfile(ctx, HTTPUpstreamProfileOpenAI)))
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, target, bytes.NewReader(raw))
	if err != nil {
		block("invalid_target")
		return
	}
	req.GetBody = nil // A POST body cannot be replayed by the HTTP transport.
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("Authorization", "Bearer "+latest.GetOpenAIProtocolAPIKey())
	latest.ApplyHeaderOverrides(req.Header)
	proxy := ""
	if latest.ProxyID != nil {
		if latest.Proxy == nil {
			block("proxy_unavailable")
			return
		}
		proxy = latest.Proxy.URL()
	}
	resp, err := s.httpUpstream.Do(req, proxy, latest.ID, latest.Concurrency)
	out.State = "unknown"
	out.Reason = "upstream_result_unavailable"
	if err != nil || resp == nil {
		return
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		out.State = "failed"
		out.Reason = "upstream_non_200"
		return
	}
	raw, err = io.ReadAll(io.LimitReader(resp.Body, 64*1024+1))
	if err != nil || len(raw) > 64*1024 {
		return
	}
	if out.ProbeKind == "quality" {
		answer, terminal := repairTerminalText(raw, protocol, limit)
		if !terminal {
			out.Reason = "quality_inconclusive"
			return
		}
		out.State, out.Reason = gradeWorkbenchQuality(expected, answer)
		return
	}
	if !validRepairProbeResponse(raw, protocol) {
		out.State = "failed"
		out.Reason = "unverified_terminal"
		return
	}
	out.State = "passed"
	out.Reason = "bounded_text_verified"
}

func validRepairProbeResponse(raw []byte, protocol string) bool {
	text, ok := repairTerminalText(raw, protocol, 64)
	return ok && text == "OK"
}

// A terminal response of the expected shape is required for a conclusive
// wrong answer. Bad envelopes, refusals and incomplete reasoning remain unknown.
func gradeWorkbenchQuality(expected, answer string) (string, string) {
	var want, got map[string]any
	if json.Unmarshal([]byte(expected), &want) != nil || len(want) == 0 || json.Unmarshal([]byte(answer), &got) != nil || len(want) != len(got) {
		return "unknown", "quality_inconclusive"
	}
	for k, value := range want {
		other, ok := got[k]
		if !ok || other == nil || reflect.TypeOf(value) != reflect.TypeOf(other) {
			return "unknown", "quality_inconclusive"
		}
	}
	if reflect.DeepEqual(want, got) {
		return "passed", "quality_answer_verified"
	}
	return "failed", "quality_answer_mismatch"
}

func repairTerminalText(raw []byte, protocol string, limit int) (string, bool) {
	var res struct {
		ID     string          `json:"id"`
		Model  string          `json:"model"`
		Status string          `json:"status"`
		Error  json.RawMessage `json:"error"`
		Usage  struct {
			Input      int `json:"input_tokens"`
			Output     int `json:"output_tokens"`
			Prompt     int `json:"prompt_tokens"`
			Completion int `json:"completion_tokens"`
		} `json:"usage"`
		Output []struct {
			Type, Role string
			Content    []struct{ Type, Text string }
		} `json:"output"`
		Choices []struct {
			Finish  string                         `json:"finish_reason"`
			Message struct{ Role, Content string } `json:"message"`
		} `json:"choices"`
	}
	if json.Unmarshal(raw, &res) != nil || res.ID == "" || res.Model != RepairModel || len(res.Error) > 0 && string(res.Error) != "null" {
		return "", false
	}
	if protocol == "chat" {
		if res.Usage.Prompt <= 0 || res.Usage.Completion <= 0 || res.Usage.Completion > limit || len(res.Choices) != 1 || res.Choices[0].Finish != "stop" || res.Choices[0].Message.Role != "assistant" {
			return "", false
		}
		answer := strings.TrimSpace(res.Choices[0].Message.Content)
		return answer, answer != ""
	}
	if protocol != "responses" || res.Status != "completed" || res.Usage.Input <= 0 || res.Usage.Output <= 0 || res.Usage.Output > limit {
		return "", false
	}
	var text strings.Builder
	for _, item := range res.Output {
		if item.Type == "reasoning" {
			continue
		}
		if item.Type != "message" || item.Role != "assistant" {
			return "", false
		}
		for _, part := range item.Content {
			if part.Type != "output_text" {
				return "", false
			}
			text.WriteString(part.Text)
		}
	}
	answer := strings.TrimSpace(text.String())
	return answer, answer != ""
}
