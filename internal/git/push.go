package git

import (
	"errors"
	"fmt"
	"path/filepath"
	"strings"
)

// Checkout switches to a local branch. The trailing "--" makes git treat name
// as a revision only: without it, a name that is not a branch but matches a
// file or directory would silently overwrite uncommitted changes to that
// path. A name that is not a local branch is refused: git would otherwise
// detach HEAD at a tag of that name.
func Checkout(name string) error {
	if !LocalBranchExists(name) {
		return fmt.Errorf("branch '%s' does not exist", name)
	}
	_, err := Run(append(append([]string{"checkout"}, NotAnOption(name)...), "--")...)
	return err
}

// NotAnOption returns name as the arguments to pass to git so it is never
// read as an option: a branch may be called "-x". Such names get
// --end-of-options (git 2.24+) in front; any other name is passed as is.
func NotAnOption(name string) []string {
	if strings.HasPrefix(name, "-") {
		return []string{"--end-of-options", name}
	}
	return []string{name}
}

// LocalBranchExists reports whether refs/heads/<name> exists. Unlike
// BranchExists it does not match tags, remote-tracking refs or SHAs.
func LocalBranchExists(name string) bool {
	_, err := Run("rev-parse", "--verify", "--quiet", "refs/heads/"+name)
	return err == nil
}

// BranchRef returns refs/heads/<name> when name is a local branch, otherwise
// name unchanged (a tag, a SHA or a remote-tracking ref given by the user).
// Git resolves a bare name to a tag before a branch, so without this a tag
// named like the branch would be used instead. A name starting with "-" that
// is a tag or a remote-tracking ref is returned as its full ref, so git never
// reads it as an option.
func BranchRef(name string) string {
	if LocalBranchExists(name) {
		return "refs/heads/" + name
	}
	if strings.HasPrefix(name, "-") {
		for _, prefix := range []string{"refs/tags/", "refs/remotes/"} {
			if _, err := Run("rev-parse", "--verify", "--quiet", prefix+name); err == nil {
				return prefix + name
			}
		}
	}
	return name
}

// ForcePushArgs describes the force-push protection used by
// ForcePushBranches, for dry-run output.
func ForcePushArgs() []string {
	if SupportsForceIfIncludes() {
		return []string{"--force-with-lease", "--force-if-includes"}
	}
	return []string{"--force-with-lease"}
}

// IntegratedRemoteTips returns, for each branch whose remote-tracking ref
// (refs/remotes/<remote>/<branch>) is already contained in the branch's
// local tip, the SHA of that remote tip. Call it before rewriting the
// branches, with their current heads. Pushing with an explicit lease on
// these SHAs is safe: the remote can only be overwritten if it still points
// at a commit the local branch already had.
func IntegratedRemoteTips(remote string, heads map[string]string, branches []string) map[string]string {
	prefix := "refs/remotes/" + remote + "/"
	remoteTips := make(map[string]string)
	out := RunUnchecked("for-each-ref", "--format=%(objectname) %(refname)", prefix)
	for _, line := range strings.Split(out, "\n") {
		if sha, ref, ok := strings.Cut(line, " "); ok && strings.HasPrefix(ref, prefix) {
			remoteTips[strings.TrimPrefix(ref, prefix)] = sha
		}
	}
	tips := make(map[string]string)
	for _, b := range branches {
		r, local := remoteTips[b], heads[b]
		if r == "" || local == "" {
			continue
		}
		if r == local {
			tips[b] = r
		} else if _, err := Run("merge-base", "--is-ancestor", r, local); err == nil {
			tips[b] = r
		}
	}
	return tips
}

// ForcePushBranches pushes local branches to the same names on remote in a
// single git push and returns one result per branch (nil on success).
//
// A branch listed in expect is pushed with --force-with-lease=<ref>:<sha>
// (see IntegratedRemoteTips). Every other branch uses --force-with-lease
// against its remote-tracking ref plus, on git >= 2.30, --force-if-includes.
// The lease alone is defeated by a background fetch (an IDE's auto-fetch
// moves the remote-tracking ref it checks); --force-if-includes also requires
// that the remote tip appears in the local branch's reflog, so commits pushed
// by someone else are not dropped. The explicit lease avoids depending on the
// reflog, whose old entries git expires after 90 days.
func ForcePushBranches(remote string, branches []string, expect map[string]string) map[string]error {
	results := make(map[string]error, len(branches))
	if len(branches) == 0 {
		return results
	}
	args := []string{"push", "--porcelain"}
	if SupportsForceIfIncludes() {
		args = append(args, "--force-if-includes")
	}
	for _, b := range branches {
		if sha := expect[b]; sha != "" {
			args = append(args, "--force-with-lease=refs/heads/"+b+":"+sha)
		} else {
			args = append(args, "--force-with-lease=refs/heads/"+b)
		}
	}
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
