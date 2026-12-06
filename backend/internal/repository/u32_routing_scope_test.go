package repository

import (
	"context"
	"database/sql"
	"encoding/json"
	"fmt"
	"os"
	"sync"
	"testing"
	"time"

	"github.com/Wei-Shaw/sub2api/internal/pkg/siteprofile"
	"github.com/Wei-Shaw/sub2api/internal/service"
	"github.com/stretchr/testify/require"
)

func TestU32RepairStore(t *testing.T) {
	dsn := os.Getenv("U32_REPAIR_TEST_POSTGRES")
	if dsn == "" {
		t.Skip("set U32_REPAIR_TEST_POSTGRES to an isolated empty PostgreSQL test database")
	}
	// This store fixture exercises the opt-in U32 priority and workbench policies.
	t.Setenv("SITE_U32_ROUTING_PILOT", "1")
	previousSite := siteprofile.BuildSite
	t.Cleanup(func() { siteprofile.BuildSite = previousSite })
	siteprofile.BuildSite = "u32ai"
	db, err := sql.Open("postgres", dsn)
	require.NoError(t, err)
	defer db.Close()
	var name string
	require.NoError(t, db.QueryRow("SELECT current_database()").Scan(&name))
	require.Equal(t, "u32_scoped_repair_mock", name, "fixture requires a dedicated disposable database")
	schema := fmt.Sprintf("scope_test_%d", time.Now().UnixNano())
	_, err = db.Exec("CREATE SCHEMA " + schema)
	require.NoError(t, err)
	fixture, err := sql.Open("postgres", dsn+" search_path="+schema)
	require.NoError(t, err)
	defer fixture.Close()
	db = fixture
	// The fixture creates its own schema in a fresh database and never touches the main site.
	_, err = db.Exec(`CREATE TABLE accounts(id bigint PRIMARY KEY,status text,schedulable bool,deleted_at timestamptz);
        CREATE TABLE account_groups(account_id bigint,group_id bigint);
        CREATE TABLE settings(key text PRIMARY KEY,value text,updated_at timestamptz);
        INSERT INTO accounts VALUES (68,'active',true,NULL),(98,'active',true,NULL);
        INSERT INTO account_groups VALUES(68,29),(68,21),(98,29)`)
	require.NoError(t, err)
	migration, err := os.ReadFile("../../migrations/394_u32_routing_repair.sql")
	require.NoError(t, err)
	_, err = db.Exec(string(migration))
	require.NoError(t, err)
	r := &accountRepository{sql: db}
	ctx := context.Background()
	before := service.DefaultPrioritySchedulingConfig()
	on := before
	on.Enabled = true
	on.GroupIDs = []int64{29}
	on.Models = []string{service.RepairModel}
	on.Mode = "experience"
	require.NoError(t, r.CompareRepairPriority(ctx, before, on))
	rev := int64(0)
	until := time.Now().UTC().Add(time.Hour)
	c := service.RepairChange{OperationID: "test-contract", ExpectedRevision: &rev, ValidUntil: &until, MaxRequestMicros: 500, SupplierConfirmed: true}
	o, d, err := r.BeginRepair(ctx, 68, "contract", c, "c", "fp")
	require.NoError(t, err)
	require.False(t, d)
	require.Equal(t, int64(1), o.Revision)
	o, _, err = r.BeginRepair(ctx, 68, "contract", c, "c", "fp")
	require.NoError(t, err)
	require.Equal(t, int64(1), o.Revision)
	_, _, err = r.BeginRepair(ctx, 68, "contract", c, "changed", "fp")
	require.ErrorIs(t, err, service.ErrRepairConflict)
	c = service.RepairChange{OperationID: "test-pause", ExpectedRevision: &rev, State: "system_paused", Reason: "attributed_failures"}
	_, _, err = r.BeginRepair(ctx, 68, "state", c, "p", "fp")
	require.ErrorIs(t, err, service.ErrRepairConflict)
	rev = 1
	o, _, err = r.BeginRepair(ctx, 68, "state", c, "p", "fp")
	require.NoError(t, err)
	rev = o.Revision
	ids, err := r.PausedRepairAccounts(ctx)
	require.NoError(t, err)
	require.Equal(t, map[int64]struct{}{68: {}}, ids)
	_, _, err = r.BeginRepair(ctx, 68, "state", service.RepairChange{State: "active", ExpectedRevision: &rev, OperationID: "test-early-resume"}, "e", "fp")
	require.ErrorIs(t, err, service.ErrRepairBlocked)
	b, err := r.ReadRepairBudget(ctx)
	require.NoError(t, err)
	require.Equal(t, int64(96), b.DailyLimit)
	require.Equal(t, int64(10_000_000), b.LifetimeLimitMicros)
	require.NoError(t, r.ChangeRepairBudget(ctx, b, service.RepairBudget{DailyLimit: 10, LifetimeLimitMicros: 500}))
	type result struct {
		out      service.RepairOutcome
		dispatch bool
		err      error
	}
	results := make(chan result, 2)
	var wg sync.WaitGroup
	for _, key := range []string{"concurrent-a", "concurrent-b"} {
		wg.Add(1)
		go func(id string) {
			defer wg.Done()
			q := service.RepairChange{OperationID: id, ExpectedRevision: &rev, MaxCostMicros: 500}
			out, dispatch, err := r.BeginRepair(ctx, 68, "probe", q, id, "fp")
			results <- result{out, dispatch, err}
		}(key)
	}
	wg.Wait()
	close(results)
	var probe service.RepairOutcome
	sent := 0
	for res := range results {
		if res.dispatch {
			require.NoError(t, res.err)
			sent++
			probe = res.out
		} else {
			require.ErrorIs(t, res.err, service.ErrRepairBlocked)
		}
	}
	require.Equal(t, 1, sent)
	require.Equal(t, "unknown", probe.State)
	q := service.RepairChange{OperationID: probe.OperationID, ExpectedRevision: &rev, MaxCostMicros: 500}
	replay, dispatch, err := r.BeginRepair(ctx, 68, "probe", q, q.OperationID, "fp")
	require.NoError(t, err)
	require.False(t, dispatch)
	require.Equal(t, probe, replay)
	probe.State = "passed"
	probe.Reason = "bounded_text_verified"
	require.NoError(t, r.FinishRepairProbe(ctx, probe))
	read, err := r.FindRepairOperation(ctx, 68, q.OperationID)
	require.NoError(t, err)
	require.Equal(t, probe, read)
	_, err = db.Exec("UPDATE accounts SET schedulable=false WHERE id=68")
	require.NoError(t, err)
	release := service.RepairChange{State: "active", OperationID: "verified-release", ExpectedRevision: &rev}
	_, _, err = r.BeginRepair(ctx, 68, "state", release, "r", "fp")
	require.ErrorIs(t, err, service.ErrRepairBlocked)
	_, err = db.Exec("UPDATE accounts SET schedulable=true WHERE id=68")
	require.NoError(t, err)
	_, _, err = r.BeginRepair(ctx, 68, "state", release, "r", "new-provider")
	require.ErrorIs(t, err, service.ErrRepairBlocked)
	o, _, err = r.BeginRepair(ctx, 68, "state", release, "r", "fp")
	require.NoError(t, err)
	require.Equal(t, "active", o.State)
	// An independent administrator replaces the live native policy via its
	// normal settings row. The previous scope must not survive re-enablement.
	rev = o.Revision
	c.OperationID = "second-pause"
	_, _, err = r.BeginRepair(ctx, 68, "state", c, "pause-again", "fp")
	require.NoError(t, err)
	offRaw, err := json.Marshal(before)
	require.NoError(t, err)
	_, err = db.Exec("UPDATE settings SET value=$1 WHERE key='priority_scheduling_v1'", string(offRaw))
	require.NoError(t, err)
	line, err := r.ReadRepairScope(ctx, 68)
	require.NoError(t, err)
	require.Equal(t, "active", line.State)
	require.Greater(t, line.Revision, rev)
	require.NoError(t, r.CompareRepairPriority(ctx, before, on))
	ids, err = r.PausedRepairAccounts(ctx)
	require.NoError(t, err)
	require.Empty(t, ids)
	require.ErrorIs(t, r.CompareRepairPriority(ctx, before, on), service.ErrRepairConflict)
	other := before
	other.TargetTPS += 5
	require.ErrorIs(t, r.CompareRepairPriority(ctx, on, other), service.ErrRepairConflict)
	require.NoError(t, r.CompareRepairPriority(ctx, on, before))
	_, err = db.Exec(`UPDATE u32_routing_operation SET created_at=(date_trunc('day',now() AT TIME ZONE 'Asia/Shanghai') AT TIME ZONE 'Asia/Shanghai') - interval '1 second' WHERE kind='probe'`)
	require.NoError(t, err)
	var today, spent int64
	require.NoError(t, db.QueryRow(repairSpendSQL).Scan(&today, &spent))
	require.Zero(t, today)
	require.Equal(t, int64(500), spent)

	t.Run("workbench publication and priced quality dispatch", func(t *testing.T) {
		p, err := r.ReadWorkbenchPolicy(ctx)
		require.NoError(t, err)
		require.Equal(t, service.EmptyWorkbenchPolicy(), p)
		p.Mode = "shadow"
		p.Accounts = []service.WorkbenchAccount{{AccountID: 68, Tier: "blocked"}}
		p, err = r.CompareWorkbenchPolicy(ctx, 0, p)
		require.NoError(t, err)
		_, err = r.CompareWorkbenchPolicy(ctx, 0, p)
		require.ErrorIs(t, err, service.ErrRepairConflict)
		fresh, err := r.ReadRepairScope(ctx, 68)
		require.NoError(t, err)
		request := service.RepairChange{OperationID: "workbench-seed-quality", ProbeKind: "quality", Workbench: true, ExpectedRevision: &fresh.Revision, MaxCostMicros: 500}
		_, _, err = r.BeginRepair(ctx, 68, "probe", request, "hash-quality", "fp")
		require.ErrorIs(t, err, service.ErrRepairBlocked)
		quote := service.RepairChange{OperationID: "workbench-quote", Workbench: true, ExpectedRevision: &fresh.Revision, MaxRequestMicros: 500, ValidUntil: &until, SupplierConfirmed: true}
		result, _, err := r.BeginRepair(ctx, 68, "contract", quote, "hash-quote", "fp")
		require.NoError(t, err)
		request.ExpectedRevision = &result.Revision
		// Existing subtest may have lowered the cap. The operator's CAS restores a sufficient ceiling.
		budget, err := r.ReadRepairBudget(ctx)
		require.NoError(t, err)
		require.NoError(t, r.ChangeRepairBudget(ctx, budget, service.RepairBudget{DailyLimit: 96, LifetimeLimitMicros: 10_000_000}))
		out, dispatch, err := r.BeginRepair(ctx, 68, "probe", request, "hash-quality", "fp")
		require.NoError(t, err)
		require.True(t, dispatch)
		require.True(t, out.Workbench)
		_, dispatch, err = r.BeginRepair(ctx, 68, "probe", request, "hash-quality", "fp")
		require.NoError(t, err)
		require.False(t, dispatch)
		p.Mode = "active"
		_, err = r.CompareWorkbenchPolicy(ctx, p.Revision, p)
		require.ErrorIs(t, err, service.ErrRepairBlocked)
		p.Accounts[0].Tier = "normal"
		p.Accounts[0].QualityValidUntil = &until
		p, err = r.CompareWorkbenchPolicy(ctx, p.Revision, p)
		require.NoError(t, err)
		require.ErrorIs(t, r.CompareRepairPriority(ctx, before, on), service.ErrRepairConflict)
		revision := p.Revision
		p.Accounts = []service.WorkbenchAccount{{AccountID: 12, Tier: "blocked"}}
		_, err = r.CompareWorkbenchPolicy(ctx, revision, p)
		require.ErrorIs(t, err, service.ErrRepairScope)
	})
}
