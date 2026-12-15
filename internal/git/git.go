// Package git provides helpers for executing git commands.
package git

import (
	"bytes"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"sync"
	"time"
)

// Git state file paths (relative to the worktree git dir, see GitDir).
const (
	MergeHeadPath      = "MERGE_HEAD"
	RebaseMergePath    = "rebase-merge"
	RebaseApplyPath    = "rebase-apply"
	CherryPickHeadPath = "CHERRY_PICK_HEAD"
)

// Error is returned when a git command fails.
type Error struct {
	Args   []string
	Stderr string
	Err    error
}

func (e *Error) Error() string {
	if e.Stderr != "" {
		return e.Stderr
	}
	return fmt.Sprintf("git %s failed: %v", strings.Join(e.Args, " "), e.Err)
}

// nonInteractiveEnv is added to the environment of every git command gx
// runs. gx captures git's output and never hands it the terminal, so a
// credential prompt or an editor would wait forever for input nobody can
// type: with these set, git fails at once and says why instead.
var nonInteractiveEnv = []string{
	"GIT_TERMINAL_PROMPT=0",
	"GIT_EDITOR=true",
	"GIT_SEQUENCE_EDITOR=:",
}

// authHint is appended to git's error when it needed a password it was not
// allowed to prompt for.
const authHint = "gx runs git without a terminal, so git can't ask for a username or password. " +
	"Set up a credential helper or an SSH key for this remote, or run the git command yourself once to sign in."

func command(args ...string) *exec.Cmd {
	cmd := exec.Command("git", args...)
	cmd.Env = append(os.Environ(), nonInteractiveEnv...)
	return cmd
}

func newError(args []string, stderr string, err error) *Error {
	if strings.Contains(stderr, "terminal prompts disabled") {
		stderr += "\n" + authHint
	}
	return &Error{Args: args, Stderr: stderr, Err: err}
}

// Run executes a git command and returns trimmed stdout.
func Run(args ...string) (string, error) {
	cmd := command(args...)
	var stdout, stderr bytes.Buffer
	cmd.Stdout = &stdout
	cmd.Stderr = &stderr

	if err := cmd.Run(); err != nil {
		return "", newError(args, strings.TrimSpace(stderr.String()), err)
	}
	return strings.TrimSpace(stdout.String()), nil
}

// RunCombined executes a git command and returns combined stdout+stderr.
// Used for rebase operations that need to capture conflict output.
func RunCombined(args ...string) (string, error) {
	cmd := command(args...)
	out, err := cmd.CombinedOutput()
	output := strings.TrimSpace(string(out))
	if err != nil {
		e := newError(args, output, err)
		return e.Stderr, e
	}
	return output, nil
}

// RunUnchecked executes a git command and returns stdout even on failure.
func RunUnchecked(args ...string) string {
	out, _ := Run(args...)
	return out
}

// Lines executes a git command and returns stdout split into lines.
func Lines(args ...string) ([]string, error) {
	output, err := Run(args...)
	if err != nil {
		return nil, err
	}
	if output == "" {
		return nil, nil
	}
	return strings.Split(output, "\n"), nil
}

// EnsureRepo checks that we are inside a git repository.
func EnsureRepo() error {
	_, err := Run("rev-parse", "--is-inside-work-tree")
	if err != nil {
		return fmt.Errorf("not a git repository. Run this from inside a git project")
	}
	return nil
}

// CurrentBranch returns the current branch name. It reads the full ref:
// `symbolic-ref --short` returns "heads/<name>" when a tag has the same name.
func CurrentBranch() (string, error) {
	ref, err := Run("symbolic-ref", "-q", "HEAD")
	branch, ok := strings.CutPrefix(ref, "refs/heads/")
	if err != nil || !ok || branch == "" {
		return "", fmt.Errorf("HEAD is detached. Not on any branch")
	}
	return branch, nil
}

var (
	headBranchOnce  sync.Once
	headBranchCache string
)

// HeadBranch detects the repo's main/master/develop branch.
// The result is cached for the lifetime of the process.
func HeadBranch() string {
	headBranchOnce.Do(func() {
		headBranchCache = detectHeadBranch()
	})
	return headBranchCache
}

