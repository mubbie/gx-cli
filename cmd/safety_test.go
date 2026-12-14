package cmd

import (
	"encoding/json"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"

	"github.com/mubbie/gx-cli/internal/ui"
)

// newOriginRepo creates a bare origin and a clone with one commit on main.
func newOriginRepo(t *testing.T) (work, origin string) {
	t.Helper()
	base := t.TempDir()
	origin = filepath.Join(base, "origin.git")
	work = filepath.Join(base, "work")
	gitT(t, base, "init", "--quiet", "--bare", "-b", "main", origin)
	gitT(t, base, "clone", "--quiet", origin, work)
	gitT(t, work, "config", "user.name", "Test User")
	gitT(t, work, "config", "user.email", "test@example.com")
	gitT(t, work, "checkout", "--quiet", "-b", "main")
	commitFile(t, work, "README.md")
	gitT(t, work, "push", "--quiet", "-u", "origin", "main")
	return work, origin
}

func writeStack(t *testing.T, dir string, rel map[string]string) {
	t.Helper()
	branches := map[string]any{}
	for child, parent := range rel {
		branches[child] = map[string]any{"parent": parent, "parent_head": gitT(t, dir, "rev-parse", parent)}
	}
	data, _ := json.Marshal(map[string]any{"branches": branches, "metadata": map[string]any{"main_branch": "main"}})
	os.MkdirAll(filepath.Join(dir, ".git", "gx"), 0o755)
	if err := os.WriteFile(filepath.Join(dir, ".git", "gx", "stack.json"), data, 0o644); err != nil {
		t.Fatal(err)
	}
}

func subjects(t *testing.T, dir, rng string) string {
	t.Helper()
	return strings.ReplaceAll(gitT(t, dir, "log", "--format=%s", rng), "\n", ",")
}

func withInput(t *testing.T, s string) {
	t.Helper()
	ui.SetInput(strings.NewReader(s))
	t.Cleanup(func() { ui.SetInput(strings.NewReader("")) })
}

// With siblings (B and C both stacked on A), each branch must be rebased onto
// its own parent. The --onto fallback used to rebase C onto B, so C picked up
// (and force-pushed) B's commits.
func TestSyncRebasesSiblingsOntoTheirOwnParent(t *testing.T) {
	work, origin := newOriginRepo(t)
	gitT(t, work, "checkout", "--quiet", "-b", "A")
	commitFile(t, work, "a.txt")
	gitT(t, work, "checkout", "--quiet", "-b", "B")
	commitFile(t, work, "b.txt")
	gitT(t, work, "checkout", "--quiet", "-b", "C", "A")
	commitFile(t, work, "c.txt")
	writeStack(t, work, map[string]string{"A": "main", "B": "A", "C": "A"})
	gitT(t, work, "push", "--quiet", "origin", "A", "B", "C")
	gitT(t, work, "checkout", "--quiet", "main")
	commitFile(t, work, "m2.txt")
	gitT(t, work, "push", "--quiet", "origin", "main")
	gitT(t, work, "checkout", "--quiet", "A")

	if err := runGx(t, work, "sync", "--no-fetch"); err != nil {
		t.Fatal(err)
	}
	if got := subjects(t, work, "main..C"); got != "add c.txt,add a.txt" {
		t.Fatalf("C should hold only its own and A's commits, got %q", got)
	}
	if got := subjects(t, work, "main..B"); got != "add b.txt,add a.txt" {
		t.Fatalf("B = %q", got)
	}
	if gitT(t, origin, "rev-parse", "C") != gitT(t, work, "rev-parse", "C") {
		t.Fatal("C was not pushed")
	}
	data, _ := os.ReadFile(filepath.Join(work, ".git", "gx", "stack.json"))
	var cfg struct {
		Branches map[string]struct {
			ParentHead string `json:"parent_head"`
		} `json:"branches"`
	}
	json.Unmarshal(data, &cfg)
	if cfg.Branches["C"].ParentHead != gitT(t, work, "rev-parse", "A") {
		t.Fatal("C's parent_head should be A's new head")
	}
}

