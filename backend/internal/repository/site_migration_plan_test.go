package repository

import (
	"context"
	"io/fs"
	"regexp"
	"testing"

	"github.com/DATA-DOG/go-sqlmock"
	"github.com/Wei-Shaw/sub2api/internal/pkg/siteprofile"
	"github.com/Wei-Shaw/sub2api/internal/service"
	"github.com/Wei-Shaw/sub2api/migrations"
	"github.com/stretchr/testify/require"
)

// Only call from serial tests. Setenv also rejects parallel tests and ancestors.
func setArchiveTestProfile(t *testing.T, site, archive string) {
	t.Helper()
	t.Setenv("SITE_U32_LEGACY_ARCHIVE", archive)
	t.Setenv("SITE_U32_ARCHIVE_OWNER_EMAIL", "archive-owner@smoke.invalid")
	previous := siteprofile.BuildSite
	t.Cleanup(func() { siteprofile.BuildSite = previous })
	siteprofile.BuildSite = site
}

func TestSiteMigrationPlanFiltersEmbeddedMigrations(t *testing.T) {
	for _, tt := range []struct {
		name, site, archive        string
		includeU32, includeArchive bool
	}{
		{"x32_ignores_copied_flag", "x32ai", "1", false, false},
		{"shared_ignores_copied_flag", "shared", "1", false, false},
		{"u32_requires_archive_opt_in", "u32ai", "", true, false},
		{"u32_with_legacy_archive", "u32ai", "1", true, true},
	} {
		t.Run(tt.name, func(t *testing.T) {
			setArchiveTestProfile(t, tt.site, tt.archive)
			plan := siteMigrationFS()
			listed, err := fs.Glob(plan, "*.sql")
			require.NoError(t, err)
			all, err := fs.Glob(migrations.FS, "*.sql")
			require.NoError(t, err)
			// Explicit filenames make the test independent of the production allowlist.
			siteOnly := map[string]bool{
				"394_u32_routing_repair.sql":              tt.includeU32,
				"397_u32_preserve_user_traffic.sql":       tt.includeArchive,
				"400_compat_u32_request_diagnostics.sql":  tt.includeU32,
				"400_restore_u32_request_diagnostics.sql": tt.includeU32,
				"404_u32_user_usage_history.sql":          tt.includeArchive,
				"405_u32_dashboard_usage_cover_notx.sql":  tt.includeU32,
			}
			for name, included := range siteOnly {
				require.Contains(t, all, name)
				if !included {
					_, err := fs.ReadFile(plan, name)
					require.ErrorIs(t, err, fs.ErrNotExist, name)
					continue
				}
				original, err := fs.ReadFile(migrations.FS, name)
				require.NoError(t, err)
				filtered, err := fs.ReadFile(plan, name)
				require.NoError(t, err)
				require.Equal(t, original, filtered, name)
			}
			var want []string
			for _, name := range all {
				if include, siteSpecific := siteOnly[name]; !siteSpecific || include {
					want = append(want, name)
				}
			}
			require.Equal(t, want, listed)
		})
	}
}

func TestSiteMigrationPlanRejectsForeignHistoryAndWrongArchiveOwner(t *testing.T) {
	const historyQuery = `SELECT EXISTS (SELECT 1 FROM schema_migrations WHERE filename = $1)`
	for _, tt := range []struct{ name, site, foreign string }{
		{"x32_rejects_applied_archive", "x32ai", "397_u32_preserve_user_traffic.sql"},
		{"u32_checks_existing_owner", "u32ai", ""},
	} {
		t.Run(tt.name, func(t *testing.T) {
			setArchiveTestProfile(t, tt.site, "1")
			db, mock, err := sqlmock.New(sqlmock.QueryMatcherOption(sqlmock.QueryMatcherEqual))
			require.NoError(t, err)
			defer db.Close()
			conn, err := db.Conn(context.Background())
			require.NoError(t, err)
			defer conn.Close()
			want := "legacy archive owner does not match"
			if tt.foreign != "" {
				mock.ExpectQuery(historyQuery).WithArgs("394_u32_routing_repair.sql").WillReturnRows(sqlmock.NewRows([]string{"exists"}).AddRow(false))
				mock.ExpectQuery(historyQuery).WithArgs(tt.foreign).WillReturnRows(sqlmock.NewRows([]string{"exists"}).AddRow(true))
				want = "applied migration " + tt.foreign + " is not allowed"
			} else {
				mock.ExpectQuery(`SELECT to_regclass('public.users') IS NOT NULL`).WillReturnRows(sqlmock.NewRows([]string{"exists"}).AddRow(true))
				mock.ExpectQuery(`SELECT EXISTS (SELECT 1 FROM public.users WHERE id = $1 AND lower(email) = $2 AND deleted_at IS NULL)`).
					WithArgs(int64(29), "archive-owner@smoke.invalid").WillReturnRows(sqlmock.NewRows([]string{"exists"}).AddRow(false))
			}
			require.ErrorContains(t, siteMigrationFS().validate(context.Background(), conn), want)
			require.NoError(t, mock.ExpectationsWereMet())
		})
	}
}

func TestSiteMigrationPlanRequiresConfiguredArchiveEmail(t *testing.T) {
	setArchiveTestProfile(t, "u32ai", "1")
	t.Setenv("SITE_U32_ARCHIVE_OWNER_EMAIL", "")
	db, mock, err := sqlmock.New()
	require.NoError(t, err)
	defer db.Close()
	conn, err := db.Conn(context.Background())
	require.NoError(t, err)
	defer conn.Close()
	require.ErrorContains(t, siteMigrationFS().validate(context.Background(), conn), "requires a valid SITE_U32_ARCHIVE_OWNER_EMAIL")
	require.NoError(t, mock.ExpectationsWereMet())
}

func TestSiteUsageArchiveRuntimeGate(t *testing.T) {
	for _, tt := range []struct {
		name, site, archive string
		allowed             bool
	}{
		{"x32_ignores_copied_flag", "x32ai", "1", false},
		{"u32_requires_opt_in", "u32ai", "", false},
		{"u32_explicit_opt_in", "u32ai", "1", true},
	} {
		t.Run(tt.name, func(t *testing.T) {
			setArchiveTestProfile(t, tt.site, tt.archive)
			require.Equal(t, "usage_logs", userUsageSource(30, true))
			for _, includeNonConsumption := range []bool{false, true} {
				want := "usage_logs"
				if tt.allowed {
					want = "(SELECT * FROM u32_usage_history WHERE history_counted) AS usage_history"
					if includeNonConsumption {
						want = "u32_usage_history"
					}
				}
				require.Equal(t, want, userUsageSource(29, includeNonConsumption))
			}

			db, mock, err := sqlmock.New()
			require.NoError(t, err)
			defer db.Close()
			r := &usageLogRepository{sql: db}
			expectMiss := func(source string, id int64) {
				mock.ExpectQuery(regexp.QuoteMeta(" FROM " + source + " WHERE id = $1")).
					WithArgs(id).WillReturnRows(sqlmock.NewRows([]string{"id"}))
			}
			for _, id := range []int64{42, -42} {
				if id > 0 {
					expectMiss("usage_logs", id)
				}
				if tt.allowed {
					expectMiss("u32_usage_history", id)
				}
				_, err := r.GetByID(context.Background(), id)
				require.ErrorIs(t, err, service.ErrUsageLogNotFound)
			}
			require.NoError(t, mock.ExpectationsWereMet())
		})
	}
}