func detectHeadBranch() string {
	// Try local symbolic ref for origin HEAD (no network call)
	out := RunUnchecked("symbolic-ref", "refs/remotes/origin/HEAD")
	if out != "" {
		// Output is e.g. "refs/remotes/origin/main"
		name := strings.TrimPrefix(out, "refs/remotes/origin/")
		if name != "" && LocalBranchExists(name) {
			return name
		}
	}

	for _, name := range []string{"main", "master", "develop"} {
		if LocalBranchExists(name) {
			return name
		}
	}

	// The branch new repositories start on. Never the checked-out branch:
	// commands treat the head branch as the trunk, and sync, nuke and sweep
	// refuse to rebase or delete it.
	if name := RunUnchecked("config", "--get", "init.defaultBranch"); name != "" && LocalBranchExists(name) {
		return name
	}
	return "main"
}

// FileExists checks if a file (not directory) exists at path.
func FileExists(path string) bool {
	info, err := os.Stat(path)
	return err == nil && !info.IsDir()
}

// DirExists checks if a directory exists at path.
func DirExists(path string) bool {
	info, err := os.Stat(path)
	return err == nil && info.IsDir()
}

// RepoRoot returns the root directory of the git repo.
func RepoRoot() (string, error) {
	return Run("rev-parse", "--show-toplevel")
}

// GitDir returns the absolute path of the current worktree's git directory.
// In a normal clone this is <root>/.git; in a linked worktree or submodule,
// where .git is a file, it is the directory that file points to. Per-worktree
// state such as MERGE_HEAD and rebase-merge/ lives here.
func GitDir() (string, error) {
	return Run("rev-parse", "--absolute-git-dir")
}

// CommonDir returns the absolute path of the git directory shared by all
// worktrees of the repository. Branch-level data (like the gx stack config)
// belongs here so every worktree sees the same branches.
func CommonDir() (string, error) {
	out, err := Run("rev-parse", "--path-format=absolute", "--git-common-dir")
	if err == nil && filepath.IsAbs(out) {
		return out, nil
	}
	// Git < 2.31 has no --path-format; the result may be relative to cwd.
	out, err = Run("rev-parse", "--git-common-dir")
	if err != nil {
		return "", err
	}
	if !filepath.IsAbs(out) {
		wd, werr := os.Getwd()
		if werr != nil {
			return "", werr
		}
		out = filepath.Join(wd, out)
	}
	return filepath.Clean(out), nil
}

// RefExists reports whether name resolves to a commit: a branch, a tag, a
// remote-tracking ref or a SHA. Use LocalBranchExists for branches.
func RefExists(name string) bool {
	ref := BranchRef(name)
	if strings.HasPrefix(ref, "-") {
		// Not a branch, tag or remote-tracking ref, and git would read it as an option.
		return false
	}
	_, err := Run("rev-parse", "--verify", "--quiet", ref+"^{commit}")
	return err == nil
}

// RemoteBranchExists checks if the remote-tracking ref origin/<name> exists.
// The name is matched exactly, never as a glob.
func RemoteBranchExists(name string) bool {
	_, err := Run("rev-parse", "--verify", "--quiet", "refs/remotes/origin/"+name)
	return err == nil
}

// IsClean returns true if the working tree has no uncommitted changes.
// Untracked files count whatever status.showUntrackedFiles says: one in the
// way of a checkout would stop a sync half-way.
func IsClean() bool {
	out := RunUnchecked("status", "--porcelain", "--untracked-files=normal")
	return out == ""
}

// LastCommit returns info about the HEAD commit.
func LastCommit() (hash, shortHash, message, author, date string) {
	out := RunUnchecked("log", "-1", "--format=%H%n%h%n%s%n%an%n%aI")
	lines := strings.Split(out, "\n")
	if len(lines) >= 5 {
		return lines[0], lines[1], lines[2], lines[3], lines[4]
	}
	return "", "", "", "", ""
}

// StashCount returns the number of stash entries.
func StashCount() int {
	out := RunUnchecked("stash", "list")
	if out == "" {
		return 0
	}
	return len(strings.Split(out, "\n"))
}

// MergeBase returns the merge base commit of two refs.
func MergeBase(a, b string) (string, error) {
	return Run("merge-base", a, b)
}

// AheadBehind returns the ahead/behind counts between two refs.
func AheadBehind(a, b string) (ahead, behind int) {
	out := RunUnchecked("rev-list", "--left-right", "--count", a+"..."+b)
	parts := strings.Fields(out)
	if len(parts) == 2 {
		fmt.Sscanf(parts[0], "%d", &ahead)
		fmt.Sscanf(parts[1], "%d", &behind)
	}
	return
}

