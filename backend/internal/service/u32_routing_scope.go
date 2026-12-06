package service

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"github.com/Wei-Shaw/sub2api/internal/pkg/siteprofile"
	"net/url"
	"regexp"
	"slices"
	"strings"
	"sync/atomic"
	"time"

	"github.com/Wei-Shaw/sub2api/internal/pkg/openai_compat"
)

const RepairGroupID int64 = 29
const RepairModel = "gpt-6.2-sol"

var (
	ErrRepairScope            = errors.New("unsupported repair scope")
	ErrRepairConflict         = errors.New("repair state changed; read back before retrying")
	ErrRepairBlocked          = errors.New("repair precondition unavailable")
	ErrRepairUnavailable      = errors.New("repair repository unavailable")
	ErrRepairOperationMissing = errors.New("repair operation not found")
	repairOperationID         = regexp.MustCompile(`^[a-zA-Z0-9][a-zA-Z0-9:_.-]{7,127}$`)
)

type RepairScope struct {
	GroupID           int64      `json:"group_id"`
	AccountID         int64      `json:"account_id"`
	Model             string     `json:"model"`
	State             string     `json:"state"`
	Revision          int64      `json:"revision"`
	MaxCostMicros     int64      `json:"max_cost_micros"`
	ValidUntil        *time.Time `json:"valid_until,omitempty"`
	UpdatedAt         *time.Time `json:"updated_at,omitempty"`
	ProbeSupported    bool       `json:"probe_supported"`
	ContractSupported bool       `json:"contract_supported"`
	Fingerprint       string     `json:"-"`
}

type RepairChange struct {
	Workbench         bool       `json:"workbench,omitempty"`
	ProbeKind         string     `json:"probe_kind,omitempty"`
	OperationID       string     `json:"operation_id"`
	ExpectedRevision  *int64     `json:"expected_revision"`
	State             string     `json:"state,omitempty"`
	Reason            string     `json:"reason,omitempty"`
	MaxRequestMicros  int64      `json:"max_request_micros,omitempty"`
	MaxCostMicros     int64      `json:"max_cost_micros,omitempty"`
	ValidUntil        *time.Time `json:"valid_until,omitempty"`
	SupplierConfirmed bool       `json:"supplier_confirmed,omitempty"`
}

type RepairOutcome struct {
	Workbench     bool   `json:"workbench,omitempty"`
	ProbeKind     string `json:"probe_kind,omitempty"`
	QuestionID    string `json:"question_id,omitempty"`
	GroupID       int64  `json:"group_id"`
	Model         string `json:"model"`
	AccountID     int64  `json:"account_id"`
	Revision      int64  `json:"revision"`
	OperationID   string `json:"operation_id"`
	State         string `json:"state"`
	Reason        string `json:"reason,omitempty"`
	ChargedMicros int64  `json:"charged_micros"`
	MaxCostMicros int64  `json:"max_cost_micros"`
	CostBasis     string `json:"cost_basis,omitempty"`
}

// Operations always use the fixed pilot tuple. Only scoped-owned state is stored.
type RepairRepository interface {
	ReadRepairScope(context.Context, int64) (RepairScope, error)
	PausedRepairAccounts(context.Context) (map[int64]struct{}, error)
	BeginRepair(context.Context, int64, string, RepairChange, string, string) (RepairOutcome, bool, error)
	FinishRepairProbe(context.Context, RepairOutcome) error
	FindRepairOperation(context.Context, int64, string) (RepairOutcome, error)
}

func (s *OpenAIGatewayService) repairRepo() (RepairRepository, error) {
	if !siteprofile.RoutingPilot() {
		return nil, ErrRepairScope
	}
	if s != nil {
		if repo, ok := s.accountRepo.(RepairRepository); ok {
			return repo, nil
		}
	}
	return nil, ErrRepairUnavailable
}

func MatchesRepairPilot(group int64, model string) bool {
	if !siteprofile.RoutingPilot() {
		return false
	}
	return group == RepairGroupID && model == RepairModel
}

type repairWSPublicModelKey struct{}

