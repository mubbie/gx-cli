package git

import (
	"errors"
	"path/filepath"
	"strings"
)

// Checkout switches to a branch. The trailing "--" makes git treat name as a
// revision only: without it, a name that is not a branch but matches a file
// or directory would silently overwrite uncommitted changes to that path.
func Checkout(name string) error {
	_, err := Run("checkout", name, "--")
	return err
}

// LocalBranchExists reports whether refs/heads/<name> exists. Unlike
// BranchExists it does not match tags, remote-tracking refs or SHAs.
func LocalBranchExists(name string) bool {
	_, err := Run("rev-parse", "--verify", "--quiet", "refs/heads/"+name)
	return err == nil
}

// ForcePushArgs returns the safest force-push flags this git supports.
// --force-with-lease alone is defeated by a background fetch (an IDE's
// auto-fetch moves the remote-tracking ref the lease is checked against);
// --force-if-includes additionally requires that the remote tip was once part
// of the local branch, so commits pushed by someone else are never dropped.
func ForcePushArgs() []string {
	if SupportsForceIfIncludes() {
		return []string{"--force-with-lease", "--force-if-includes"}
	}
	return []string{"--force-with-lease"}
}

// ForcePushBranches pushes local branches to the same names on remote in a
// single git push and returns one result per branch (nil on success).
func ForcePushBranches(remote string, branches []string) map[string]error {
	results := make(map[string]error, len(branches))
	if len(branches) == 0 {
		return results
	}
	args := append([]string{"push", "--porcelain"}, ForcePushArgs()...)
	args = append(args, remote)
	for _, b := range branches {
		args = append(args, "refs/heads/"+b+":refs/heads/"+b)
	}
	out, err := RunCombined(args...)
	seen := parsePushPorcelain(out)
	for _, b := range branches {
		if res, ok := seen["refs/heads/"+b]; ok {
			results[b] = res
		} else if err != nil {
			results[b] = err
		} else {
			results[b] = nil
		}
	}
	return results
}

// parsePushPorcelain maps each remote ref in `git push --porcelain` output to
// nil (pushed or already up to date) or an error carrying git's reason.
func parsePushPorcelain(out string) map[string]error {
	res := make(map[string]error)
	for _, line := range strings.Split(out, "\n") {
		parts := strings.Split(line, "\t")
		if len(parts) < 3 || len(parts[0]) != 1 {
			continue
		}
		refs := strings.SplitN(parts[1], ":", 2)
		if len(refs) != 2 {
			continue
		}
		if parts[0] == "!" {
			res[refs[1]] = errors.New(strings.TrimSpace(parts[2]))
		} else {
			res[refs[1]] = nil
		}
	}
	return res
}

// LocalBranchHeads returns every local branch and the SHA it points at, from
// a single for-each-ref call.
func LocalBranchHeads() map[string]string {
	heads := make(map[string]string)
	out := RunUnchecked("for-each-ref", "--format=%(objectname) %(refname)", "refs/heads/")
	for _, line := range strings.Split(out, "\n") {
		sha, ref, ok := strings.Cut(line, " ")
		if ok && strings.HasPrefix(ref, "refs/heads/") {
			heads[strings.TrimPrefix(ref, "refs/heads/")] = sha
		}
	}
	return heads
}

// RebaseInProgress reports whether a rebase is stopped in this worktree.
func RebaseInProgress() bool {
	dir, err := GitDir()
	if err != nil {
		return false
	}
	return DirExists(filepath.Join(dir, RebaseMergePath)) || DirExists(filepath.Join(dir, RebaseApplyPath))
}
