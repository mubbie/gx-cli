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

// ForkPoint returns the commit after which branch's own commits start, given
// the tip its parent had before anything was rebased and the parent_head gx
// recorded when the branch was last stacked, synced or retargeted.
//
// Both candidates count only if the branch still contains them, and the
// newer one wins: parent_head is newer when the parent was reset or when
// nuke or sweep re-parented the branch after its parent's work landed, the
// parent's tip is newer once the branch has picked up later parent commits.
// exact is false when the branch contains neither (the parent was amended
// or rebased and nothing was recorded); the result is then the merge base
// with the parent, or "" if that is unknown too.
func ForkPoint(branchTip, oldParentTip, parentHead string) (fork string, exact bool) {
	return ForkPointWith(IsAncestor, branchTip, oldParentTip, parentHead)
}

// ForkPointWith is ForkPoint with the ancestry check supplied, such as a
// Graph's IsAncestor.
func ForkPointWith(isAncestor func(a, b string) bool, branchTip, oldParentTip, parentHead string) (fork string, exact bool) {
	tipOK := isAncestor(oldParentTip, branchTip)
	headOK := parentHead != "" && parentHead != oldParentTip && isAncestor(parentHead, branchTip)
	switch {
	case tipOK && headOK:
		if isAncestor(parentHead, oldParentTip) {
			return oldParentTip, true
		}
		return parentHead, true
	case tipOK:
		return oldParentTip, true
	case headOK:
		return parentHead, true
	}
	if oldParentTip == "" {
		return "", false
	}
	mb, _ := MergeBase(branchTip, oldParentTip)
	return mb, false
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