// Sync must refuse a stack whose root branch was deleted instead of trying
// to rebase onto a name that no longer exists.
func TestSyncRefusesMissingRoot(t *testing.T) {
	work, _ := newOriginRepo(t)
	gitT(t, work, "checkout", "--quiet", "-b", "A")
	commitFile(t, work, "a.txt")
	gitT(t, work, "checkout", "--quiet", "-b", "B")
	commitFile(t, work, "b.txt")
	writeStack(t, work, map[string]string{"B": "A"})
	gitT(t, work, "branch", "--quiet", "-D", "A")
	before := gitT(t, work, "rev-parse", "B")
	if err := runGx(t, work, "sync", "--no-fetch"); err == nil {
		t.Fatal("expected an error for the missing root")
	}
	if gitT(t, work, "rev-parse", "B") != before {
		t.Fatal("B was modified")
	}
}

// A stacked parent deleted outside gx, whose name matches a directory, must
// not make `gx down` run `git checkout <path>` and discard local edits.
func TestDownNeverChecksOutAPath(t *testing.T) {
	work, _ := newOriginRepo(t)
	os.MkdirAll(filepath.Join(work, "docs"), 0o755)
	commitFile(t, work, "docs/guide.md")
	gitT(t, work, "checkout", "--quiet", "-b", "docs")
	gitT(t, work, "checkout", "--quiet", "-b", "feature")
	writeStack(t, work, map[string]string{"docs": "main", "feature": "docs"})
	gitT(t, work, "branch", "--quiet", "-D", "docs")
	guide := filepath.Join(work, "docs", "guide.md")
	os.WriteFile(guide, []byte("unsaved work\n"), 0o644)

	runGx(t, work, "down")
	if data, _ := os.ReadFile(guide); string(data) != "unsaved work\n" {
		t.Fatalf("uncommitted changes were discarded: %q", data)
	}
}

// Undo used to scan HEAD's reflog and act on the first commit/amend entry,
// even one made on another branch: after `commit --amend` on main and
// `checkout feat`, it reset feat to main's pre-amend commit.
func TestUndoAfterCheckoutOnlyTouchesCurrentBranch(t *testing.T) {
	work, _ := newOriginRepo(t)
	gitT(t, work, "checkout", "--quiet", "-b", "feat")
	commitFile(t, work, "feat.txt")
	gitT(t, work, "checkout", "--quiet", "main")
	commitFile(t, work, "two.txt")
	gitT(t, work, "commit", "--quiet", "--amend", "-m", "two amended")
	gitT(t, work, "checkout", "--quiet", "feat")

	withInput(t, "y\n")
	if err := runGx(t, work, "undo"); err != nil {
		t.Fatal(err)
	}
	if got := subjects(t, work, "feat"); got != "add README.md" {
		t.Fatalf("feat should only lose its own last commit, got %q", got)
	}
	if got := gitT(t, work, "status", "--porcelain"); got != "A  feat.txt" {
		t.Fatalf("status = %q", got)
	}
	if got := subjects(t, work, "main"); got != "two amended,add README.md" {
		t.Fatalf("main changed: %q", got)
	}
}

func TestUndoAmendRestoresPreAmendCommit(t *testing.T) {
	work, _ := newOriginRepo(t)
	commitFile(t, work, "two.txt")
	gitT(t, work, "commit", "--quiet", "--amend", "-m", "two amended")
	withInput(t, "y\n")
	if err := runGx(t, work, "undo"); err != nil {
		t.Fatal(err)
	}
	if got := subjects(t, work, "HEAD"); got != "add two.txt,add README.md" {
		t.Fatalf("HEAD = %q", got)
	}
}

// Undoing a merge commit used `git reset --hard`, which discarded unrelated
// uncommitted edits in the working tree.
func TestUndoMergeCommitKeepsUncommittedWork(t *testing.T) {
	work, _ := newOriginRepo(t)
	gitT(t, work, "checkout", "--quiet", "-b", "side")
	commitFile(t, work, "side.txt")
	gitT(t, work, "checkout", "--quiet", "main")
	commitFile(t, work, "m1.txt")
	gitT(t, work, "merge", "--quiet", "--no-ff", "-m", "merge side", "side")
	readme := filepath.Join(work, "README.md")
	os.WriteFile(readme, []byte("local edit\n"), 0o644)

	withInput(t, "y\n")
	runGx(t, work, "undo")
	if data, _ := os.ReadFile(readme); string(data) != "local edit\n" {
		t.Fatalf("uncommitted edit lost: %q", data)
	}
	if got := subjects(t, work, "-1"); got != "add m1.txt" {
		t.Fatalf("merge not undone, HEAD = %q", got)
	}
}

