package git

import (
	"os"
	"path/filepath"
	"strings"
	"testing"
)

// commitFile writes name and commits it on the current branch, returning the
// new commit.
func commitFile(t *testing.T, dir, name, content string) string {
	t.Helper()
	if err := os.WriteFile(filepath.Join(dir, name), []byte(content), 0o644); err != nil {
		t.Fatalf("WriteFile: %v", err)
	}
	gitIn(t, dir, "add", name)
	gitIn(t, dir, "commit", "-q", "-m", name)
	return strings.TrimSpace(gitIn(t, dir, "rev-parse", "HEAD"))
}

func TestIntegratedRecognisesHowWorkLands(t *testing.T) {
	dir := setupTestRepo(t)
	chdir(t, dir)
	gitIn(t, dir, "checkout", "-q", "-b", "A")
	commitFile(t, dir, "a1.txt", "a1\n")
	aTip := commitFile(t, dir, "a2.txt", "a2\n")
	gitIn(t, dir, "checkout", "-q", "main")

	if Integrated("main", aTip) {
		t.Fatal("unmerged work reported as landed")
	}

	gitIn(t, dir, "checkout", "-q", "-b", "squashed", "main")
	gitIn(t, dir, "merge", "-q", "--squash", "A")
	gitIn(t, dir, "commit", "-q", "-m", "A squashed")
	if !Integrated("squashed", aTip) {
		t.Fatal("squash merge not recognised")
	}

	gitIn(t, dir, "checkout", "-q", "-b", "picked", "main")
	gitIn(t, dir, "cherry-pick", "main..A")
	if !Integrated("picked", aTip) {
		t.Fatal("rebase merge not recognised")
	}

	gitIn(t, dir, "checkout", "-q", "-b", "merged", "main")
	gitIn(t, dir, "merge", "-q", "--no-ff", "-m", "merge A", "A")
	if !Integrated("merged", aTip) {
		t.Fatal("merge commit not recognised")
	}

	gitIn(t, dir, "checkout", "-q", "-b", "half", "main")
	gitIn(t, dir, "cherry-pick", "A~1")
	if Integrated("half", aTip) {
		t.Fatal("half of A reported as landed")
	}
}

func TestForkPointPrefersTheNewerValidCandidate(t *testing.T) {
	dir := setupTestRepo(t)
	chdir(t, dir)
	gitIn(t, dir, "checkout", "-q", "-b", "A")
	a1 := commitFile(t, dir, "a1.txt", "a1\n")
	gitIn(t, dir, "checkout", "-q", "-b", "B")
	b1 := commitFile(t, dir, "b1.txt", "b1\n")

	// Parent tip and recorded parent_head agree.
	if fork, exact := ForkPoint(b1, a1, a1); fork != a1 || !exact {
		t.Fatalf("got %s %v, want %s true", fork, exact, a1)
	}

	// A gained a commit B doesn't have: the recorded parent_head still holds.
	gitIn(t, dir, "checkout", "-q", "A")
	a2 := commitFile(t, dir, "a2.txt", "a2\n")
	if fork, exact := ForkPoint(b1, a2, a1); fork != a1 || !exact {
		t.Fatalf("new parent commit: got %s %v, want %s true", fork, exact, a1)
	}

	// A was amended and nothing was recorded: fall back to the merge base.
	gitIn(t, dir, "reset", "-q", "--hard", "main")
	amended := commitFile(t, dir, "a1.txt", "a1 amended\n")
	main := strings.TrimSpace(gitIn(t, dir, "rev-parse", "main"))
	if fork, exact := ForkPoint(b1, amended, ""); fork != main || exact {
		t.Fatalf("amended parent: got %s %v, want %s false", fork, exact, main)
	}
	// With parent_head recorded, the amend doesn't matter.
	if fork, exact := ForkPoint(b1, amended, a1); fork != a1 || !exact {
		t.Fatalf("amended parent with parent_head: got %s %v", fork, exact)
	}

	// B picked up a later parent commit: the parent tip is newer.
	gitIn(t, dir, "checkout", "-q", "B")
	gitIn(t, dir, "reset", "-q", "--hard", a2)
	b2 := commitFile(t, dir, "b2.txt", "b2\n")
	if fork, exact := ForkPoint(b2, a2, a1); fork != a2 || !exact {
		t.Fatalf("later parent commit: got %s %v, want %s true", fork, exact, a2)
	}
}

func TestWorktreeBranchesSkipsTheCurrentWorktree(t *testing.T) {
	dir := setupTestRepo(t)
	chdir(t, dir)
	gitIn(t, dir, "branch", "elsewhere")
	wt := filepath.Join(t.TempDir(), "wt")
	gitIn(t, dir, "worktree", "add", "-q", wt, "elsewhere")
	got := WorktreeBranches()
	if _, ok := got["main"]; ok {
		t.Fatalf("current branch listed: %v", got)
	}
	if p, ok := got["elsewhere"]; !ok || filepath.Base(p) != "wt" {
		t.Fatalf("elsewhere missing: %v", got)
	}
}

// The graph must answer exactly as git does, for commits inside it, at its
// edge, below it and unrelated to it.
func TestGraphAgreesWithGit(t *testing.T) {
	dir := setupTestRepo(t)
	chdir(t, dir)
	m0 := strings.TrimSpace(gitIn(t, dir, "rev-parse", "HEAD"))
	gitIn(t, dir, "checkout", "-q", "-b", "A")
	a1 := commitFile(t, dir, "a1.txt", "a1\n")
	gitIn(t, dir, "checkout", "-q", "-b", "B")
	b1 := commitFile(t, dir, "b1.txt", "b1\n")
	b2 := commitFile(t, dir, "b2.txt", "b2\n")
	gitIn(t, dir, "checkout", "-q", "main")
	m1 := commitFile(t, dir, "m1.txt", "m1\n")
	gitIn(t, dir, "checkout", "-q", "--orphan", "lone")
	lone := commitFile(t, dir, "lone.txt", "lone\n")

	g := LoadGraph([]string{a1, b2}, m1)
	all := []string{m0, m1, a1, b1, b2, lone}
	for _, a := range all {
		for _, b := range all {
			if got, want := g.IsAncestor(a, b), IsAncestor(a, b); got != want {
				t.Errorf("IsAncestor(%s, %s) = %v, git says %v", a[:7], b[:7], got, want)
			}
		}
	}
	for _, c := range []struct {
		base, tip string
		want      int
	}{
		{a1, b2, 2}, {m0, b2, 3}, {m1, b2, 3}, {b2, a1, 0}, {m0, m1, 0}, {lone, b2, 3},
	} {
		if got := g.CountNew(c.base, c.tip); got != c.want {
			t.Errorf("CountNew(%s, %s) = %d, want %d", c.base[:7], c.tip[:7], got, c.want)
		}
	}
}
