package git

import (
	"os"
	"os/exec"
	"path/filepath"
	"testing"
)

// chdir changes to dir and registers a cleanup to restore the original directory.
func chdir(t *testing.T, dir string) {
	t.Helper()
	orig, err := os.Getwd()
	if err != nil {
		t.Fatalf("getwd: %v", err)
	}
	if err := os.Chdir(dir); err != nil {
		t.Fatalf("chdir: %v", err)
	}
	t.Cleanup(func() { os.Chdir(orig) })
}

func setupTestRepo(t *testing.T) string {
	t.Helper()
	dir := t.TempDir()
	run := func(args ...string) {
		cmd := exec.Command("git", args...)
		cmd.Dir = dir
		if out, err := cmd.CombinedOutput(); err != nil {
			t.Fatalf("git %v failed: %s\n%s", args, err, out)
		}
	}
	run("init", "-b", "main")
	run("config", "user.name", "Test User")
	run("config", "user.email", "test@example.com")
	readme := filepath.Join(dir, "README.md")
	if err := os.WriteFile(readme, []byte("# Test\n"), 0644); err != nil {
		t.Fatalf("WriteFile: %v", err)
	}
	run("add", "README.md")
	run("commit", "-m", "Initial commit")
	return dir
}

func TestEnsureRepo(t *testing.T) {
	dir := setupTestRepo(t)
	chdir(t, dir)
	if err := EnsureRepo(); err != nil {
		t.Errorf("EnsureRepo failed in git repo: %v", err)
	}
}

func TestEnsureRepoNotGit(t *testing.T) {
	dir := t.TempDir()
	chdir(t, dir)
	if err := EnsureRepo(); err == nil {
		t.Error("EnsureRepo should fail outside git repo")
	}
}

func TestCurrentBranch(t *testing.T) {
	dir := setupTestRepo(t)
	chdir(t, dir)
	branch, err := CurrentBranch()
	if err != nil {
		t.Fatalf("CurrentBranch failed: %v", err)
	}
	if branch != "main" {
		t.Errorf("expected 'main', got '%s'", branch)
	}
}

func TestRefExists(t *testing.T) {
	dir := setupTestRepo(t)
	chdir(t, dir)
	if !RefExists("main") {
		t.Error("main should exist")
	}
	if RefExists("nonexistent") {
		t.Error("nonexistent should not exist")
	}
}

// With no origin/HEAD and no main, master or develop, the head branch was
// whatever branch was checked out, so sync treated a feature branch as the
// trunk and rebased (and force-pushed) the real trunk onto it, and nuke
// deleted the real trunk. It falls back to init.defaultBranch instead.
func TestHeadBranchIsNeverTheCheckedOutBranch(t *testing.T) {
	t.Setenv("GIT_CONFIG_NOSYSTEM", "1")
	t.Setenv("GIT_CONFIG_GLOBAL", filepath.Join(t.TempDir(), "gitconfig"))
	dir := setupTestRepo(t)
	chdir(t, dir)
	for _, args := range [][]string{{"branch", "-m", "main", "release"}, {"checkout", "-q", "-b", "feat"}} {
		if out, err := exec.Command("git", append([]string{"-C", dir}, args...)...).CombinedOutput(); err != nil {
			t.Fatalf("git %v: %s", args, out)
		}
	}
	if got := detectHeadBranch(); got != "main" {
		t.Fatalf("without init.defaultBranch: detectHeadBranch() = %q, want main", got)
	}
	if out, err := exec.Command("git", "-C", dir, "config", "init.defaultBranch", "release").CombinedOutput(); err != nil {
		t.Fatalf("git config: %s", out)
	}
	if got := detectHeadBranch(); got != "release" {
		t.Fatalf("with init.defaultBranch=release: detectHeadBranch() = %q, want release", got)
	}
}

