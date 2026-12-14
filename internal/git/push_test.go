package git

import (
	"os"
	"path/filepath"
	"testing"
)

func TestParsePushPorcelain(t *testing.T) {
	out := "To ../origin.git\n" +
		"+\trefs/heads/a:refs/heads/a\tabc...def (forced update)\n" +
		"=\trefs/heads/b:refs/heads/b\t[up to date]\n" +
		"!\trefs/heads/c:refs/heads/c\t[rejected] (stale info)\n" +
		"Done\n"
	got := parsePushPorcelain(out)
	if len(got) != 3 || got["refs/heads/a"] != nil || got["refs/heads/b"] != nil {
		t.Fatalf("got %v", got)
	}
	if got["refs/heads/c"] == nil || got["refs/heads/c"].Error() != "[rejected] (stale info)" {
		t.Fatalf("c = %v", got["refs/heads/c"])
	}
}

// A background fetch (an IDE's auto-fetch) moves origin/<branch> to a commit
// someone else pushed. --force-with-lease alone would then overwrite it.
func TestForcePushBranchesRespectsUnseenRemoteCommits(t *testing.T) {
	if !SupportsForceIfIncludes() {
		t.Skip("git < 2.30")
	}
	base := t.TempDir()
	origin := filepath.Join(base, "origin.git")
	work := filepath.Join(base, "work")
	other := filepath.Join(base, "other")
	gitIn(t, base, "init", "--quiet", "--bare", "-b", "main", origin)
	for _, d := range []string{work, other} {
		gitIn(t, base, "clone", "--quiet", origin, d)
		gitIn(t, d, "config", "user.name", "T")
		gitIn(t, d, "config", "user.email", "t@example.com")
	}
	commit := func(dir, name string) {
		os.WriteFile(filepath.Join(dir, name), []byte(name), 0o644)
		gitIn(t, dir, "add", name)
		gitIn(t, dir, "commit", "--quiet", "-m", name)
	}
	gitIn(t, work, "checkout", "--quiet", "-b", "B")
	commit(work, "b")
	gitIn(t, work, "push", "--quiet", "-u", "origin", "B")
	gitIn(t, other, "fetch", "--quiet")
	gitIn(t, other, "checkout", "--quiet", "B")
	commit(other, "theirs")
	gitIn(t, other, "push", "--quiet", "origin", "B")
	theirs := gitIn(t, other, "rev-parse", "B")

	gitIn(t, work, "fetch", "--quiet", "origin")
	gitIn(t, work, "commit", "--quiet", "--amend", "-m", "rewritten")
	chdir(t, work)
	if err := ForcePushBranches("origin", []string{"B"}, IntegratedRemoteTips("origin", LocalBranchHeads(), []string{"B"}))["B"]; err == nil {
		t.Fatal("push should have been rejected")
	}
	if got := gitIn(t, origin, "rev-parse", "B"); got != theirs {
		t.Fatal("someone else's commit was overwritten")
	}

	// Once integrated, the push goes through, and several branches go in one call.
	gitIn(t, work, "rebase", "--quiet", "origin/B")
	gitIn(t, work, "branch", "C")
	res := ForcePushBranches("origin", []string{"B", "C"}, nil)
	if res["B"] != nil || res["C"] != nil {
		t.Fatalf("push failed: %v", res)
	}
}

func TestCheckoutNeverTouchesPaths(t *testing.T) {
	dir := setupTestRepo(t)
	chdir(t, dir)
	os.WriteFile(filepath.Join(dir, "README.md"), []byte("local edit\n"), 0o644)
	if err := Checkout("README.md"); err == nil {
		t.Fatal("expected an error: README.md is not a branch")
	}
	if data, _ := os.ReadFile(filepath.Join(dir, "README.md")); string(data) != "local edit\n" {
		t.Fatalf("local edit lost: %q", data)
	}
}

// git expires reflog entries after 90 days (gc.reflogExpire). Without them
// --force-if-includes rejects every rewrite of an old branch. When the local
// branch contained the remote tip before it was rewritten, the explicit lease
// lets the push through.
func TestForcePushBranchesWithExpiredReflog(t *testing.T) {
	base := t.TempDir()
	origin := filepath.Join(base, "origin.git")
	work := filepath.Join(base, "work")
	gitIn(t, base, "init", "--quiet", "--bare", "-b", "main", origin)
	gitIn(t, base, "clone", "--quiet", origin, work)
	gitIn(t, work, "config", "user.name", "T")
	gitIn(t, work, "config", "user.email", "t@example.com")
	os.WriteFile(filepath.Join(work, "b"), []byte("b"), 0o644)
	gitIn(t, work, "checkout", "--quiet", "-b", "B")
	gitIn(t, work, "add", "b")
	gitIn(t, work, "commit", "--quiet", "-m", "b")
	gitIn(t, work, "push", "--quiet", "-u", "origin", "B")
	gitIn(t, work, "reflog", "expire", "--expire=now", "--all")
	chdir(t, work)

	leases := IntegratedRemoteTips("origin", LocalBranchHeads(), []string{"B"})
	gitIn(t, work, "commit", "--quiet", "--amend", "-m", "b rewritten")
	if err := ForcePushBranches("origin", []string{"B"}, leases)["B"]; err != nil {
		t.Fatalf("push rejected: %v", err)
	}
	if gitIn(t, origin, "rev-parse", "B") != gitIn(t, work, "rev-parse", "B") {
		t.Fatal("remote not updated")
	}
}
