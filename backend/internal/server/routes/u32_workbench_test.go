//go:build unit

package routes

import (
	"context"
	"net/http/httptest"
	"testing"

	"github.com/Wei-Shaw/sub2api/internal/handler"
	adminhandler "github.com/Wei-Shaw/sub2api/internal/handler/admin"
	"github.com/Wei-Shaw/sub2api/internal/pkg/adminaccess"
	"github.com/Wei-Shaw/sub2api/internal/server/middleware"
	"github.com/Wei-Shaw/sub2api/internal/service"
	"github.com/gin-gonic/gin"
	"github.com/stretchr/testify/require"
)

func TestU32WorkbenchScopedHTTPPermissions(t *testing.T) {
	gin.SetMode(gin.TestMode)
	settings := service.NewSettingService(nil, nil)
	settings.SetScopedAdminKeyRepository(&scopedRouteKeys{})
	key, _, err := settings.CreateScopedAdminKey(context.Background(), service.ScopedAdminKeyInput{Name: "工作台只读", Enabled: true, Policy: adminaccess.Policy{GlobalPermissions: []string{"upstream.workbench.read"}}}, 9)
	require.NoError(t, err)
	auth := middleware.NewAdminAuthMiddleware(nil, service.NewUserService(&scopedRouteUsers{}, nil, nil, nil), settings, nil)
	accounts := &adminhandler.AccountHandler{}
	accounts.SetOpenAIGatewayService(&service.OpenAIGatewayService{})
	router := gin.New()
	RegisterAdminRoutes(router.Group("/api/v1"), &handler.Handlers{Admin: &handler.AdminHandlers{Account: accounts, Setting: adminhandler.NewSettingHandler(settings, nil, nil, nil, nil, nil, nil)}}, auth, middleware.AuditLogMiddleware(func(c *gin.Context) { c.Next() }), middleware.StepUpAuthMiddleware(func(c *gin.Context) { c.Next() }), nil, nil)
	const prefix = "/api/v1/admin/ops-routing/"
	for _, tc := range []struct {
		method, path, credential string
		status                   int
	}{
		{"GET", "workbench-observations", "", 401},
		{"GET", "workbench-observations", key, 200},
		{"PUT", "workbench-policy", key, 403},
		{"POST", "scopes/29/68/probes", key, 403},
	} {
		req := httptest.NewRequest(tc.method, prefix+tc.path, nil)
		if tc.credential != "" {
			req.Header.Set("x-api-key", tc.credential)
		}
		rec := httptest.NewRecorder()
		router.ServeHTTP(rec, req)
		require.Equal(t, tc.status, rec.Code, rec.Body.String())
	}
}