// In a master-trunk repo with a tag named main, the head branch was detected
// as "main" (the tag), so gx nuke master no longer counted master as the
// trunk and deleted it.
func TestHeadBranchIgnoresTags(t *testing.T) {
	dir := setupTestRepo(t)
	chdir(t, dir)
	for _, args := range [][]string{{"branch", "-m", "main", "master"}, {"tag", "main"}} {
		if out, err := exec.Command("git", append([]string{"-C", dir}, args...)...).CombinedOutput(); err != nil {
			t.Fatalf("git %v: %s", args, out)
		}
	}
	if got := detectHeadBranch(); got != "master" {
		t.Fatalf("detectHeadBranch() = %q, want master", got)
	}
	if LocalBranchExists("main") {
		t.Fatal("LocalBranchExists matched the tag main")
	}
}

func TestIsClean(t *testing.T) {
	dir := setupTestRepo(t)
	chdir(t, dir)
	if !IsClean() {
		t.Error("fresh repo should be clean")
	}
	if err := os.WriteFile(filepath.Join(dir, "dirty.txt"), []byte("dirty"), 0644); err != nil {
		t.Fatalf("WriteFile: %v", err)
	}
	if IsClean() {
		t.Error("repo with untracked file should not be clean")
	}
}

func TestRun(t *testing.T) {
	dir := setupTestRepo(t)
	chdir(t, dir)
	out, err := Run("rev-parse", "--is-inside-work-tree")
	if err != nil {
		t.Fatalf("Run failed: %v", err)
	}
	if out != "true" {
		t.Errorf("expected 'true', got '%s'", out)
	}
}

func TestRunError(t *testing.T) {
	dir := setupTestRepo(t)
	chdir(t, dir)
	_, err := Run("checkout", "nonexistent-branch")
	if err == nil {
		t.Error("expected error for nonexistent branch")
	}
	gitErr, ok := err.(*Error)
	if !ok {
		t.Fatalf("expected *Error type, got %T", err)
	}
	if gitErr.Stderr == "" {
		t.Error("expected non-empty stderr")
	}
}

func TestLastCommit(t *testing.T) {
	dir := setupTestRepo(t)
	chdir(t, dir)
	hash, short, msg, author, date := LastCommit()
	if hash == "" || short == "" {
		t.Error("hash and short should not be empty")
	}
	if msg != "Initial commit" {
		t.Errorf("expected 'Initial commit', got '%s'", msg)
	}
	if author != "Test User" {
		t.Errorf("expected 'Test User', got '%s'", author)
	}
	if date == "" {
		t.Error("date should not be empty")
	}
}

func TestTimeAgo(t *testing.T) {
	tests := []struct {
		input string
		want  string
	}{
		{"not-a-date", "not-a-date"},
	}
	for _, tt := range tests {
		got := TimeAgo(tt.input)
		if got != tt.want {
			t.Errorf("TimeAgo(%q) = %q, want %q", tt.input, got, tt.want)
		}
	}
	// Valid date should not return the input unchanged
	got := TimeAgo("2020-01-01T00:00:00Z")
	if got == "2020-01-01T00:00:00Z" {
		t.Error("TimeAgo should return relative time, not the input")
	}
}

func TestFileExistsDirExists(t *testing.T) {
	dir := t.TempDir()
	file := filepath.Join(dir, "test.txt")
	if err := os.WriteFile(file, []byte("hi"), 0644); err != nil {
		t.Fatalf("WriteFile: %v", err)
	}

	if !FileExists(file) {
		t.Error("file should exist")
	}
	if FileExists(filepath.Join(dir, "nope.txt")) {
		t.Error("nonexistent file should not exist")
	}
	if !DirExists(dir) {
		t.Error("dir should exist")
	}
	if DirExists(file) {
		t.Error("file should not be detected as dir")
	}
}

func TestStashCount(t *testing.T) {
	dir := setupTestRepo(t)
	chdir(t, dir)
	count := StashCount()
	if count != 0 {
		t.Errorf("expected 0 stashes, got %d", count)
	}
}

