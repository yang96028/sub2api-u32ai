package admin

import (
	"errors"
	"net/http"
	"strconv"

	"github.com/Wei-Shaw/sub2api/internal/pkg/response"
	"github.com/Wei-Shaw/sub2api/internal/service"
	"github.com/gin-gonic/gin"
)

func repairRespond(c *gin.Context, out any, err error) {
	switch {
	case err == nil:
		response.Success(c, out)
	case errors.Is(err, service.ErrRepairScope):
		response.BadRequest(c, "invalid pilot scope or input")
	case errors.Is(err, service.ErrRepairOperationMissing):
		response.Error(c, http.StatusNotFound, "probe_operation_not_found")
	case errors.Is(err, service.ErrRepairConflict):
		response.Error(c, http.StatusConflict, "stale_revision_or_operation")
	case errors.Is(err, service.ErrRepairBlocked):
		response.Error(c, http.StatusUnprocessableEntity, "native_admission_or_contract_blocked")
	default:
		response.Error(c, http.StatusServiceUnavailable, "repair_state_unavailable")
	}
}
func repairID(c *gin.Context) (int64, bool) {
	id, e := strconv.ParseInt(c.Param("account_id"), 10, 64)
	group, g := strconv.ParseInt(c.Param("group_id"), 10, 64)
	if e != nil || g != nil || id <= 0 || !service.MatchesRepairPilot(group, c.Query("model")) {
		repairRespond(c, nil, service.ErrRepairScope)
		return 0, false
	}
	return id, true
}
func (h *AccountHandler) U32RepairStatus(c *gin.Context) {
	cfg, err := h.openAIGatewayService.RepairPriority(c.Request.Context())
	if err != nil {
		repairRespond(c, nil, err)
		return
	}
	budget, err := h.openAIGatewayService.GetRepairBudget(c.Request.Context())
	repairRespond(c, gin.H{"schema": 1, "group_id": service.RepairGroupID, "model": service.RepairModel, "config": cfg, "budget": budget}, err)
}
func (h *AccountHandler) U32RepairBudget(c *gin.Context) {
	var q struct {
		ExpectedDaily *int64 `json:"expected_daily_limit"`
		ExpectedLife  *int64 `json:"expected_lifetime_limit_micros"`
		Daily         *int64 `json:"daily_limit"`
		Life          *int64 `json:"lifetime_limit_micros"`
	}
	if c.ShouldBindJSON(&q) != nil || q.ExpectedDaily == nil || q.ExpectedLife == nil || q.Daily == nil || q.Life == nil {
		repairRespond(c, nil, service.ErrRepairScope)
		return
	}
	desired := service.RepairBudget{DailyLimit: *q.Daily, LifetimeLimitMicros: *q.Life}
	err := h.openAIGatewayService.SetRepairBudget(c.Request.Context(), service.RepairBudget{DailyLimit: *q.ExpectedDaily, LifetimeLimitMicros: *q.ExpectedLife}, desired)
	repairRespond(c, desired, err)
}
func (h *AccountHandler) U32RepairPriority(c *gin.Context) {
	var q struct {
		Expected *service.PrioritySchedulingConfig `json:"expected"`
		Desired  *service.PrioritySchedulingConfig `json:"desired"`
	}
	if c.ShouldBindJSON(&q) != nil || q.Expected == nil || q.Desired == nil {
		repairRespond(c, nil, service.ErrRepairScope)
		return
	}
	err := h.openAIGatewayService.SetRepairPriority(c.Request.Context(), *q.Expected, *q.Desired)
	repairRespond(c, q.Desired, err)
}
func (h *AccountHandler) U32RepairScope(c *gin.Context) {
	id, ok := repairID(c)
	if !ok {
		return
	}
	out, err := h.openAIGatewayService.GetRepairScope(c.Request.Context(), id)
	repairRespond(c, out, err)
}
func (h *AccountHandler) U32RepairOperation(c *gin.Context) {
	id, ok := repairID(c)
	if !ok {
		return
	}
	out, err := h.openAIGatewayService.GetRepairOperation(c.Request.Context(), id, c.Param("operation"))
	repairRespond(c, out, err)
}
func (h *AccountHandler) U32RepairChange(kind string) gin.HandlerFunc {
	return func(c *gin.Context) {
		id, ok := repairID(c)
		if !ok {
			return
		}
		var q service.RepairChange
		if c.ShouldBindJSON(&q) != nil {
			repairRespond(c, nil, service.ErrRepairScope)
			return
		}
		out, err := h.openAIGatewayService.ChangeRepairScope(c.Request.Context(), id, kind, q)
		repairRespond(c, out, err)
	}
}
