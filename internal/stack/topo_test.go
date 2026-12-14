package stack

import (
	"strings"
	"testing"
)

func TestTopoSort(t *testing.T) {
	dir := setupStackRepo(t)
	chdir(t, dir)
	writeStackConfig(t, dir, map[string]interface{}{
		"branches": map[string]interface{}{
			"feature/a": map[string]interface{}{"parent": "main", "parent_head": "x"},
			"feature/b": map[string]interface{}{"parent": "feature/a", "parent_head": "y"},
			"feature/c": map[string]interface{}{"parent": "feature/b", "parent_head": "z"},
		},
		"metadata": map[string]interface{}{"main_branch": "main"},
	})

	// Out of order input
	result := TopoSort([]string{"feature/c", "feature/a", "main", "feature/b"})

	indexOf := func(name string) int {
		for i, n := range result {
			if n == name {
				return i
			}
		}
		return -1
	}

	for _, name := range []string{"main", "feature/a", "feature/b", "feature/c"} {
		if indexOf(name) == -1 {
			t.Fatalf("branch %q not found in result: %v", name, result)
		}
	}

	if indexOf("main") > indexOf("feature/a") {
		t.Error("main should come before feature/a")
	}
	if indexOf("feature/a") > indexOf("feature/b") {
		t.Error("feature/a should come before feature/b")
	}
	if indexOf("feature/b") > indexOf("feature/c") {
		t.Error("feature/b should come before feature/c")
	}
}

// Branches with no recorded relationship keep the order they were given in.
// Sorting them by name put "main" after "feature-a" and "feature-b", so
// gx sync rebased main onto a feature branch.
func TestTopoSortKeepsArgumentOrderForUnrelatedBranches(t *testing.T) {
	cfg := &Config{Branches: map[string]*BranchMeta{
		"B": {Parent: "A"},
	}}
	cases := []struct{ in, want []string }{
		{[]string{"main", "feature-a", "feature-b"}, []string{"main", "feature-a", "feature-b"}},
		{[]string{"main", "B", "A"}, []string{"main", "A", "B"}},
		{[]string{"zeta", "B", "alpha", "A"}, []string{"zeta", "alpha", "A", "B"}},
	}
	for _, c := range cases {
		got := TopoSortWith(cfg, c.in)
		if strings.Join(got, " ") != strings.Join(c.want, " ") {
			t.Errorf("TopoSortWith(%v) = %v, want %v", c.in, got, c.want)
		}
	}
}