// Redo used `git reset --hard` (losing edits made after the undo) and, for
// staged files, `git add -A` (staging untracked files that were never staged).
func TestRedoIsNonDestructive(t *testing.T) {
	work, _ := newOriginRepo(t)
	commitFile(t, work, "c2.txt")
	withInput(t, "y\n")
	if err := runGx(t, work, "undo"); err != nil {
		t.Fatal(err)
	}
	os.WriteFile(filepath.Join(work, "README.md"), []byte("edited after undo\n"), 0o644)
	withInput(t, "y\n")
	if err := runGx(t, work, "redo"); err != nil {
		t.Fatal(err)
	}
	if got := subjects(t, work, "-1"); got != "add c2.txt" {
		t.Fatalf("commit not restored: %q", got)
	}
	if data, _ := os.ReadFile(filepath.Join(work, "README.md")); string(data) != "edited after undo\n" {
		t.Fatalf("redo discarded an edit: %q", data)
	}

	gitT(t, work, "checkout", "--quiet", "--", "README.md")
	os.WriteFile(filepath.Join(work, "staged.txt"), []byte("s\n"), 0o644)
	os.WriteFile(filepath.Join(work, "untracked.txt"), []byte("u\n"), 0o644)
	gitT(t, work, "add", "staged.txt")
	withInput(t, "y\n")
	runGx(t, work, "undo")
	withInput(t, "y\n")
	runGx(t, work, "redo")
	if got := gitT(t, work, "status", "--porcelain"); got != "A  staged.txt\n?? untracked.txt" {
		t.Fatalf("index not restored exactly: %q", got)
	}
}

func TestRetargetRefusesOwnDescendant(t *testing.T) {
	work, _ := newOriginRepo(t)
	gitT(t, work, "checkout", "--quiet", "-b", "A")
	commitFile(t, work, "a.txt")
	gitT(t, work, "checkout", "--quiet", "-b", "B")
	commitFile(t, work, "b.txt")
	writeStack(t, work, map[string]string{"A": "main", "B": "A"})
	before := gitT(t, work, "rev-parse", "A")
	withInput(t, "y\n")
	runGx(t, work, "retarget", "A", "B")
	if gitT(t, work, "rev-parse", "A") != before {
		t.Fatal("A was rebased onto its own child")
	}
	data, _ := os.ReadFile(filepath.Join(work, ".git", "gx", "stack.json"))
	if strings.Contains(string(data), `"A":{"parent":"B"`) || strings.Contains(string(data), `"parent": "B"`) {
		t.Fatalf("cycle recorded: %s", data)
	}
}

// When the local delete fails (branch checked out in another worktree), nuke
// must keep the remote branch rather than leave no copy it manages.
func TestNukeKeepsRemoteWhenLocalDeleteFails(t *testing.T) {
	work, origin := newOriginRepo(t)
	gitT(t, work, "branch", "wip")
	gitT(t, work, "push", "--quiet", "origin", "wip")
	wt := filepath.Join(t.TempDir(), "wt")
	gitT(t, work, "worktree", "add", "--quiet", wt, "wip")
	runGx(t, work, "nuke", "wip", "--yes")
	if out := gitT(t, origin, "branch", "--list", "wip"); out == "" {
		t.Fatal("remote branch deleted although the local branch still exists")
	}
}

// `git push origin --delete v1.0` deletes refs/tags/v1.0 on the remote when
// the remote branch is already gone, so gx nuke deleted a release tag.
func TestNukeNeverDeletesARemoteTag(t *testing.T) {
	work, origin := newOriginRepo(t)
	gitT(t, work, "checkout", "--quiet", "-b", "v1.0")
	commitFile(t, work, "c1.txt")
	gitT(t, work, "push", "--quiet", "origin", "refs/heads/v1.0:refs/heads/v1.0")
	gitT(t, work, "tag", "v1.0", "refs/heads/main")
	gitT(t, work, "push", "--quiet", "origin", "refs/tags/v1.0")
	gitT(t, origin, "update-ref", "-d", "refs/heads/v1.0")
	gitT(t, work, "checkout", "--quiet", "main")

	withInput(t, "y\n")
	if err := runGx(t, work, "nuke", "v1.0"); err != nil {
		t.Fatal(err)
	}
	gitT(t, origin, "rev-parse", "--verify", "refs/tags/v1.0")
	if out, err := exec.Command("git", "-C", work, "rev-parse", "--verify", "-q", "refs/heads/v1.0").Output(); err == nil {
		t.Fatalf("local branch v1.0 still exists: %s", out)
	}
}
