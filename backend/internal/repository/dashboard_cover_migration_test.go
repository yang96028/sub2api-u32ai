package repository

import (
	"context"
	"database/sql"
	"testing"

	"github.com/DATA-DOG/go-sqlmock"
	"github.com/stretchr/testify/require"
)

func TestVerifyDashboardCoverIndex(t *testing.T) {
	for _, tc := range []struct {
		name                         string
		definition                   string
		ready, absent, before, valid bool
	}{
		{name: "existing production definition", definition: dashboardUsageCoverDefinition, ready: true, before: true, valid: true},
		{name: "missing before creation", absent: true, before: true, valid: true},
		{name: "missing after creation", absent: true},
		{name: "invalid PostgreSQL index", definition: dashboardUsageCoverDefinition, before: true},
		{name: "wrong covering definition", definition: "CREATE INDEX unexpected", ready: true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			db, mock, err := sqlmock.New()
			require.NoError(t, err)
			defer db.Close()
			expect := mock.ExpectQuery(`SELECT pg_catalog.pg_get_indexdef`).WithArgs(dashboardUsageCoverIndex)
			if tc.absent {
				expect.WillReturnError(sql.ErrNoRows)
			} else {
				expect.WillReturnRows(sqlmock.NewRows([]string{"definition", "ready"}).AddRow(tc.definition, tc.ready))
			}
			err = verifyDashboardCoverIndex(context.Background(), db, tc.before)
			if tc.valid {
				require.NoError(t, err)
			} else {
				require.Error(t, err)
			}
			require.NoError(t, mock.ExpectationsWereMet())
		})
	}
}
