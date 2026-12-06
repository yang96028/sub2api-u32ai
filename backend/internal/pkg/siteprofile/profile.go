// Package siteprofile separates site-only behavior from shared builds.
package siteprofile

import (
	"net/mail"
	"os"
	"strings"
)

// BuildSite is set by the private image build, not by request or runtime config.
var BuildSite = "shared"

const ArchiveOwnerID int64 = 29

// ArchiveOwnerEmail is provided by trusted host configuration, not the image.
func ArchiveOwnerEmail() string {
	value := strings.ToLower(strings.TrimSpace(os.Getenv("SITE_U32_ARCHIVE_OWNER_EMAIL")))
	address, err := mail.ParseAddress(value)
	if err != nil || address.Name != "" || address.Address != value {
		return ""
	}
	return value
}

func Private() bool { return U32() || BuildSite == "x32ai" }

func U32() bool           { return BuildSite == "u32ai" }
func LegacyArchive() bool { return U32() && os.Getenv("SITE_U32_LEGACY_ARCHIVE") == "1" }
func RoutingPilot() bool  { return U32() && os.Getenv("SITE_U32_ROUTING_PILOT") == "1" }
