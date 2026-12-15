package cmd

import (
	"encoding/json"
	"errors"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"

	"github.com/mubbie/gx-cli/internal/ui"
	"github.com/spf13/pflag"
)

func gitT(t *testing.T, dir string, args ...string) string {
	t.Helper()
	c := exec.Command("git", args...)
	c.Dir = dir
	// The caller's editor (GIT_EDITOR overrides core.editor) must not run,
	// e.g. for rebase --continue.
	c.Env = append(os.Environ(), "GIT_EDITOR=true")
	out, err := c.CombinedOutput()
	if err != nil {
		t.Fatalf("git %v: %s\n%s", args, err, out)
	}
	return strings.TrimSpace(string(out))
}

func commitFile(t *testing.T, dir, name string) {
	t.Helper()
	if err := os.WriteFile(filepath.Join(dir, name), []byte(name+"\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	gitT(t, dir, "add", name)
	gitT(t, dir, "commit", "--quiet", "-m", "add "+name)
}

func runGx(t *testing.T, dir string, args ...string) error {
	t.Helper()
	orig, _ := os.Getwd()
	if err := os.Chdir(dir); err != nil {
		t.Fatal(err)
	}
	defer os.Chdir(orig)
	resetFlags()
	ui.ResetErrorPrinted()
	rootCmd.SetArgs(args)
	err := rootCmd.Execute()
	if err == nil && ui.ErrorPrinted() {
		// The binary exits 1 in this case (see Execute).
		err = errors.New("gx " + strings.Join(args, " ") + " reported an error")
	}
	return err
}

// resetFlags restores every flag to its default. Cobra keeps parsed flag
// values on the command objects, so without this one in-process run would
// leak flags (like --no-fetch) into the next.
func resetFlags() {
	for _, c := range rootCmd.Commands() {
		c.Flags().VisitAll(func(f *pflag.Flag) {
			if sv, ok := f.Value.(pflag.SliceValue); ok {
				sv.Replace(nil)
			} else {
				f.Value.Set(f.DefValue)
			}
			f.Changed = false
		})
	}
}

// Regression for issue #4: syncing onto a root branch that is behind origin
// must not silently "succeed" against the stale local ref.
func TestSyncAbortsWhenRootIsBehindOrigin(t *testing.T) {
	base := t.TempDir()
	seed := filepath.Join(base, "seed")
	gitT(t, base, "init", "--quiet", "-b", "main", seed)
	gitT(t, seed, "config", "user.name", "Test User")
	gitT(t, seed, "config", "user.email", "test@example.com")
	commitFile(t, seed, "README.md")
	bare := filepath.Join(base, "origin.git")
	gitT(t, base, "clone", "--quiet", "--bare", seed, bare)

	local := filepath.Join(base, "local")
	other := filepath.Join(base, "other")
	for _, d := range []string{local, other} {
		gitT(t, base, "clone", "--quiet", bare, d)
		gitT(t, d, "config", "user.name", "Test User")
		gitT(t, d, "config", "user.email", "test@example.com")
	}

	// Stack feature/b on main locally.
	gitT(t, local, "checkout", "--quiet", "-b", "feature/b")
	commitFile(t, local, "b.txt")
	mainHead := gitT(t, local, "rev-parse", "main")
	cfg := map[string]any{
		"branches": map[string]any{
			"feature/b": map[string]any{"parent": "main", "parent_head": mainHead},
		},
		"metadata": map[string]any{"main_branch": "main"},
	}
	data, _ := json.Marshal(cfg)
	os.MkdirAll(filepath.Join(local, ".git", "gx"), 0o755)
	if err := os.WriteFile(filepath.Join(local, ".git", "gx", "stack.json"), data, 0o644); err != nil {
		t.Fatal(err)
	}

	// A parent PR lands on origin/main; the local clone has not fetched it.
	commitFile(t, other, "merged.txt")
	gitT(t, other, "push", "--quiet", "origin", "main")

	before := gitT(t, local, "rev-parse", "feature/b")
	if err := runGx(t, local, "sync"); err == nil || !strings.Contains(err.Error(), "behind") {
		t.Fatalf("expected stale root error, got %v", err)
	}
	if after := gitT(t, local, "rev-parse", "feature/b"); after != before {
		t.Fatalf("sync rebased feature/b onto stale main (%s -> %s)", before, after)
	}
	if _, err := exec.Command("git", "-C", local, "ls-remote", "--exit-code", "origin", "feature/b").Output(); err == nil {
		t.Fatal("sync pushed feature/b despite stale root")
	}

	// After updating main, sync picks up the merged commit.
	gitT(t, local, "fetch", "--quiet", "origin", "main:main")
	if err := runGx(t, local, "sync"); err != nil {
		t.Fatal(err)
	}
	gitT(t, local, "merge-base", "--is-ancestor", "origin/main", "feature/b")
	if cur := gitT(t, local, "rev-parse", "--abbrev-ref", "HEAD"); cur != "feature/b" {
		t.Fatalf("expected to return to feature/b, on %s", cur)
	}
}

// gx sync with explicit branches that have no stack metadata used to sort
// them by name, so "main" came last: main was rebased onto feature-b and
// force-pushed. The branches now keep the order given, and a trunk is never
// rebased.
func TestSyncExplicitBranchesNeverRebaseTheTrunk(t *testing.T) {
	work, origin := newOriginRepo(t)
	gitT(t, work, "checkout", "--quiet", "-b", "feature-a")
	commitFile(t, work, "fa.txt")
	gitT(t, work, "checkout", "--quiet", "-b", "feature-b")
	commitFile(t, work, "fb.txt")
	gitT(t, work, "push", "--quiet", "origin", "feature-a", "feature-b")
	gitT(t, work, "checkout", "--quiet", "main")
	commitFile(t, work, "m2.txt")
	gitT(t, work, "push", "--quiet", "origin", "main")
	mainBefore := gitT(t, work, "rev-parse", "main")

	for _, args := range [][]string{
		{"sync", "--no-fetch", "main", "feature-a", "feature-b"},
		{"sync", "--no-fetch", "feature-a", "main", "feature-b"},
	} {
		if err := runGx(t, work, args...); err != nil {
			t.Fatalf("gx %v: %v", args, err)
		}
		if got := gitT(t, work, "rev-parse", "main"); got != mainBefore {
			t.Fatalf("gx %v moved main", args)
		}
		if got := gitT(t, origin, "rev-parse", "main"); got != mainBefore {
			t.Fatalf("gx %v pushed main", args)
		}
		if got := subjects(t, work, "main..feature-b"); got != "add fb.txt,add fa.txt" {
			t.Fatalf("feature-b = %q", got)
		}
	}

	// Metadata that records main under a feature branch is refused too.
	writeStack(t, work, map[string]string{"main": "feature-a"})
	err := runGx(t, work, "sync", "--no-fetch")
	if err == nil || !strings.Contains(err.Error(), "trunk") {
		t.Fatalf("expected the trunk to be refused, got %v", err)
	}
	if got := gitT(t, work, "rev-parse", "main"); got != mainBefore {
		t.Fatal("sync moved main")
	}
}

// gx sync main B, with B stacked on A, rebased B straight onto main and
// dropped A's commits from it. A is now included.
func TestSyncExplicitBranchesIncludeASkippedParent(t *testing.T) {
	work, _ := newOriginRepo(t)
	gitT(t, work, "checkout", "--quiet", "-b", "A")
	commitFile(t, work, "a.txt")
	gitT(t, work, "checkout", "--quiet", "-b", "B")
	commitFile(t, work, "b.txt")
	writeStack(t, work, map[string]string{"A": "main", "B": "A"})
	gitT(t, work, "push", "--quiet", "origin", "A", "B")
	gitT(t, work, "checkout", "--quiet", "main")
	commitFile(t, work, "m2.txt")
	gitT(t, work, "push", "--quiet", "origin", "main")

	if err := runGx(t, work, "sync", "--no-fetch", "main", "B"); err != nil {
		t.Fatal(err)
	}
	if got := subjects(t, work, "main..B"); got != "add b.txt,add a.txt" {
		t.Fatalf("B = %q", got)
	}
	err := runGx(t, work, "sync", "--no-fetch", "B", "A")
	if err == nil || !strings.Contains(err.Error(), "B is listed first, but it is stacked on A") {
		t.Fatalf("expected gx sync B A to be refused as B is stacked on A, got %v", err)
	}
}

// --update-refs only moves branches whose tips it replays. A middle branch
// with no commits of its own stayed behind, and a child that had merged its
// parent got its own commit moved into the parent. Both now use --onto.
func TestSyncFallsBackToOntoForEmptyBranchesAndMerges(t *testing.T) {
	work, _ := newOriginRepo(t)
	gitT(t, work, "checkout", "--quiet", "-b", "A")
	gitT(t, work, "checkout", "--quiet", "-b", "B")
	commitFile(t, work, "b.txt")
	writeStack(t, work, map[string]string{"A": "main", "B": "A"})
	gitT(t, work, "push", "--quiet", "origin", "A", "B")
	gitT(t, work, "checkout", "--quiet", "main")
	commitFile(t, work, "m2.txt")
	gitT(t, work, "push", "--quiet", "origin", "main")
	gitT(t, work, "checkout", "--quiet", "B")
	if err := runGx(t, work, "sync", "--no-fetch"); err != nil {
		t.Fatal(err)
	}
	if gitT(t, work, "rev-parse", "A") != gitT(t, work, "rev-parse", "main") {
		t.Fatal("A was left behind")
	}

	gitT(t, work, "checkout", "--quiet", "A")
	commitFile(t, work, "a2.txt")
	gitT(t, work, "checkout", "--quiet", "B")
	gitT(t, work, "merge", "--quiet", "--no-ff", "-m", "merge A into B", "A")
	commitFile(t, work, "b2.txt")
	writeStack(t, work, map[string]string{"A": "main", "B": "A"})
	gitT(t, work, "push", "--quiet", "--force", "origin", "A", "B")
	gitT(t, work, "checkout", "--quiet", "main")
	commitFile(t, work, "m3.txt")
	gitT(t, work, "push", "--quiet", "origin", "main")
	gitT(t, work, "checkout", "--quiet", "B")
	if err := runGx(t, work, "sync", "--no-fetch"); err != nil {
		t.Fatal(err)
	}
	if got := subjects(t, work, "main..A"); got != "add a2.txt" {
		t.Fatalf("A = %q", got)
	}
	if got := subjects(t, work, "A..B"); got != "add b2.txt,add b.txt" {
		t.Fatalf("B = %q", got)
	}
}

// gx sync --continue never checked the root: after main was amended while
// the sync was paused, it carried on and pushed branches that no longer sat
// on main.
func TestSyncContinueRefusesWhenTheRootMoved(t *testing.T) {
	work, _ := newOriginRepo(t)
	gitT(t, work, "checkout", "--quiet", "-b", "A")
	if err := os.WriteFile(filepath.Join(work, "cf.txt"), []byte("from A\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	gitT(t, work, "add", "cf.txt")
	gitT(t, work, "commit", "--quiet", "-m", "a1")
	gitT(t, work, "checkout", "--quiet", "-b", "B")
	commitFile(t, work, "b.txt")
	writeStack(t, work, map[string]string{"A": "main", "B": "A"})
	gitT(t, work, "push", "--quiet", "origin", "A", "B")
	gitT(t, work, "checkout", "--quiet", "main")
	if err := os.WriteFile(filepath.Join(work, "cf.txt"), []byte("from main\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	gitT(t, work, "add", "cf.txt")
	gitT(t, work, "commit", "--quiet", "-m", "m2")
	gitT(t, work, "push", "--quiet", "origin", "main")
	gitT(t, work, "checkout", "--quiet", "A")

	if err := runGx(t, work, "sync", "--no-fetch"); err == nil {
		t.Fatal("expected a conflict")
	}
	if err := os.WriteFile(filepath.Join(work, "cf.txt"), []byte("resolved\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	gitT(t, work, "add", "cf.txt")
	gitT(t, work, "rebase", "--continue")
	gitT(t, work, "checkout", "--quiet", "main")
	gitT(t, work, "commit", "--quiet", "--amend", "--allow-empty", "-m", "m2 amended")
	gitT(t, work, "checkout", "--quiet", "A")

	err := runGx(t, work, "sync", "--continue")
	if err == nil || !strings.Contains(err.Error(), "main changed since the sync stopped") {
		t.Fatalf("expected the moved root to be refused, got %v", err)
	}
}

// Only siblings within the chain being synced rule out --update-refs; another
// stack on the trunk used to force --onto too.
func TestIsLinearChainLooksOnlyAtTheChain(t *testing.T) {
	linear := &syncState{Chain: []string{"main", "A", "B"}, Parents: []string{"", "main", "A"}}
	if !isLinearChain(linear) {
		t.Fatal("main -> A -> B is linear")
	}
	siblings := &syncState{Chain: []string{"main", "A", "B", "C"}, Parents: []string{"", "main", "A", "A"}}
	if isLinearChain(siblings) {
		t.Fatal("B and C are siblings")
	}
}

// A failed sync put every rewritten branch back to its pre-sync commit, even
// one the user had changed since (a resolved conflict plus a new commit), and
// that work was lost. Only branches still where this run left them move back.
func TestRestoreOldHeadsKeepsWorkMadeAfterTheSyncStarted(t *testing.T) {
	work := t.TempDir()
	gitT(t, work, "init", "--quiet", "-b", "main")
	gitT(t, work, "config", "user.name", "Test User")
	gitT(t, work, "config", "user.email", "test@example.com")
	commitFile(t, work, "base.txt")
	gitT(t, work, "checkout", "--quiet", "-b", "A")
	commitFile(t, work, "a.txt")
	gitT(t, work, "checkout", "--quiet", "-b", "B")
	commitFile(t, work, "b.txt")
	oldA, oldB := gitT(t, work, "rev-parse", "A"), gitT(t, work, "rev-parse", "B")
	commitFile(t, work, "b2.txt") // as if this run of sync had rewritten B
	gitT(t, work, "checkout", "--quiet", "A")
	commitFile(t, work, "a2.txt") // the user's own work on A
	newA := gitT(t, work, "rev-parse", "A")
	gitT(t, work, "checkout", "--quiet", "main")

	orig, _ := os.Getwd()
	if err := os.Chdir(work); err != nil {
		t.Fatal(err)
	}
	defer os.Chdir(orig)
	state := &syncState{
		Chain:    []string{"main", "A", "B"},
		Parents:  []string{"", "main", "A"},
		OldHeads: map[string]string{"main": gitT(t, work, "rev-parse", "main"), "A": oldA, "B": oldB},
	}
	state.noteRewritten("B")
	restored, kept, left := restoreOldHeads(state)
	if strings.Join(restored, ",") != "B" || strings.Join(kept, ",") != "A" || len(left) != 0 {
		t.Fatalf("restored=%v kept=%v left=%v, want [B] [A] []", restored, kept, left)
	}
	if got := gitT(t, work, "rev-parse", "A"); got != newA {
		t.Fatalf("A was moved to %s; the user's commit %s is gone", got, newA)
	}
	if got := gitT(t, work, "rev-parse", "B"); got != oldB {
		t.Fatalf("B = %s, want its pre-sync %s", got, oldB)
	}
}

func writeFileT(t *testing.T, dir, name, content string) {
	t.Helper()
	if err := os.WriteFile(filepath.Join(dir, name), []byte(content), 0o644); err != nil {
		t.Fatal(err)
	}
}

// A was pushed when the sync stopped on B. Amending A afterwards still
// passed --continue's checks, so it force-pushed B and C onto a commit that
// was never pushed and left origin/A behind.
func TestSyncContinueRefusesAPushedBranchThatChanged(t *testing.T) {
	work, origin := newOriginRepo(t)
	gitT(t, work, "checkout", "--quiet", "-b", "A")
	commitFile(t, work, "a.txt")
	gitT(t, work, "checkout", "--quiet", "-b", "B")
	writeFileT(t, work, "b.txt", "from B\n")
	gitT(t, work, "add", "b.txt")
	gitT(t, work, "commit", "--quiet", "-m", "b")
	gitT(t, work, "checkout", "--quiet", "-b", "C", "A")
	commitFile(t, work, "c.txt")
	writeStack(t, work, map[string]string{"A": "main", "B": "A", "C": "A"})
	gitT(t, work, "push", "--quiet", "origin", "A", "B", "C")
	gitT(t, work, "checkout", "--quiet", "main")
	writeFileT(t, work, "b.txt", "from main\n")
	gitT(t, work, "add", "b.txt")
	gitT(t, work, "commit", "--quiet", "-m", "m2")
	gitT(t, work, "push", "--quiet", "origin", "main")
	gitT(t, work, "checkout", "--quiet", "B")

	if err := runGx(t, work, "sync", "main", "A", "B", "C"); err == nil {
		t.Fatal("expected a conflict on B")
	}
	pushedA := gitT(t, origin, "rev-parse", "A")
	gitT(t, work, "rebase", "--abort")
	gitT(t, work, "checkout", "--quiet", "A")
	writeFileT(t, work, "b.txt", "from B\n")
	gitT(t, work, "add", "b.txt")
	gitT(t, work, "commit", "--quiet", "--amend", "-m", "a amended")
	remote := gitT(t, origin, "for-each-ref", "--format=%(refname) %(objectname)")

	err := runGx(t, work, "sync", "--continue")
	if err == nil || !strings.Contains(err.Error(), "A changed since the sync pushed it") || !strings.Contains(err.Error(), pushedA) {
		t.Fatalf("expected the amended A to be refused, got %v", err)
	}
	if got := gitT(t, origin, "for-each-ref", "--format=%(refname) %(objectname)"); got != remote {
		t.Fatalf("--continue changed the remote:\n%s\nwas\n%s", got, remote)
	}
}

// After an --update-refs sync stopped on A, finishing the rebase moves every
// branch. A commit added to A afterwards made --continue refuse B.
func TestSyncContinueAfterUpdateRefsTakesAFollowUpCommit(t *testing.T) {
	work, origin := newOriginRepo(t)
	gitT(t, work, "checkout", "--quiet", "-b", "A")
	writeFileT(t, work, "cf.txt", "from A\n")
	gitT(t, work, "add", "cf.txt")
	gitT(t, work, "commit", "--quiet", "-m", "a1")
	gitT(t, work, "checkout", "--quiet", "-b", "B")
	commitFile(t, work, "b.txt")
	writeStack(t, work, map[string]string{"A": "main", "B": "A"})
	gitT(t, work, "push", "--quiet", "origin", "A", "B")
	gitT(t, work, "checkout", "--quiet", "main")
	writeFileT(t, work, "cf.txt", "from main\n")
	gitT(t, work, "add", "cf.txt")
	gitT(t, work, "commit", "--quiet", "-m", "m2")
	gitT(t, work, "push", "--quiet", "origin", "main")
	gitT(t, work, "checkout", "--quiet", "B")

	if err := runGx(t, work, "sync", "--no-fetch"); err == nil {
		t.Fatal("expected a conflict on A")
	}
	writeFileT(t, work, "cf.txt", "resolved\n")
	gitT(t, work, "add", "cf.txt")
	gitT(t, work, "rebase", "--continue")
	gitT(t, work, "checkout", "--quiet", "A")
	commitFile(t, work, "follow-up.txt")

	if err := runGx(t, work, "sync", "--continue"); err != nil {
		t.Fatal(err)
	}
	if got := subjects(t, work, "main..B"); got != "add b.txt,add follow-up.txt,a1" {
		t.Fatalf("B = %q", got)
	}
	for _, b := range []string{"A", "B"} {
		if gitT(t, work, "rev-parse", b) != gitT(t, origin, "rev-parse", b) {
			t.Fatalf("%s was not pushed", b)
		}
	}
}

func TestSyncStateValidate(t *testing.T) {
	sha := func(c byte) string { return strings.Repeat(string(c), 40) }
	good := func() *syncState {
		return &syncState{
			Chain:      []string{"main", "A", "B"},
			Parents:    []string{"", "main", "A"},
			OldHeads:   map[string]string{"main": sha('1'), "A": sha('2'), "B": sha('3')},
			ForkPoints: map[string]string{"A": sha('1'), "B": sha('2')},
			OwnCommits: map[string]int{"A": 1, "B": 1},
			Leases:     map[string]string{"A": sha('2')},
			Pushed:     []string{"A"},
			Finished:   map[string]string{"A": sha('4')},
			Stopped:    "B",
		}
	}
	if err := good().validate(); err != nil {
		t.Fatalf("a good state was refused: %v", err)
	}
	for name, damage := range map[string]func(s *syncState){
		"empty fork point":   func(s *syncState) { s.ForkPoints["B"] = "" },
		"option fork point":  func(s *syncState) { s.ForkPoints["B"] = "--output=x" },
		"missing old head":   func(s *syncState) { delete(s.OldHeads, "A") },
		"short old head":     func(s *syncState) { s.OldHeads["A"] = "abc" },
		"unknown parent":     func(s *syncState) { s.Parents[2] = "ghost" },
		"later parent":       func(s *syncState) { s.Parents[1] = "B" },
		"root with parent":   func(s *syncState) { s.Parents[0] = "x" },
		"duplicate branch":   func(s *syncState) { s.Chain[2] = "A" },
		"missing count":      func(s *syncState) { delete(s.OwnCommits, "B") },
		"negative count":     func(s *syncState) { s.OwnCommits["B"] = -1 },
		"unknown stop":       func(s *syncState) { s.Stopped = "ghost" },
		"root stop":          func(s *syncState) { s.Stopped = "main" },
		"pushed without":     func(s *syncState) { s.Pushed = []string{"B"} },
		"lease for root":     func(s *syncState) { s.Leases["main"] = sha('1') },
		"empty lease":        func(s *syncState) { s.Leases["A"] = "" },
		"finished elsewhere": func(s *syncState) { s.Finished["ghost"] = sha('1') },
		"short chain":        func(s *syncState) { s.Chain, s.Parents = s.Chain[:1], s.Parents[:1] },
		"bad original":       func(s *syncState) { s.OriginalSHA = "HEAD" },
	} {
		s := good()
		damage(s)
		if err := s.validate(); err == nil {
			t.Errorf("%s: accepted", name)
		}
	}
}

// encoding/json reads a null as the zero value, so {"own_commits": {"C":
// null}} passed as a count of 0: --continue rebased, failed its check, put
// the branches back and deleted the saved state.
func TestDecodeSyncStateRefusesNullsAndMissingFields(t *testing.T) {
	sha := strings.Repeat("1", 40)
	good := func() map[string]any {
		return map[string]any{
			"chain":           []any{"main", "A"},
			"parents":         []any{"", "main"},
			"old_heads":       map[string]any{"main": sha, "A": sha},
			"fork_points":     map[string]any{"A": sha},
			"own_commits":     map[string]any{"A": 1},
			"leases":          map[string]any{},
			"original_branch": "A",
			"original_sha":    sha,
		}
	}
	data, _ := json.Marshal(good())
	if _, err := decodeSyncState(data); err != nil {
		t.Fatalf("a good state was refused: %v", err)
	}
	for name, damage := range map[string]func(m map[string]any){
		"null count":       func(m map[string]any) { m["own_commits"] = map[string]any{"A": nil} },
		"null counts":      func(m map[string]any) { m["own_commits"] = nil },
		"no counts":        func(m map[string]any) { delete(m, "own_commits") },
		"no leases":        func(m map[string]any) { delete(m, "leases") },
		"null original":    func(m map[string]any) { m["original_branch"] = nil },
		"null chain item":  func(m map[string]any) { m["chain"] = []any{"main", nil} },
		"null finished":    func(m map[string]any) { m["finished"] = nil },
		"null stop":        func(m map[string]any) { m["stopped_at"] = nil },
		"string count":     func(m map[string]any) { m["own_commits"] = map[string]any{"A": "1"} },
		"fractional count": func(m map[string]any) { m["own_commits"] = map[string]any{"A": 1.5} },
	} {
		m := good()
		damage(m)
		data, _ := json.Marshal(m)
		if _, err := decodeSyncState(data); err == nil {
			t.Errorf("%s: accepted", name)
		}
	}
	for _, raw := range []string{"null", "[]", `"state"`, "{"} {
		if _, err := decodeSyncState([]byte(raw)); err == nil {
			t.Errorf("%s: accepted", raw)
		}
	}
}

// encoding/json matches keys ignoring case: "STOPPED_AT" was read as
// stopped_at, and a later "OWN_COMMITS" with a null count slipped past the
// null check. Only the exact keys are read now; others are ignored, as in
// the Python version.
func TestDecodeSyncStateReadsOnlyExactKeys(t *testing.T) {
	sha := strings.Repeat("1", 40)
	data := []byte(`{"chain": ["main", "A"], "parents": ["", "main"],
		"old_heads": {"main": "` + sha + `", "A": "` + sha + `"}, "fork_points": {"A": "` + sha + `"},
		"own_commits": {"A": 1}, "leases": {}, "original_branch": "A", "original_sha": "` + sha + `",
		"STOPPED_AT": "ghost", "OWN_COMMITS": {"A": null}, "Finished": {"A": "` + sha + `"}}`)
	s, err := decodeSyncState(data)
	if err != nil {
		t.Fatal(err)
	}
	if s.Stopped != "" || s.OwnCommits["A"] != 1 || len(s.Finished) != 0 {
		t.Fatalf("read a mis-cased key: stopped %q, counts %v, finished %v", s.Stopped, s.OwnCommits, s.Finished)
	}
}

// A failed git rebase --abort is explained where it happens; the sync used
// to add "sync stopped: a branch did not end up where expected".
func TestSyncStoppedAddsNothingAfterAFailedAbort(t *testing.T) {
	if err := syncStopped(nil, &syncState{failed: true, abortFailed: true}); err != nil {
		t.Fatalf("got %v", err)
	}
}

// stopInBAfterPushingA builds main -> A (a1, a2) -> B (b1), where b1 edits
// the file a2 adds and conflicts with main, runs gx sync (it pushes A and
// stops in B), finishes B's rebase and drops a2 from A.
func stopInBAfterPushingA(t *testing.T) string {
	t.Helper()
	work, _ := newOriginRepo(t)
	write := func(name, content string) {
		if err := os.WriteFile(filepath.Join(work, name), []byte(content), 0o644); err != nil {
			t.Fatal(err)
		}
	}
	gitT(t, work, "checkout", "--quiet", "-b", "A")
	commitFile(t, work, "a1.txt")
	commitFile(t, work, "a2.txt")
	gitT(t, work, "checkout", "--quiet", "-b", "B")
	write("a2.txt", "a2.txt\nedited by b1\n")
	write("cf.txt", "from B\n")
	gitT(t, work, "add", "a2.txt", "cf.txt")
	gitT(t, work, "commit", "--quiet", "-m", "b1")
	writeStack(t, work, map[string]string{"A": "main", "B": "A"})
	gitT(t, work, "push", "--quiet", "origin", "A", "B")
	gitT(t, work, "checkout", "--quiet", "main")
	write("cf.txt", "from main\n")
	gitT(t, work, "add", "cf.txt")
	gitT(t, work, "commit", "--quiet", "-m", "m2")
	gitT(t, work, "push", "--quiet", "origin", "main")
	gitT(t, work, "checkout", "--quiet", "B")
	if err := runGx(t, work, "sync", "--no-fetch"); err == nil {
		t.Fatal("expected a conflict in B")
	}
	write("cf.txt", "resolved\n")
	gitT(t, work, "add", "cf.txt")
	gitT(t, work, "rebase", "--continue")
	gitT(t, work, "checkout", "--quiet", "A")
	gitT(t, work, "reset", "--quiet", "--hard", "HEAD~1")
	return work
}

// After a second stop in B, which saved only A's new tip, an aborted rebase
// and a third gx sync put a2, dropped from A, back into B and force-pushed
// it.
func TestSyncAgainAfterTwoStopsKeepsADroppedParentCommit(t *testing.T) {
	work := stopInBAfterPushingA(t)
	pushedB := gitT(t, work, "ls-remote", "origin", "refs/heads/B")
	for range 2 {
		if err := runGx(t, work, "sync", "--no-fetch"); err == nil {
			t.Fatalf("expected B to conflict again; B is %s", subjects(t, work, "main..B"))
		}
		if got := gitT(t, work, "diff", "--name-only", "--diff-filter=U"); got != "a2.txt" {
			t.Fatalf("conflicts in %q", got)
		}
		gitT(t, work, "rebase", "--abort")
	}
	if got := gitT(t, work, "ls-remote", "origin", "refs/heads/B"); got != pushedB {
		t.Fatalf("B was pushed: %s", got)
	}
}

// A fresh gx sync deleted the stopped sync's state before it started, then
// failed with "Nothing was changed.": --continue was gone, and the next sync
// pushed a2 again.
func TestSyncThatChangesNothingKeepsAStoppedSync(t *testing.T) {
	work := stopInBAfterPushingA(t)
	statePath := filepath.Join(work, ".git", "gx", "sync_state.json")
	saved, err := os.ReadFile(statePath)
	if err != nil {
		t.Fatal(err)
	}
	lock := filepath.Join(work, ".git", "index.lock")
	if err := os.WriteFile(lock, nil, 0o644); err != nil {
		t.Fatal(err)
	}
	err = runGx(t, work, "sync", "--no-fetch")
	os.Remove(lock)
	if err == nil {
		t.Fatal("expected the locked index to stop the sync")
	}
	if now, _ := os.ReadFile(statePath); string(now) != string(saved) {
		t.Fatalf("the saved state changed:\n%s", now)
	}
	if err := runGx(t, work, "sync", "--no-fetch"); err == nil {
		t.Fatalf("expected B to conflict; B is %s", subjects(t, work, "main..B"))
	}
	if got := gitT(t, work, "diff", "--name-only", "--diff-filter=U"); got != "a2.txt" {
		t.Fatalf("conflicts in %q", got)
	}
}

// stopIn syncs main -> A (a1, a2) -> B (b1) into a conflict in branch at.
func stopIn(t *testing.T, at string) (work, origin string) {
	t.Helper()
	work, origin = newOriginRepo(t)
	add := func(branch, file string) {
		if branch == at {
			file = "cf.txt"
			writeFileT(t, work, file, "from "+branch+"\n")
			gitT(t, work, "add", file)
			gitT(t, work, "commit", "--quiet", "-m", "add "+branch+"1")
			return
		}
		commitFile(t, work, file)
	}
	gitT(t, work, "checkout", "--quiet", "-b", "A")
	add("A", "a1")
	commitFile(t, work, "a2")
	gitT(t, work, "checkout", "--quiet", "-b", "B")
	add("B", "b1")
	writeStack(t, work, map[string]string{"A": "main", "B": "A"})
	gitT(t, work, "push", "--quiet", "origin", "A", "B")
	gitT(t, work, "checkout", "--quiet", "main")
	writeFileT(t, work, "cf.txt", "from main\n")
	gitT(t, work, "add", "cf.txt")
	gitT(t, work, "commit", "--quiet", "-m", "m2")
	gitT(t, work, "push", "--quiet", "origin", "main")
	gitT(t, work, "checkout", "--quiet", "B")
	if err := runGx(t, work, "sync", "--no-fetch"); err == nil {
		t.Fatalf("expected a conflict in %s", at)
	}
	return work, origin
}

// The state a stopped sync saved outlived the sync, and a later plain gx sync
// used it for branches it no longer described: a2, moved from A into another
// branch, was force-pushed away.
func TestSyncKeepsACommitMovedOutOfABranchAfterAStop(t *testing.T) {
	shortenA := func(t *testing.T, work string) {
		gitT(t, work, "checkout", "--quiet", "A")
		gitT(t, work, "reset", "--quiet", "--hard", "HEAD~1")
		gitT(t, work, "push", "--quiet", "--force", "origin", "A")
	}
	gx := func(t *testing.T, work string, args ...string) {
		t.Helper()
		withInput(t, "y\n")
		if err := runGx(t, work, args...); err != nil {
			t.Fatalf("gx %v: %v", args, err)
		}
	}
	abandon := func(t *testing.T, work string) {
		gitT(t, work, "rebase", "--abort")
		gitT(t, work, "checkout", "--quiet", "A")
		gx(t, work, "nuke", "B", "-y")
	}
	for name, c := range map[string]struct {
		at, branch string
		rework     func(t *testing.T, work string)
		sync       []string
	}{
		"split": {"B", "A2", func(t *testing.T, work string) {
			abandon(t, work)
			gitT(t, work, "checkout", "--quiet", "-b", "A2", "A")
			shortenA(t, work)
			gx(t, work, "retarget", "A2", "A")
			gitT(t, work, "checkout", "--quiet", "A2")
		}, []string{"sync", "--no-fetch"}},
		"recreated": {"A", "B", func(t *testing.T, work string) {
			abandon(t, work)
			gitT(t, work, "checkout", "--quiet", "-b", "B", "A")
			commitFile(t, work, "b_new")
			shortenA(t, work)
			gx(t, work, "retarget", "B", "A")
		}, []string{"sync", "--no-fetch", "A", "B"}},
		"renamed": {"B", "A_full", func(t *testing.T, work string) {
			gitT(t, work, "rebase", "--abort")
			gitT(t, work, "checkout", "--quiet", "--detach")
			gitT(t, work, "branch", "-m", "A", "A_full")
			gitT(t, work, "branch", "A", "A_full~1")
			gitT(t, work, "push", "--quiet", "--force", "origin", "A")
			gx(t, work, "retarget", "A_full", "A")
		}, []string{"sync", "--no-fetch", "main", "A", "A_full"}},
	} {
		t.Run(name, func(t *testing.T) {
			work, origin := stopIn(t, c.at)
			c.rework(t, work)
			gx(t, work, c.sync...)
			for _, dir := range []string{work, origin} {
				if got := subjects(t, dir, "A.."+c.branch); !strings.Contains(got, "add a2") {
					t.Errorf("%s in %s lost a2: %q", c.branch, dir, got)
				}
			}
		})
	}
}

// Of two commits where neither contains the other (the branch merged both),
// the plan made without the stopped sync stands, whichever way round they are.
func TestIsLaterNeedsOneLine(t *testing.T) {
	// base -> x, base -> y
	above := map[string]bool{"base x": true, "base y": true}
	isAncestor := func(a, b string) bool { return a == b || above[a+" "+b] }
	for _, c := range []struct {
		fork, base string
		want       bool
	}{
		{"base", "x", true}, {"x", "base", false}, {"x", "y", false}, {"y", "x", false},
		{"x", "x", false}, {"", "x", false}, {"x", "", false},
	} {
		if got := isLater(isAncestor, c.fork, c.base); got != c.want {
			t.Errorf("isLater(%q, %q) = %v, want %v", c.fork, c.base, got, c.want)
		}
	}
}
