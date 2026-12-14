package git

import (
	"path/filepath"
	"strings"
)

// ResolveBranches resolves a branch name or glob pattern to matching branch
// names. Local branches are tried first; branches that exist only on origin
// are tried when nothing local matches. A * or ? never matches a /.
func ResolveBranches(pattern string) []string {
	// Full ref names: %(refname:short) turns a branch into "heads/<name>"
	// when a tag has the same name.
	if m := matchRefs(pattern, "refs/heads/"); len(m) > 0 {
		return m
	}
	return matchRefs(pattern, "refs/remotes/origin/")
}

func matchRefs(pattern, prefix string) []string {
	out := RunUnchecked("for-each-ref", "--format=%(refname)", prefix)
	var matches []string
	for _, ref := range strings.Split(out, "\n") {
		name, ok := strings.CutPrefix(strings.TrimSpace(ref), prefix)
		if !ok || name == "" || (prefix == "refs/remotes/origin/" && name == "HEAD") {
			continue
		}
		if name == pattern {
			return []string{name}
		}
		if matched, _ := filepath.Match(pattern, name); matched {
			matches = append(matches, name)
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
