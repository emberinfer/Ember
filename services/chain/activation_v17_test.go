package chain

import (
	"path/filepath"
	"testing"
)

// Regression test for the v0.10.7 rehearsal failure (2026-12-04): the
// scratch chain activated 16→17 cleanly, but the first restart of a v17
// node exited immediately with "unsupported state version" because
// LoadStateWithUpgrade's allowlist stopped at 16. A validator that cannot
// restart after activation is a release-blocking defect — arming production
// would have traded five running v16 validators for five v17 validators
// that can never restart. Same defect class as the v15 fix (5669887),
// which added 15 to this same allowlist.
//
// The test exercises the exact restart path: a v17 state persisted with
// SaveState must load through LoadState and through OpenApplication (the
// entry point the validator binary uses on startup). A version beyond the
// allowlist (18) must still be rejected.
func TestV17StateReloadsAfterActivation(t *testing.T) {
	s, _ := testState(t)
	s.Version = 17
	s.Height = 232

	path := filepath.Join(t.TempDir(), "ember-state.json")
	if err := SaveState(path, s); err != nil {
		t.Fatalf("SaveState: %v", err)
	}

	loaded, err := LoadState(path)
	if err != nil {
		t.Fatalf("LoadState of a v17 state: %v", err)
	}
	if loaded.Version != 17 || loaded.Height != 232 {
		t.Fatalf("reloaded state = version %d height %d, want 17/232", loaded.Version, loaded.Height)
	}

	app, err := OpenApplication(path)
	if err != nil {
		t.Fatalf("OpenApplication of a v17 state: %v", err)
	}
	if app.committed == nil || app.committed.Version != 17 {
		t.Fatalf("OpenApplication committed version = %v, want 17", app.committed)
	}
}

func TestUnsupportedStateVersionStillRejected(t *testing.T) {
	s, _ := testState(t)
	s.Version = 18
	s.Height = 1

	path := filepath.Join(t.TempDir(), "ember-state.json")
	if err := SaveState(path, s); err != nil {
		t.Fatalf("SaveState: %v", err)
	}
	if _, err := LoadState(path); err == nil || err.Error() != "unsupported state version" {
		t.Fatalf("v18 state: got err %v, want 'unsupported state version'", err)
	}
}
