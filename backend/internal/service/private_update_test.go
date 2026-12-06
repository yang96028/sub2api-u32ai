package service

import "testing"

func TestPrivateVersionNewer(t *testing.T) {
	for _, tc := range []struct {
		candidate, current string
		newer              bool
	}{
		{"v2.26.0-u32ai.10", "v2.26.0-u32ai.9", true},
		{"v2.26.0-u32ai.1", "v2.9.0-u32ai.99", true},
		{"v2.26.0-x32ai.10", "v2.26.0-u32ai.9", false},
		{"v2.26.0-u32ai.01", "v2.26.0-u32ai.1", false},
		{"v2.26.0-u32ai.2", "v2.26.0-u32ai.2", false},
		{"v2.26.0-u32ai.1", "v2.26.0-u32ai.2", false},
		{"v2.26.0-u32ai.1", "v2.26.0-u32ai-dashboard.1", false},
	} {
		if got := privateVersionNewer(tc.candidate, tc.current, "u32ai"); got != tc.newer {
			t.Errorf("%q newer than %q = %v, want %v", tc.candidate, tc.current, got, tc.newer)
		}
	}
}
