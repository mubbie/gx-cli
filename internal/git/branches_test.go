package git

import (
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"
)

func TestResolveBranches(t *testing.T) {
	dir := setupTestRepo(t)
	chdir(t, dir)

	// Create some branches
	run := func(args ...string) {
		cmd := exec.Command("git", append([]string{"-C", dir}, args...)...)
		if out, err := cmd.CombinedOutput(); err != nil {
			t.Fatalf("git %v failed: %s\n%s", args, err, out)
		}
	}
	run("checkout", "-b", "feature/auth")
	run("checkout", "-b", "feature/search")
	run("checkout", "main")

	// Exact match
	result := ResolveBranches("feature/auth")
	if len(result) != 1 || result[0] != "feature/auth" {
		t.Errorf("exact match failed: %v", result)
	}

	// Glob match
	result = ResolveBranches("feature/*")
	if len(result) != 2 {
		t.Errorf("glob match expected 2, got %d: %v", len(result), result)
	}

	// No match
	result = ResolveBranches("nonexistent")
	if len(result) != 0 {
		t.Errorf("expected no match, got %v", result)
	}
}

func TestMergedBranches(t *testing.T) {
	dir := setupTestRepo(t)
	chdir(t, dir)

	// Create and merge a branch
	run := func(args ...string) {
		cmd := exec.Command("git", args...)
		cmd.Dir = dir
		if out, err := cmd.CombinedOutput(); err != nil {
			t.Fatalf("git %v failed: %s\n%s", args, err, out)
		}
	}
	run("checkout", "-b", "feature/done")
	if err := os.WriteFile(filepath.Join(dir, "done.txt"), []byte("done"), 0644); err != nil {
		t.Fatalf("WriteFile: %v", err)
	}
	run("add", "done.txt")
	run("commit", "-m", "done")
	run("checkout", "main")
	run("merge", "feature/done")

	merged := MergedBranches("main")
	if !merged["feature/done"] {
		t.Error("feature/done should be merged")
	}
}

// Regression: `git branch --merged` marks branches checked out in another
// worktree with "+ "; that marker must not end up in the branch name.
func TestMergedBranchesWithLinkedWorktree(t *testing.T) {
	dir := setupTestRepo(t)
	gitIn(t, dir, "branch", "merged-feature")
	wt := filepath.Join(t.TempDir(), "wt")
	gitIn(t, dir, "worktree", "add", "--quiet", wt, "merged-feature")
	chdir(t, dir)

	set := MergedBranches("main")
	if !set["merged-feature"] {
		t.Fatalf("expected merged-feature in merged set, got %v", set)
	}
	for name := range set {
		if strings.HasPrefix(name, "+") || strings.HasPrefix(name, "*") {
			t.Errorf("marker leaked into branch name: %q", name)
		}
	}
}

func TestRemoteBranchExistsIsExact(t *testing.T) {
	dir := setupTestRepo(t)
	chdir(t, dir)
	gitIn(t, dir, "update-ref", "refs/remotes/origin/feature-x", "HEAD")
	if !RemoteBranchExists("feature-x") {
		t.Fatal("feature-x not found")
	}
	if RemoteBranchExists("feature-*") {
		t.Fatal("a pattern matched as if it were a branch name")
	}
}

// Globs never let * or ? cross a "/", and "\" escapes, on every OS: with
// filepath.Match on Windows, gx nuke 'tmp/*' matched tmp/deep/two.
func TestMatchBranchIsTheSameOnEveryOS(t *testing.T) {
	cases := []struct {
		pattern, name string
		want          bool
	}{
		{"tmp/*", "tmp/one", true},
		{"tmp/*", "tmp/deep/two", false},
		{"tmp/*/*", "tmp/deep/two", true},
		{"*", "tmp/one", false},
		{"feat*", "feature/x", false},
		{"tmp/?", "tmp/a", true},
		{"tmp?a", "tmp/a", false},
		{"tmp/[a-c]", "tmp/b", true},
		{`tmp/\*`, "tmp/*", true},
		{`tmp/\*`, "tmp/x", false},
		{`a\?b`, "a?b", true},
		{`a\?b`, "axb", false},
	}
	for _, c := range cases {
		if got := matchBranch(c.pattern, c.name); got != c.want {
			t.Errorf("matchBranch(%q, %q) = %v, want %v", c.pattern, c.name, got, c.want)
		}
	}
}
