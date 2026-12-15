package git

import (
	"strconv"
	"strings"
)

// IsAncestor reports whether commit a is an ancestor of (or equal to) b.
func IsAncestor(a, b string) bool {
	if a == "" || b == "" {
		return false
	}
	_, err := Run("merge-base", "--is-ancestor", a, b)
	return err == nil
}

// CountCommits returns the number of commits in base..tip.
func CountCommits(base, tip string) int {
	out, err := Run("rev-list", "--count", base+".."+tip)
	if err != nil {
		return -1
	}
	n, err := strconv.Atoi(out)
	if err != nil {
		return -1
	}
	return n
}

// Integrated reports whether tip's work has landed in upstream: tip is an
// ancestor of upstream, every commit of tip is in upstream as an equivalent
// patch (a rebase merge or cherry-picks, as `git cherry` sees them), or the
// whole range is there as one commit (a squash merge).
func Integrated(upstream, tip string) bool {
	if IsAncestor(tip, upstream) {
		return true
	}
	if out, err := Run("cherry", upstream, tip); err == nil && !strings.Contains("\n"+out, "\n+") {
		return true
	}
	mb, err := MergeBase(upstream, tip)
	if err != nil {
		return false
	}
	// Squash the range into a throwaway commit and look for its patch.
	squash, err := Run("-c", "user.name=gx", "-c", "user.email=gx@localhost",
		"commit-tree", tip+"^{tree}", "-p", mb, "-m", "squash")
	if err != nil {
		return false
	}
	out, err := Run("cherry", upstream, squash)
	return err == nil && strings.HasPrefix(out, "-")
}

// ForkPoint returns the commit after which a branch's own commits start: its
// parent's tip if the branch contains it, otherwise the merge base of the two,
// or "" when they have no common history. isAncestor is IsAncestor, or a
// Graph's.
func ForkPoint(isAncestor func(a, b string) bool, branchTip, parentTip string) string {
	if isAncestor(parentTip, branchTip) {
		return parentTip
	}
	mb, _ := MergeBase(branchTip, parentTip)
	return mb
}

// WorktreeBranches maps each branch checked out in a worktree other than the
// current one to that worktree's path.
func WorktreeBranches() map[string]string {
	current, _ := Run("symbolic-ref", "-q", "HEAD")
	res := make(map[string]string)
	path := ""
	for _, line := range strings.Split(RunUnchecked("worktree", "list", "--porcelain"), "\n") {
		if p, ok := strings.CutPrefix(line, "worktree "); ok {
			path = p
		} else if ref, ok := strings.CutPrefix(line, "branch "); ok && ref != current {
			res[strings.TrimPrefix(ref, "refs/heads/")] = path
		}
	}
	return res
}

// RebaseArgs returns `rebase` plus --no-update-refs where git supports it, so
// a user's rebase.updateRefs setting can't make a single-branch rebase move
// other branches as well.
func RebaseArgs(args ...string) []string {
	out := []string{"rebase"}
	if SupportsUpdateRefs() {
		out = append(out, "--no-update-refs")
	}
	if n := len(args); n > 0 {
		// The branch to rebase comes last; keep a "-x" branch from being read as an option.
		return append(append(out, args[:n-1]...), NotAnOption(args[n-1])...)
	}
	return append(out, args...)
}
