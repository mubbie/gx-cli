package git

import "strings"

// Graph holds the commits reachable from a set of tips but not from one
// excluded commit (a stack's root), with their parents. It answers the
// ancestry and commit-count questions sync asks about every branch of a
// stack from one `git rev-list` instead of a git call per branch.
type Graph struct {
	exclude string
	parents map[string][]string
	reach   map[string]*reachSet
}

// reachSet is everything reachable from one commit inside the graph, plus
// the parents just outside it.
type reachSet struct {
	inside map[string]bool
	edge   map[string]bool
}

// LoadGraph loads the commits reachable from tips but not from exclude.
func LoadGraph(tips []string, exclude string) *Graph {
	g := &Graph{exclude: exclude, parents: map[string][]string{}, reach: map[string]*reachSet{}}
	args := []string{"rev-list", "--parents"}
	for _, t := range tips {
		if t != "" {
			args = append(args, t)
		}
	}
	if len(args) == 2 {
		return g
	}
	if exclude != "" {
		args = append(args, "^"+exclude)
	}
	out, err := Run(args...)
	if err != nil {
		return g
	}
	for _, line := range strings.Split(out, "\n") {
		if f := strings.Fields(line); len(f) > 0 {
			g.parents[f[0]] = f[1:]
		}
	}
	return g
}

func (g *Graph) reachFrom(c string) *reachSet {
	if r, ok := g.reach[c]; ok {
		return r
	}
	r := &reachSet{inside: map[string]bool{}, edge: map[string]bool{}}
	stack := []string{c}
	for len(stack) > 0 {
		cur := stack[len(stack)-1]
		stack = stack[:len(stack)-1]
		if r.inside[cur] {
			continue
		}
		r.inside[cur] = true
		for _, p := range g.parents[cur] {
			if _, ok := g.parents[p]; ok {
				stack = append(stack, p)
			} else {
				r.edge[p] = true
			}
		}
	}
	g.reach[c] = r
	return r
}

// IsAncestor reports whether a is an ancestor of (or equal to) b, asking git
// only when the graph can't tell.
func (g *Graph) IsAncestor(a, b string) bool {
	if a == "" || b == "" {
		return false
	}
	if a == b {
		return true
	}
	if _, ok := g.parents[b]; !ok {
		return IsAncestor(a, b)
	}
	r := g.reachFrom(b)
	if r.inside[a] || r.edge[a] {
		return true
	}
	// Every path from b down to a commit inside the graph stays inside it,
	// so the walk has seen it if it is there.
	if _, ok := g.parents[a]; ok {
		return false
	}
	return IsAncestor(a, b)
}

// CountNew returns the number of commits in base..tip that the excluded
// commit doesn't contain. That is the full count when base contains the
// excluded commit, and never more than it otherwise. tip must have been one
// of the tips the graph was loaded with (or reachable from one); anything
// else is counted by git.
func (g *Graph) CountNew(base, tip string) int {
	if _, ok := g.parents[tip]; !ok {
		if tip == g.exclude || (tip != "" && g.exclude != "" && IsAncestor(tip, g.exclude)) {
			return 0
		}
		return CountCommits(base, tip)
	}
	in := g.reachFrom(tip).inside
	var drop map[string]bool
	if _, ok := g.parents[base]; ok {
		drop = g.reachFrom(base).inside
	}
	n := 0
	for c := range in {
		if !drop[c] {
			n++
		}
	}
	if drop == nil && base != "" && base != g.exclude {
		// base is outside the graph. If the excluded commit contains it,
		// none of the graph's commits are in base and n is right; if base
		// is somewhere else entirely it may contain some, so ask git.
		return min(n, CountCommits(base, tip))
	}
	return n
}
