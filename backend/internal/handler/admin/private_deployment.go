package admin

import (
	"encoding/json"
	"io"
	"net/http"

	"github.com/Wei-Shaw/sub2api/internal/pkg/response"
	"github.com/Wei-Shaw/sub2api/internal/service"
	"github.com/gin-gonic/gin"
)

func (h *SystemHandler) PrivateDeploymentStatus(c *gin.Context) {
	if c.GetString("auth_method") != service.AuditAuthMethodJWT {
		response.Error(c, http.StatusForbidden, "administrator session required")
		return
	}
	result, err := service.PrivateDeployment(c.Request.Context(), "deployment-status", "")
	if response.ErrorFrom(c, err) {
		return
	}
	response.Success(c, gin.H{"job": result.Job, "rollback_target": result.RollbackTarget})
}

func (h *SystemHandler) submitPrivateDeployment(c *gin.Context, op string) {
	if c.GetString("auth_method") != service.AuditAuthMethodJWT {
		response.Error(c, http.StatusForbidden, "administrator session required")
		return
	}
	var input struct {
		Version string `json:"version"`
	}
	decoder := json.NewDecoder(http.MaxBytesReader(c.Writer, c.Request.Body, 512))
	decoder.DisallowUnknownFields()
	if decoder.Decode(&input) != nil || decoder.Decode(new(any)) != io.EOF {
		response.Error(c, http.StatusBadRequest, "provide only the target version")
		return
	}
	result, err := service.PrivateDeployment(c.Request.Context(), op, input.Version)
	if response.ErrorFrom(c, err) {
		return
	}
	response.Success(c, gin.H{"job": result.Job, "need_restart": false})
}