// UpstreamRef returns the remote-tracking ref a local branch tracks, as a
// full ref and as its short name (e.g. "origin/main"), or "" when the branch
// tracks nothing or that ref doesn't exist. It reads the branch's ref instead
// of <branch>@{upstream}, which git takes for an option when the branch is
// called "-x".
func UpstreamRef(branch string) (full, short string) {
	out := RunUnchecked("for-each-ref", "--format=%(upstream)%09%(upstream:short)", "refs/heads/"+branch)
	line, _, _ := strings.Cut(out, "\n")
	full, short, _ = strings.Cut(line, "\t")
	if !strings.HasPrefix(full, "refs/") {
		return "", ""
	}
	if _, err := Run("rev-parse", "--verify", "--quiet", full); err != nil {
		return "", ""
	}
	return full, short
}

// IsCommitPushed checks if HEAD exists on the remote tracking branch.
func IsCommitPushed() bool {
	branch, err := CurrentBranch()
	if err != nil {
		return false
	}
	if full, _ := UpstreamRef(branch); full == "" {
		return false
	}
	out := RunUnchecked("branch", "-r", "--contains", "HEAD")
	return strings.TrimSpace(out) != ""
}

// TimeAgo converts an ISO date string to a human-readable relative time.
func TimeAgo(dateStr string) string {
	t, err := time.Parse(time.RFC3339, dateStr)
	if err != nil {
		// Try alternate format
		t, err = time.Parse("2006-01-02 15:04:05 -0700", dateStr)
		if err != nil {
			return dateStr
		}
	}
	diff := time.Since(t)
	switch {
	case diff < time.Minute:
		return "just now"
	case diff < time.Hour:
		m := int(diff.Minutes())
		return fmt.Sprintf("%d min ago", m)
	case diff < 24*time.Hour:
		h := int(diff.Hours())
		if h == 1 {
			return "1 hour ago"
		}
		return fmt.Sprintf("%d hours ago", h)
	case diff < 30*24*time.Hour:
		d := int(diff.Hours() / 24)
		if d == 1 {
			return "1 day ago"
		}
		return fmt.Sprintf("%d days ago", d)
	default:
		m := int(diff.Hours() / 24 / 30)
		if m <= 1 {
			return "1 month ago"
		}
		return fmt.Sprintf("%d months ago", m)
	}
}

// UpstreamStatus describes how a local branch compares with its remote counterpart.
type UpstreamStatus struct {
	// Ref is the remote-tracking ref compared against (e.g. "origin/main").
	// Empty when the branch has no remote counterpart.
	Ref string
	// Behind is the number of commits on Ref that are not on the local branch.
	Behind int
	// FetchErr is set when a requested fetch failed; Behind then reflects the
	// last-known state of Ref.
	FetchErr error
}

// BranchUpstream returns the remote name and remote branch a local branch
// tracks. Without tracking config it falls back to origin/<branch> when that
// remote-tracking ref exists. ok is false when no remote counterpart can be
// determined (e.g. a local-only branch).
func BranchUpstream(branch string) (remote, remoteBranch string, ok bool) {
	remote = RunUnchecked("config", "--get", "branch."+branch+".remote")
	merge := RunUnchecked("config", "--get", "branch."+branch+".merge")
	if remote != "" && remote != "." && strings.HasPrefix(merge, "refs/heads/") {
		return remote, strings.TrimPrefix(merge, "refs/heads/"), true
	}
	if _, err := Run("rev-parse", "--verify", "--quiet", "refs/remotes/origin/"+branch); err == nil {
		return "origin", branch, true
	}
	return "", "", false
}

// CheckUpstream reports whether the local branch is behind its remote
// counterpart. When fetch is true it first fetches the remote branch into its
// remote-tracking ref, so the comparison uses the remote's current state
// rather than a stale remote-tracking ref.
func CheckUpstream(branch string, fetch bool) UpstreamStatus {
	var st UpstreamStatus
	remote, remoteBranch, ok := BranchUpstream(branch)
	if !ok {
		return st
	}
	ref := "refs/remotes/" + remote + "/" + remoteBranch
	if fetch {
		// A full refspec: with a bare name git would fetch a tag of the same
		// name instead, into FETCH_HEAD only, and a name like "-x" would be
		// read as an option.
		args := append([]string{"fetch", "--quiet"}, NotAnOption(remote)...)
		if _, err := Run(append(args, "+refs/heads/"+remoteBranch+":"+ref)...); err != nil {
			st.FetchErr = err
		}
	}
	if _, err := Run("rev-parse", "--verify", "--quiet", ref); err != nil {
		return st
	}
	st.Ref = remote + "/" + remoteBranch
	out, err := Run("rev-list", "--count", "refs/heads/"+branch+".."+ref)
	if err == nil {
		fmt.Sscanf(out, "%d", &st.Behind)
	}
	return st
}
