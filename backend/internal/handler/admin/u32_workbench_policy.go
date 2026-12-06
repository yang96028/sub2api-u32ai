package admin

import (
	"crypto/sha256"
	"encoding/hex"
	"io"
	"os"
	"sync"

	"github.com/Wei-Shaw/sub2api/internal/service"
	"github.com/gin-gonic/gin"
	"github.com/google/uuid"
)

// The candidate ring belongs to one process and is reset on every restart.
var workbenchGatewayInstance = uuid.NewString()

var workbenchGatewayVersion = sync.OnceValue(func() string {
	path, err := os.Executable()
	if err != nil {
		return ""
	}
	f, err := os.Open(path)
	if err != nil {
		return ""
	}
	defer f.Close()
	digest := sha256.New()
	if _, err = io.Copy(digest, f); err != nil {
		return ""
	}
	return hex.EncodeToString(digest.Sum(nil))
})

func workbenchPolicyResponse(c *gin.Context, p service.WorkbenchPolicy, err error) {
	repairRespond(c, struct {
		service.WorkbenchPolicy
		GatewayVersion  string `json:"gateway_version"`
		GatewayInstance string `json:"gateway_instance"`
	}{p, workbenchGatewayVersion(), workbenchGatewayInstance}, err)
}

func (h *AccountHandler) U32WorkbenchPolicy(c *gin.Context) {
	p, err := h.openAIGatewayService.WorkbenchPolicy(c.Request.Context())
	workbenchPolicyResponse(c, p, err)
}

func (h *AccountHandler) U32SetWorkbenchPolicy(c *gin.Context) {
	var q struct {
		service.WorkbenchPolicy
		ExpectedRevision *int64 `json:"expected_revision"`
	}
	if c.ShouldBindJSON(&q) != nil || q.ExpectedRevision == nil {
		repairRespond(c, nil, service.ErrRepairScope)
		return
	}
	p, err := h.openAIGatewayService.SetWorkbenchPolicy(c.Request.Context(), *q.ExpectedRevision, q.WorkbenchPolicy)
	workbenchPolicyResponse(c, p, err)
}

func (h *AccountHandler) U32WorkbenchObservations(c *gin.Context) {
	rows := h.openAIGatewayService.WorkbenchObservations()
	if rows == nil {
		rows = []service.WorkbenchObservation{}
	}
	repairRespond(c, gin.H{"items": rows, "group_id": service.RepairGroupID, "model": service.RepairModel, "gateway_version": workbenchGatewayVersion(), "gateway_instance": workbenchGatewayInstance}, nil)
}