// WebSocket transport callbacks capture the handshake context. Keep the
// current public model available there even when successive turns map to
// another upstream name. Model mapping and provider ownership are unchanged.
func WithRepairWSPublicModel(ctx context.Context, group *int64, first string) (context.Context, func(string)) {
	if group == nil || *group != RepairGroupID {
		return ctx, func(string) {}
	}
	current := new(atomic.Pointer[string])
	set := func(model string) { current.Store(&model) }
	set(first)
	return context.WithValue(ctx, repairWSPublicModelKey{}, current), set
}

func inRepairPilot(ctx context.Context, group *int64, model string) bool {
	if current, ok := ctx.Value(repairWSPublicModelKey{}).(*atomic.Pointer[string]); ok {
		return group != nil && MatchesRepairPilot(*group, *current.Load())
	}
	if public, ok := RequestedPublicModelFromContext(ctx); ok {
		model = public
	} else if identity, ok := ctx.Value(priorityObservationContextKey{}).(priorityObservationIdentity); ok && group != nil && identity.hasGroup && identity.groupID == *group && identity.model != "" {
		// Ordinary channel remaps may leave RequestedPublicModel unset. The
		// authenticated handler captured the exact public model before routing.
		model = identity.model
	}
	return group != nil && MatchesRepairPilot(*group, model)
}

func (s *OpenAIGatewayService) scopedEligibility(ctx context.Context, id int64, group *int64, model string) error {
	if !inRepairPilot(ctx, group, model) {
		return nil
	}
	repo, err := s.repairRepo()
	if err != nil && !s.requireLatestTurnAdmission {
		return nil
	} // in-memory test/standalone services
	if err != nil {
		return denyOpenAITurn("latest_state_unavailable")
	}
	readCtx, cancel := context.WithTimeout(ctx, time.Second)
	defer cancel()
	line, err := repo.ReadRepairScope(readCtx, id)
	if err != nil {
		if s.repairDisabledInNativeConfig(ctx) {
			return nil
		}
		return denyOpenAITurn("latest_state_unavailable")
	}
	if line.State == "system_paused" {
		return denyOpenAITurn("scoped_system_pause")
	}
	return nil
}

func (s *OpenAIGatewayService) repairDisabledInNativeConfig(ctx context.Context) bool {
	if s == nil || s.settingService == nil {
		return false
	}
	read, cancel := context.WithTimeout(ctx, time.Second)
	defer cancel()
	cfg, err := s.settingService.GetPrioritySchedulingConfig(read)
	return err == nil && !IsRepairPriorityConfig(cfg)
}

func (s *OpenAIGatewayService) repairTarget(a *Account) (target, protocol, fingerprint string, err error) {
	group := RepairGroupID
	if a == nil || a.Platform != PlatformOpenAI || a.Type != AccountTypeAPIKey || a.IsShadow() || a.HasManagedOpenAIConnections() || !slices.Contains(a.GroupIDs, group) || !a.IsModelSupported(RepairModel) || a.GetMappedModel(RepairModel) != RepairModel || a.GetOpenAIProtocolAPIKey() == "" || !a.IsModelAllowedInGroup(&group, RepairModel) {
		return "", "", "", ErrRepairBlocked
	}
	base, err := s.validateUpstreamBaseURL(a.GetOpenAIBaseURL())
	if err != nil {
		return "", "", "", ErrRepairBlocked
	}
	u, err := url.Parse(base)
	if err != nil || u.Scheme != "https" || u.User != nil || u.RawQuery != "" || u.Fragment != "" {
		return "", "", "", ErrRepairBlocked
	}
	protocol = "responses"
	target = buildOpenAIResponsesURL(base)
	if !openai_compat.ShouldUseResponsesAPI(a.Extra) {
		protocol = "chat"
		target = buildOpenAIChatCompletionsURL(base)
	}
	// Credentials can rotate or move to another wallet at the same provider.
	// No URL, secret or digest is returned in an administrative response.
	hash := sha256.Sum256([]byte(fmt.Sprintf("%x\x00%s\x00%s\x00%s", openAITurnRouteFingerprint(a), target, protocol, a.GetOpenAIProtocolAPIKey())))
	return target, protocol, hex.EncodeToString(hash[:]), nil
}

