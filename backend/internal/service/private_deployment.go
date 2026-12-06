package service

import (
	"bufio"
	"context"
	"encoding/json"
	"io"
	"net"
	"time"

	infraerrors "github.com/Wei-Shaw/sub2api/internal/pkg/errors"
	"github.com/Wei-Shaw/sub2api/internal/pkg/siteprofile"
)

type PrivateDeploymentJob struct {
	Phase     string `json:"phase"`
	Operation string `json:"operation"`
	Target    string `json:"to"`
	Code      string `json:"code,omitempty"`
}

// Exchange only a fixed operation and a validated version. No shell or image
// identifiers pass from the panel to the privileged host boundary.
type PrivateDeploymentResult struct {
	OK             bool                  `json:"ok"`
	Job            *PrivateDeploymentJob `json:"deployment_job"`
	RollbackTarget string                `json:"rollback_target"`
	Code           string                `json:"code"`
}

func PrivateDeployment(ctx context.Context, op, target string) (*PrivateDeploymentResult, error) {
	if !siteprofile.Private() {
		return nil, ErrPrivateDeploymentDisabled
	}
	payload := map[string]string{"op": op}
	switch op {
	case "upgrade", "rollback":
		if _, ok := privateVersionParts(target, siteprofile.BuildSite); !ok {
			return nil, infraerrors.BadRequest("PRIVATE_VERSION_INVALID", "invalid private site version")
		}
		payload["version"] = target
	case "deployment-status":
	default:
		return nil, ErrPrivateDeploymentDisabled
	}
	ctx, cancel := context.WithTimeout(ctx, 3*time.Second)
	defer cancel()
	conn, err := (&net.Dialer{}).DialContext(ctx, "unix", privateUpdaterSocket)
	if err != nil {
		return nil, ErrPrivateDeploymentDisabled
	}
	defer conn.Close()
	deadline, _ := ctx.Deadline()
	if conn.SetDeadline(deadline) != nil || json.NewEncoder(conn).Encode(payload) != nil {
		return nil, ErrPrivateDeploymentDisabled
	}
	reply, err := bufio.NewReader(io.LimitReader(conn, 16384)).ReadBytes('\n')
	var result PrivateDeploymentResult
	if err != nil || json.Unmarshal(reply, &result) != nil {
		return nil, ErrPrivateDeploymentDisabled
	}
	if !result.OK {
		if result.Code == "deployment_busy" {
			return nil, infraerrors.Conflict("PRIVATE_DEPLOYMENT_BUSY", "a deployment is already running")
		}
		return nil, ErrPrivateDeploymentDisabled
	}
	if _, ok := privateVersionParts(result.RollbackTarget, siteprofile.BuildSite); !ok {
		result.RollbackTarget = ""
	}
	return &result, nil
}
