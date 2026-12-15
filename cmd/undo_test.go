package cmd

import (
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"
)

// Amending a merge commit leaves a two-parent commit. Undo must restore the
// merge as it was before the amend, not drop the whole merge.
func TestUndoAmendedMergeRestoresTheMerge(t *testing.T) {
	work, _ := newOriginRepo(t)
	gitT(t, work, "checkout", "--quiet", "-b", "side")
	commitFile(t, work, "side.txt")
	gitT(t, work, "checkout", "--quiet", "main")
	commitFile(t, work, "m1.txt")
	gitT(t, work, "merge", "--quiet", "--no-ff", "-m", "merge side", "side")
	merge := gitT(t, work, "rev-parse", "HEAD")
	gitT(t, work, "commit", "--quiet", "--amend", "-m", "merge side (amended)")

	withInput(t, "y\n")
	if err := runGx(t, work, "undo"); err != nil {
		t.Fatal(err)
	}
	if got := gitT(t, work, "rev-parse", "HEAD"); got != merge {
		t.Fatalf("HEAD = %s, want the original merge %s", got, merge)
	}
}

// Two branches pointing at the same commit: a redo on the other branch would
// have reset it to the first branch's commit.
func TestRedoRefusesADifferentBranch(t *testing.T) {
	work, _ := newOriginRepo(t)
	commitFile(t, work, "c2.txt")
	withInput(t, "y\n")
	if err := runGx(t, work, "undo"); err != nil {
		t.Fatal(err)
	}
	gitT(t, work, "stash", "--quiet")
	gitT(t, work, "checkout", "--quiet", "-b", "other")
	other := gitT(t, work, "rev-parse", "other")

	withInput(t, "y\n")
	if err := runGx(t, work, "redo"); err == nil {
		t.Fatal("redo on another branch succeeded")
	}
	if got := gitT(t, work, "rev-parse", "other"); got != other {
		t.Fatalf("redo moved other from %s to %s", other, got)
	}
}

// Without a recorded index, redo used to fall back to `git add -A`, staging
// files that were never staged.
func TestRedoWithoutIndexTreeRefuses(t *testing.T) {
	work, _ := newOriginRepo(t)
	os.WriteFile(filepath.Join(work, "staged.txt"), []byte("s\n"), 0o644)
	gitT(t, work, "add", "staged.txt")
	withInput(t, "y\n")
	if err := runGx(t, work, "undo"); err != nil {
		t.Fatal(err)
	}
	hist := filepath.Join(work, ".git", "gx", "undo_history.json")
	data, _ := os.ReadFile(hist)
	stripped := regexpIndexTree(string(data))
	if stripped == string(data) {
		t.Fatal("undo did not record the index tree")
	}
	os.WriteFile(hist, []byte(stripped), 0o644)
	os.WriteFile(filepath.Join(work, "untracked.txt"), []byte("u\n"), 0o644)

	withInput(t, "y\n")
	if err := runGx(t, work, "redo"); err == nil {
		t.Fatal("redo without a recorded index succeeded")
	}
	if got := gitT(t, work, "status", "--porcelain"); got != "?? staged.txt\n?? untracked.txt" {
		t.Fatalf("status = %q", got)
	}
}

func regexpIndexTree(s string) string {
	var out []string
	for _, line := range strings.Split(s, "\n") {
		if !strings.Contains(line, `"index_tree"`) {
			out = append(out, line)
		}
	}
	return strings.Join(out, "\n")
}

// A conflicted `git stash pop` leaves unmerged entries without MERGE_HEAD.
// They are not staged files: unstaging them would discard the conflict.
func TestUndoRefusesUnmergedIndex(t *testing.T) {
	work, _ := newOriginRepo(t)
	f := filepath.Join(work, "README.md")
	os.WriteFile(f, []byte("stashed\n"), 0o644)
	gitT(t, work, "stash", "--quiet")
	os.WriteFile(f, []byte("committed\n"), 0o644)
	gitT(t, work, "commit", "--quiet", "-am", "change readme")
	c := exec.Command("git", "stash", "pop")
	c.Dir = work
	if err := c.Run(); err == nil {
		t.Fatal("stash pop did not conflict")
	}
	before := gitT(t, work, "ls-files", "--unmerged")

	withInput(t, "y\n")
	if err := runGx(t, work, "undo"); err == nil {
		t.Fatal("undo of an unmerged index succeeded")
	}
	if got := gitT(t, work, "ls-files", "--unmerged"); got != before {
		t.Fatalf("conflict entries changed:\n%s", got)
	}
}

// Before the first commit there is no HEAD to reset to.
func TestUndoAndRedoStagedFilesInUnbornRepo(t *testing.T) {
	work := t.TempDir()
	gitT(t, work, "init", "--quiet", "-b", "main")
	os.WriteFile(filepath.Join(work, "a.txt"), []byte("a\n"), 0o644)
	gitT(t, work, "add", "a.txt")
	withInput(t, "y\n")
	if err := runGx(t, work, "undo"); err != nil {
		t.Fatal(err)
	}
	if got := gitT(t, work, "status", "--porcelain"); got != "?? a.txt" {
		t.Fatalf("after undo: %q", got)
	}
	withInput(t, "y\n")
	if err := runGx(t, work, "redo"); err != nil {
		t.Fatal(err)
	}
	if got := gitT(t, work, "status", "--porcelain"); got != "A  a.txt" {
		t.Fatalf("after redo: %q", got)
	}
}
