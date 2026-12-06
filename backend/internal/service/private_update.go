package service

import (
	"bufio"
	"context"
	"encoding/json"
	"io"
	"net"
	"regexp"
	"strconv"
	"strings"
	"time"

	infraerrors "github.com/Wei-Shaw/sub2api/internal/pkg/errors"
	"github.com/Wei-Shaw/sub2api/internal/pkg/siteprofile"
)

const privateUpdaterSocket = "/run/sub2api-updater/updater.sock"

var ErrPrivateDeploymentDisabled = infraerrors.Conflict("PRIVATE_DEPLOYMENT_DISABLED", "private site deployment is not enabled")

var privateVersionPattern = regexp.MustCompile(`^v(0|[1-9][0-9]{0,8})\.(0|[1-9][0-9]{0,8})\.(0|[1-9][0-9]{0,8})-(u32ai|x32ai)\.([1-9][0-9]{0,8})$`)

func privateVersionParts(version, site string) ([4]int, bool) {
	var parts [4]int
	m := privateVersionPattern.FindStringSubmatch(version)
	if len(m) != 6 || m[4] != site {
		return parts, false
	}
	for i, j := range []int{1, 2, 3, 5} {
		parts[i], _ = strconv.Atoi(m[j])
	}
	return parts, true
}

func privateVersionNewer(candidate, current, site string) bool {
	candidateParts, ok := privateVersionParts(candidate, site)
	currentParts, validCurrent := privateVersionParts(current, site)
	if !ok || !validCurrent {
		return false
	}
	for i, n := range candidateParts {
		if n != currentParts[i] {
			return n > currentParts[i]
		}
	}
	return false
}

type privateUpdaterResponse struct {
	OK                bool `json:"ok"`
	DeploymentEnabled bool `json:"deployment_enabled"`
	Latest            *struct {
		Site     string `json:"site"`
		Version  string `json:"version"`
		Phase    string `json:"phase"`
		Manifest struct {
			DatabaseRollback string `json:"database_rollback"`
		} `json:"manifest"`
	} `json:"latest_check"`
}

func (s *UpdateService) checkPrivateRelease(ctx context.Context, force bool) *UpdateInfo {
	disabled := false
	info := &UpdateInfo{
		CurrentVersion: s.currentVersion, LatestVersion: s.currentVersion,
		BuildType: s.buildType, PrivateSite: siteprofile.BuildSite, DeploymentEnabled: &disabled,
		DeploymentPhase: "unavailable", Cached: !force,
	}
	timeout := 2 * time.Second
	request := "{\"op\":\"status\"}\n"
	if force {
		timeout = 24 * time.Second
		request = "{\"op\":\"discover\"}\n"
	}
	ctx, cancel := context.WithTimeout(ctx, timeout)
	defer cancel()
	dialer := net.Dialer{}
	conn, err := dialer.DialContext(ctx, "unix", privateUpdaterSocket)
	if err != nil {
		return info
	}
	defer conn.Close()
	deadline, _ := ctx.Deadline()
	if conn.SetDeadline(deadline) != nil {
		return info
	}
	if _, err := io.WriteString(conn, request); err != nil {
		return info
	}
	line, err := bufio.NewReader(io.LimitReader(conn, 16384)).ReadBytes('\n')
	var result privateUpdaterResponse
	if err != nil || json.Unmarshal(line, &result) != nil {
		return info
	}
	latest := result.Latest
	if latest == nil {
		if result.OK {
			info.DeploymentPhase = "idle"
		}
		return info
	}
	if latest.Site != info.PrivateSite {
		return info
	}
	switch latest.Phase {
	case "checking", "rejected", "interrupted", "verified":
		info.DeploymentPhase = latest.Phase
	default:
		return info
	}
	current := s.currentVersion
	if !strings.HasPrefix(current, "v") {
		current = "v" + current
	}
	if result.OK && latest.Phase == "verified" && privateVersionNewer(latest.Version, current, info.PrivateSite) {
		info.LatestVersion = latest.Version
		info.HasUpdate = true
		*info.DeploymentEnabled = result.DeploymentEnabled
		if policy := latest.Manifest.DatabaseRollback; policy == "unknown" || policy == "same-schema" {
			info.DatabaseRollback = policy
		}
	}
	return info
}
