package admin

import (
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/Wei-Shaw/sub2api/internal/service"
	"github.com/gin-gonic/gin"
)

func TestPrivateDeploymentRequiresAdministratorSession(t *testing.T) {
	h := &SystemHandler{}
	for _, op := range []string{"deployment-status", "upgrade", "rollback"} {
		t.Run(op, func(t *testing.T) {
			w := httptest.NewRecorder()
			c, _ := gin.CreateTestContext(w)
			c.Request = httptest.NewRequest(http.MethodPost, "/", strings.NewReader(`{"version":"v2.26.0-u32ai.1"}`))
			if op == "deployment-status" {
				h.PrivateDeploymentStatus(c)
			} else {
				h.submitPrivateDeployment(c, op)
			}
			if w.Code != http.StatusForbidden {
				t.Fatalf("got %d, want %d", w.Code, http.StatusForbidden)
			}
		})
	}
}

func TestPrivateDeploymentRejectsNonVersionPayloads(t *testing.T) {
	h := &SystemHandler{}
	for _, op := range []string{"upgrade", "rollback"} {
		for _, body := range []string{
			`{"version":"v2.26.0-u32ai.1","image":"other"}`,
			`{"version":"v2.26.0-u32ai.1","command":"other"}`,
			`{"version":"v2.26.0-u32ai.1","service":"postgres"}`,
			`{"version":"v2.26.0-u32ai.1"} {}`,
			`{"version":"` + strings.Repeat("a", 512) + `"}`,
		} {
			w := httptest.NewRecorder()
			c, _ := gin.CreateTestContext(w)
			c.Set("auth_method", service.AuditAuthMethodJWT)
			c.Request = httptest.NewRequest(http.MethodPost, "/", strings.NewReader(body))
			h.submitPrivateDeployment(c, op)
			if w.Code != http.StatusBadRequest || !strings.Contains(w.Body.String(), "provide only the target version") {
				t.Fatalf("%s: got %d %s, want version-only rejection", op, w.Code, w.Body.String())
			}
		}
	}
}
