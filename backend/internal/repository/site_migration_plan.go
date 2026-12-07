package repository

import (
	"context"
	"database/sql"
	"fmt"
	"io/fs"

	"github.com/Wei-Shaw/sub2api/internal/pkg/siteprofile"
	"github.com/Wei-Shaw/sub2api/migrations"
)

const legacyTrafficMigration = "397_u32_preserve_user_traffic.sql"
const legacyHistoryMigration = "404_u32_user_usage_history.sql"

// Explicit allowlist: never infer migration ownership from a filename prefix.
var u32Migrations = [...]string{
	"394_u32_routing_repair.sql",
	legacyTrafficMigration,
	"400_compat_u32_request_diagnostics.sql",
	"400_restore_u32_request_diagnostics.sql",
	legacyHistoryMigration,
	"405_u32_dashboard_usage_cover_notx.sql",
}

type siteMigrationPlan struct {
	fs.FS
	u32, legacyArchive bool
}

func siteMigrationFS() siteMigrationPlan {
	return siteMigrationPlan{migrations.FS, siteprofile.U32(), siteprofile.LegacyArchive()}
}

func (p siteMigrationPlan) includes(name string) bool {
	for _, own := range u32Migrations {
		if name == own {
			return p.u32 && (p.legacyArchive || (name != legacyTrafficMigration && name != legacyHistoryMigration))
		}
	}
	return true
}

// Both migration application and Atlas baseline discovery use this filtered FS.
func (p siteMigrationPlan) ReadDir(dir string) ([]fs.DirEntry, error) {
	entries, err := fs.ReadDir(p.FS, dir)
	if err != nil || dir != "." {
		return entries, err
	}
	out := make([]fs.DirEntry, 0, len(entries))
	for _, entry := range entries {
		if p.includes(entry.Name()) {
			out = append(out, entry)
		}
	}
	return out, nil
}

func (p siteMigrationPlan) Open(name string) (fs.File, error) {
	if !p.includes(name) {
		return nil, &fs.PathError{Op: "open", Path: name, Err: fs.ErrNotExist}
	}
	return p.FS.Open(name)
}

type siteMigrationQuerier interface {
	QueryRowContext(context.Context, string, ...any) *sql.Row
}

func (p siteMigrationPlan) validate(ctx context.Context, conn siteMigrationQuerier) error {
	for _, name := range u32Migrations {
		if p.includes(name) {
			continue
		}
		var applied bool
		if err := conn.QueryRowContext(ctx, `SELECT EXISTS (SELECT 1 FROM schema_migrations WHERE filename = $1)`, name).Scan(&applied); err != nil {
			return fmt.Errorf("check site migration history: %w", err)
		}
		if applied {
			return fmt.Errorf("applied migration %s is not allowed by the site profile", name)
		}
	}
	if !p.legacyArchive {
		return nil
	}
	// This legacy schema uses a hardcoded ID in constraints, trigger and
	// backfill. Refuse to enable it unless the existing production owner matches.
	email := siteprofile.ArchiveOwnerEmail()
	if email == "" {
		return fmt.Errorf("legacy archive requires a valid SITE_U32_ARCHIVE_OWNER_EMAIL")
	}
	var users bool
	if err := conn.QueryRowContext(ctx, `SELECT to_regclass('public.users') IS NOT NULL`).Scan(&users); err != nil {
		return fmt.Errorf("check archive owner table: %w", err)
	}
	if !users {
		return fmt.Errorf("legacy archive requires an existing users table")
	}
	var owner bool
	if err := conn.QueryRowContext(ctx, `SELECT EXISTS (SELECT 1 FROM public.users WHERE id = $1 AND lower(email) = $2 AND deleted_at IS NULL)`, siteprofile.ArchiveOwnerID, email).Scan(&owner); err != nil {
		return fmt.Errorf("check archive owner: %w", err)
	}
	if !owner {
		return fmt.Errorf("legacy archive owner does not match the configured production identity")
	}
	return nil
}