func (s *OpenAIGatewayService) GetRepairScope(ctx context.Context, id int64) (RepairScope, error) {
	repo, err := s.repairRepo()
	if err != nil {
		return RepairScope{}, err
	}
	line, err := repo.ReadRepairScope(ctx, id)
	if err != nil {
		return line, err
	}
	a, err := s.accountRepo.GetByID(ctx, id)
	if err != nil {
		return line, err
	}
	if a == nil || !slices.Contains(a.GroupIDs, RepairGroupID) {
		return line, ErrRepairScope
	}
	_, _, fp, targetErr := s.repairTarget(a)
	line.ContractSupported = targetErr == nil
	line.ProbeSupported = targetErr == nil && fp == line.Fingerprint && line.MaxCostMicros > 0 && line.ValidUntil != nil && line.ValidUntil.After(time.Now())
	return line, nil
}
func (s *OpenAIGatewayService) GetRepairOperation(ctx context.Context, id int64, operation string) (RepairOutcome, error) {
	repo, err := s.repairRepo()
	if err != nil {
		return RepairOutcome{}, err
	}
	return repo.FindRepairOperation(ctx, id, operation)
}

func (s *OpenAIGatewayService) ChangeRepairScope(ctx context.Context, id int64, kind string, change RepairChange) (RepairOutcome, error) {
	repo, err := s.repairRepo()
	if err != nil {
		return RepairOutcome{}, err
	}
	if id <= 0 || !repairOperationID.MatchString(change.OperationID) || change.ExpectedRevision == nil || *change.ExpectedRevision < 0 || len(change.Reason) > 512 {
		return RepairOutcome{}, ErrRepairScope
	}
	switch kind {
	case "state":
		if (change.State != "active" && change.State != "system_paused") || strings.TrimSpace(change.Reason) == "" {
			return RepairOutcome{}, ErrRepairScope
		}
	case "contract":
		if !change.SupplierConfirmed || change.MaxRequestMicros < 1 || change.MaxRequestMicros > 10_000_000 || change.ValidUntil == nil || !change.ValidUntil.After(time.Now().Add(30*time.Second)) {
			return RepairOutcome{}, ErrRepairScope
		}
	case "probe":
		if change.Workbench && change.ProbeKind != "quality" && change.ProbeKind != "connectivity" || !change.Workbench && change.ProbeKind != "" {
			return RepairOutcome{}, ErrRepairScope
		}
		if change.MaxCostMicros < 1 || change.MaxCostMicros > 10_000_000 {
			return RepairOutcome{}, ErrRepairScope
		}
	default:
		return RepairOutcome{}, ErrRepairScope
	}
	a, err := s.accountRepo.GetByID(ctx, id)
	if err != nil {
		return RepairOutcome{}, err
	}
	if a == nil || !slices.Contains(a.GroupIDs, RepairGroupID) {
		return RepairOutcome{}, ErrRepairScope
	}
	target, protocol, fp, targetErr := s.repairTarget(a)
	if kind == "contract" && targetErr != nil {
		return RepairOutcome{}, targetErr
	}
	raw, _ := json.Marshal(change)
	hash := sha256.Sum256(append([]byte(kind+"\x00"), raw...))
	out, dispatch, err := repo.BeginRepair(ctx, id, kind, change, hex.EncodeToString(hash[:]), fp)
	if err != nil || !dispatch {
		return out, err
	}
	// Reservation committed. Even after a crash/retry this operation can never dispatch again.
	if targetErr != nil {
		out.State = "blocked"
		out.Reason = "route_changed"
		out.ChargedMicros = 0
	} else {
		s.runRepairProbe(ctx, a, target, protocol, fp, &out)
	}
	end, cancel := context.WithTimeout(context.WithoutCancel(ctx), 4*time.Second)
	defer cancel()
	if err = repo.FinishRepairProbe(end, out); err != nil {
		return RepairOutcome{}, err
	}
	return out, nil
}
