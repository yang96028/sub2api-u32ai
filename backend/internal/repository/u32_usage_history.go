package repository

import "github.com/Wei-Shaw/sub2api/internal/pkg/siteprofile"

// Only user-scoped display queries may read the archive. Billing and retention
// continue using the upstream usage_logs relation.
func userUsageSource(userID int64, includeNonConsumption bool) string {
	if !siteprofile.LegacyArchive() || userID != siteprofile.ArchiveOwnerID {
		return "usage_logs"
	}
	if includeNonConsumption {
		return "u32_usage_history"
	}
	return "(SELECT * FROM u32_usage_history WHERE history_counted) AS usage_history"
}