// `symbolic-ref --short HEAD` says "heads/main" when a tag main exists.
func TestCurrentBranchWithATagOfTheSameName(t *testing.T) {
	dir := setupTestRepo(t)
	chdir(t, dir)
	if out, err := exec.Command("git", "-C", dir, "tag", "main").CombinedOutput(); err != nil {
		t.Fatalf("git tag: %s", out)
	}
	if got, err := CurrentBranch(); err != nil || got != "main" {
		t.Fatalf("CurrentBranch() = %q, %v; want main", got, err)
	}
}

// A branch may be named like an option; git read "-weird" as a switch.
func TestCheckoutABranchNamedLikeAnOption(t *testing.T) {
	dir := setupTestRepo(t)
	chdir(t, dir)
	if out, err := exec.Command("git", "-C", dir, "update-ref", "refs/heads/-weird", "HEAD").CombinedOutput(); err != nil {
		t.Fatalf("update-ref: %s", out)
	}
	if err := Checkout("-weird"); err != nil {
		t.Fatal(err)
	}
	if got, _ := CurrentBranch(); got != "-weird" {
		t.Fatalf("on %q, want -weird", got)
	}
}

// rev-parse --verify -root and -feat@{upstream} were read as options: a
// branch or tag called "-root" did not exist, and every "-feat" seemed to
// track the bogus "-feat@{upstream}".
func TestRefsNamedLikeOptions(t *testing.T) {
	dir := setupTestRepo(t)
	chdir(t, dir)
	for _, args := range [][]string{
		{"update-ref", "refs/heads/-root", "HEAD"},
		{"update-ref", "refs/tags/-v1", "HEAD"},
		{"update-ref", "refs/heads/-feat", "HEAD"},
	} {
		if out, err := exec.Command("git", append([]string{"-C", dir}, args...)...).CombinedOutput(); err != nil {
			t.Fatalf("git %v: %s", args, out)
		}
	}
	for _, name := range []string{"-root", "-v1", "main"} {
		if !RefExists(name) {
			t.Errorf("RefExists(%q) = false", name)
		}
	}
	if RefExists("-missing") {
		t.Error(`RefExists("-missing") = true`)
	}
	if got := BranchRef("-v1"); got != "refs/tags/-v1" {
		t.Errorf(`BranchRef("-v1") = %q, want refs/tags/-v1`, got)
	}
	if full, short := UpstreamRef("-feat"); full != "" || short != "" {
		t.Errorf(`UpstreamRef("-feat") = %q, %q without any upstream`, full, short)
	}
	for _, args := range [][]string{
		{"remote", "add", "origin", dir},
		{"update-ref", "refs/remotes/origin/-feat", "HEAD"},
		{"config", "branch.-feat.remote", "origin"},
		{"config", "branch.-feat.merge", "refs/heads/-feat"},
	} {
		if out, err := exec.Command("git", append([]string{"-C", dir}, args...)...).CombinedOutput(); err != nil {
			t.Fatalf("git %v: %s", args, out)
		}
	}
	if full, short := UpstreamRef("-feat"); full != "refs/remotes/origin/-feat" || short != "origin/-feat" {
		t.Errorf(`UpstreamRef("-feat") = %q, %q`, full, short)
	}
}

// With status.showUntrackedFiles=no, a sync started with an untracked file
// in the way of the checkout it needs, failed half-way.
func TestIsCleanCountsUntrackedFilesWhateverTheConfigSays(t *testing.T) {
	dir := setupTestRepo(t)
	chdir(t, dir)
	if out, err := exec.Command("git", "-C", dir, "config", "status.showUntrackedFiles", "no").CombinedOutput(); err != nil {
		t.Fatalf("git config: %s\n%s", err, out)
	}
	if err := os.WriteFile(filepath.Join(dir, "untracked.txt"), []byte("x"), 0o644); err != nil {
		t.Fatal(err)
	}
	if IsClean() {
		t.Error("an untracked file was not counted")
	}
}
