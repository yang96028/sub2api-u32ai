package adminaccess

import "testing"

func TestU32WorkbenchReadPublishPermissionsAreSeparate(t *testing.T) {
	read := Policy{GlobalPermissions: []string{"upstream.workbench.read"}}
	write := Policy{GlobalPermissions: []string{"upstream.workbench.publish"}}
	const prefix = "/api/v1/admin/ops-routing/"
	if !RouteAllowed(read, "GET", prefix+"workbench-observations") || !RouteAllowed(read, "GET", prefix+"workbench-policy") || RouteAllowed(read, "PUT", prefix+"workbench-policy") || !RouteAllowed(write, "PUT", prefix+"workbench-policy") || RouteAllowed(write, "PUT", prefix+"priority-config") {
		t.Fatal("pilot read and publish route boundaries changed")
	}
}
