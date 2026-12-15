package git

import (
	"strings"
	"testing"
)

func TestReflogMarkTellsWhetherABranchIsStillTheSame(t *testing.T) {
	dir := setupTestRepo(t)
	chdir(t, dir)
	gitIn(t, dir, "checkout", "-q", "-b", "B")
	b1 := commitFile(t, dir, "b1.txt", "b1\n")
	before := Reflog("B")
	mark := ReflogMark(before)
	if len(before) != 2 || before[1].SHA != b1 || !strings.HasPrefix(before[0].Message, "branch: Created from") {
		t.Fatalf("reflog = %+v", before)
	}

	// Later moves, and a rename to another name and back, keep the start.
	commitFile(t, dir, "b2.txt", "b2\n")
	gitIn(t, dir, "reset", "-q", "--hard", "HEAD~1")
	gitIn(t, dir, "branch", "-m", "B", "X")
	gitIn(t, dir, "branch", "-m", "X", "B")
	if n := ReflogContinues(Reflog("B"), mark); n != 2 {
		t.Fatalf("after moves and renames: %d entries match, want 2", n)
	}

	// Another branch renamed to the name, on the same commit.
	gitIn(t, dir, "branch", "other", "B")
	gitIn(t, dir, "checkout", "-q", "--detach")
	gitIn(t, dir, "branch", "-M", "other", "B")
	if n := ReflogContinues(Reflog("B"), mark); n != 0 {
		t.Fatalf("after another branch took the name: %d entries match", n)
	}

	// Deleted and made again on the same commit.
	mark = ReflogMark(Reflog("B"))
	gitIn(t, dir, "branch", "-q", "-D", "B")
	if log := Reflog("B"); log != nil || ReflogMark(log) != "" {
		t.Fatalf("a deleted branch has reflog %+v", log)
	}
	gitIn(t, dir, "branch", "B", "HEAD")
	if n := ReflogContinues(Reflog("B"), mark); n != 0 {
		t.Fatalf("after the branch was made again: %d entries match", n)
	}

	// Expired entries leave nothing to compare with.
	mark = ReflogMark(Reflog("B"))
	gitIn(t, dir, "reflog", "expire", "--expire=now", "--all")
	if n := ReflogContinues(Reflog("B"), mark); n != 0 {
		t.Fatalf("after the reflog expired: %d entries match", n)
	}
	for _, bad := range []string{"", "x", "0:", "-1:ab", "2", "999:ab"} {
		if n := ReflogContinues(before, bad); n != 0 {
			t.Fatalf("mark %q matches %d entries", bad, n)
		}
	}
}

func TestFinishedRebase(t *testing.T) {
	const onto = "0123456789012345678901234567890123456789"
	for msg, want := range map[string]bool{
		"rebase (finish): refs/heads/B onto " + onto:        true,
		"rebase finished: refs/heads/B onto " + onto:        true,
		"rebase -i (finish): refs/heads/B onto " + onto:     true,
		"pull --rebase (finish): refs/heads/B onto " + onto: true,
		"rebase (finish): refs/heads/xB onto " + onto:       false,
		"rebase (finish): refs/heads/B onto 999":            false,
		"reset: moving to " + onto:                          false,
		"commit: refs/heads/B onto " + onto:                 false,
	} {
		if got := (ReflogEntry{Message: msg}).FinishedRebase("B", onto); got != want {
			t.Errorf("%q: %v, want %v", msg, got, want)
		}
	}
}
