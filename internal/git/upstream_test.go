package git

import (
	"os"
	"os/exec"
	"path/filepath"
	"testing"
)

func gitIn(t *testing.T, dir string, args ...string) string {
	t.Helper()
	cmd := exec.Command("git", args...)
	cmd.Dir = dir
	out, err := cmd.CombinedOutput()
	if err != nil {
		t.Fatalf("git %v failed: %s\n%s", args, err, out)
	}
	return string(out)
}

// setupClonePair creates a bare "origin", a clone used by the test, and a
// second clone used to push commits the first clone has not seen yet.
func setupClonePair(t *testing.T) (local, other string) {
	t.Helper()
	base := t.TempDir()
	seed := setupTestRepo(t)
	bare := filepath.Join(base, "origin.git")
	gitIn(t, base, "clone", "--quiet", "--bare", seed, bare)
	local = filepath.Join(base, "local")
	other = filepath.Join(base, "other")
	for _, d := range []string{local, other} {
		gitIn(t, base, "clone", "--quiet", bare, d)
		gitIn(t, d, "config", "user.name", "Test User")
		gitIn(t, d, "config", "user.email", "test@example.com")
	}
	return local, other
}

func pushNewCommit(t *testing.T, dir, file string) {
	t.Helper()
	if err := os.WriteFile(filepath.Join(dir, file), []byte(file+"\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	gitIn(t, dir, "add", file)
	gitIn(t, dir, "commit", "--quiet", "-m", "add "+file)
	gitIn(t, dir, "push", "--quiet", "origin", "main")
}

func TestCheckUpstreamDetectsStaleBranchAfterFetch(t *testing.T) {
	local, other := setupClonePair(t)
	pushNewCommit(t, other, "merged.txt")
	chdir(t, local)

	// Without fetching, the remote-tracking ref is stale too, so nothing is detected.
	if st := CheckUpstream("main", false); st.Behind != 0 {
		t.Fatalf("expected 0 behind without fetch, got %d", st.Behind)
	}

	st := CheckUpstream("main", true)
	if st.FetchErr != nil {
		t.Fatalf("unexpected fetch error: %v", st.FetchErr)
	}
	if st.Ref != "origin/main" || st.Behind != 1 {
		t.Fatalf("expected 1 behind origin/main, got %+v", st)
	}
}

// A tag on the remote named like the root made `git fetch origin main` fetch
// the tag into FETCH_HEAD only, leaving origin/main stale, and a root named
// "-root" was read as an option; either way sync went on with the stale root.
func TestCheckUpstreamFetchesTheBranchNotATag(t *testing.T) {
	for _, name := range []string{"main", "-root"} {
		t.Run(name, func(t *testing.T) {
			local, other := setupClonePair(t)
			if name != "main" {
				for _, d := range []string{other, local} {
					gitIn(t, d, "update-ref", "refs/heads/"+name, "HEAD")
					gitIn(t, d, "push", "--quiet", "origin", "refs/heads/"+name+":refs/heads/"+name)
					gitIn(t, d, "config", "branch."+name+".remote", "origin")
					gitIn(t, d, "config", "branch."+name+".merge", "refs/heads/"+name)
				}
				gitIn(t, local, "fetch", "--quiet", "origin")
			}
			gitIn(t, other, "push", "--quiet", "origin", "HEAD:refs/tags/"+name)
			gitIn(t, other, "commit", "--quiet", "--allow-empty", "-m", "upstream")
			gitIn(t, other, "push", "--quiet", "origin", "HEAD:refs/heads/"+name)
			chdir(t, local)

			st := CheckUpstream(name, true)
			if st.FetchErr != nil {
				t.Fatalf("unexpected fetch error: %v", st.FetchErr)
			}
			if st.Behind != 1 {
				t.Fatalf("expected 1 behind origin/%s, got %+v", name, st)
			}
		})
	}
}

func TestCheckUpstreamUpToDate(t *testing.T) {
	local, _ := setupClonePair(t)
	chdir(t, local)
	if st := CheckUpstream("main", true); st.Behind != 0 || st.FetchErr != nil {
		t.Fatalf("expected up to date, got %+v", st)
	}
}

func TestCheckUpstreamLocalOnlyBranch(t *testing.T) {
	dir := setupTestRepo(t)
	chdir(t, dir)
	st := CheckUpstream("main", true)
	if st.Ref != "" || st.Behind != 0 || st.FetchErr != nil {
		t.Fatalf("expected no upstream for a repo without remotes, got %+v", st)
	}
}

func TestGitDirInLinkedWorktree(t *testing.T) {
	dir := setupTestRepo(t)
	wt := filepath.Join(t.TempDir(), "wt")
	gitIn(t, dir, "worktree", "add", "--quiet", "-b", "feat", wt)
	chdir(t, wt)

	gitDir, err := GitDir()
	if err != nil {
		t.Fatal(err)
	}
	commonDir, err := CommonDir()
	if err != nil {
		t.Fatal(err)
	}
	mainGitDir, _ := filepath.EvalSymlinks(filepath.Join(dir, ".git"))
	if got, _ := filepath.EvalSymlinks(commonDir); got != mainGitDir {
		t.Errorf("CommonDir = %s, want %s", got, mainGitDir)
	}
	if !DirExists(gitDir) || gitDir == commonDir {
		t.Errorf("GitDir should be the worktree's own git dir, got %s", gitDir)
	}
}
