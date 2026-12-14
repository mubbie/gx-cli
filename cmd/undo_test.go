package cmd

import (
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
