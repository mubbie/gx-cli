package git

import (
	"path/filepath"
	"strings"
)

// ResolveBranches resolves a branch name or glob pattern to matching branch names.
func ResolveBranches(pattern string) []string {
	// Full ref names: %(refname:short) turns a branch into "heads/<name>"
	// when a tag has the same name.
	out := RunUnchecked("for-each-ref", "--format=%(refname)", "refs/heads/")
	seen := make(map[string]bool)
	var all []string
	for _, ref := range strings.Split(out, "\n") {
		b, ok := strings.CutPrefix(strings.TrimSpace(ref), "refs/heads/")
		if ok && b != "" {
			all = append(all, b)
			seen[b] = true
		}
	}

	// Also check remote-only branches
	remoteOut := RunUnchecked("for-each-ref", "--format=%(refname)", "refs/remotes/origin/")
	for _, ref := range strings.Split(remoteOut, "\n") {
		name, ok := strings.CutPrefix(strings.TrimSpace(ref), "refs/remotes/origin/")
		if !ok || name == "" || name == "HEAD" || seen[name] {
			continue
		}
		all = append(all, name)
		seen[name] = true
	}

	// Exact match
	for _, b := range all {
		if b == pattern {
			return []string{b}
		}
	}

	// Glob match
	var matches []string
	for _, b := range all {
		if matched, _ := filepath.Match(pattern, b); matched {
			matches = append(matches, b)
		}
	}
	return matches
}

// MergedBranches returns a set of branches merged into the given branch.
//
// It uses --format so the "* " (current) and "+ " (checked out in another
// worktree) markers of the default output never leak into branch names.
func MergedBranches(into string) map[string]bool {
	out := RunUnchecked("for-each-ref", "--merged", "refs/heads/"+into, "--format=%(refname)", "refs/heads/")
	set := make(map[string]bool)
	for _, line := range strings.Split(out, "\n") {
		if name, ok := strings.CutPrefix(strings.TrimSpace(line), "refs/heads/"); ok && name != "" {
			set[name] = true
		}
	}
	return set
}
