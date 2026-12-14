package stack

import (
	"os/exec"
	"strings"
	"testing"
)

func TestRemoveBranchReparentsChildren(t *testing.T) {
	cfg := &Config{
		Branches: map[string]*BranchMeta{
			"A": {Parent: "main"},
			"B": {Parent: "A", ParentHead: "abc"},
			"C": {Parent: "A"},
			"D": {Parent: "B"},
		},
		Meta: Metadata{MainBranch: "main"},
	}
	cfg.removeBranch("A", nil)
	if _, ok := cfg.Branches["A"]; ok {
		t.Fatal("A still present")
	}
	for _, name := range []string{"B", "C"} {
		if got := cfg.ParentOf(name); got != "main" {
			t.Fatalf("%s parent = %q, want main", name, got)
		}
	}
	if cfg.ParentHeadOf("B") != "abc" {
		t.Fatal("parent_head should be kept so retarget can still drop A's commits")
	}
	if cfg.ParentOf("D") != "B" {
		t.Fatal("grandchildren must be untouched")
	}
}

func TestRemoveUntrackedRootReparentsOntoTrunk(t *testing.T) {
	cfg := &Config{
		Branches: map[string]*BranchMeta{"B": {Parent: "A"}},
		Meta:     Metadata{MainBranch: "main"},
	}
	cfg.removeBranch("A", nil)
	if cfg.ParentOf("B") != "main" {
		t.Fatalf("B parent = %q", cfg.ParentOf("B"))
	}
}

func TestCleanDeletedKeepsDescendants(t *testing.T) {
	dir := setupStackRepo(t)
	chdir(t, dir)
	for _, b := range []string{"A", "B", "C"} {
		if out, err := exec.Command("git", "branch", b).CombinedOutput(); err != nil {
			t.Fatalf("%s: %s", err, out)
		}
	}
	writeStackConfig(t, dir, map[string]interface{}{
		"branches": map[string]interface{}{
			"A": map[string]interface{}{"parent": "main", "parent_head": ""},
			"B": map[string]interface{}{"parent": "A", "parent_head": ""},
			"C": map[string]interface{}{"parent": "B", "parent_head": ""},
		},
		"metadata": map[string]interface{}{"main_branch": "main"},
	})
	if out, err := exec.Command("git", "branch", "-D", "A", "B").CombinedOutput(); err != nil {
		t.Fatalf("%s: %s", err, out)
	}
	if err := CleanDeleted(); err != nil {
		t.Fatal(err)
	}
	cfg, err := Load()
	if err != nil {
		t.Fatal(err)
	}
	if len(cfg.Branches) != 1 || cfg.ParentOf("C") != "main" {
		t.Fatalf("got %+v", cfg.Branches)
	}
}

func TestRemoveBranchMovesParentHeadBackWhenWorkDidNotLand(t *testing.T) {
	cfg := &Config{
		Branches: map[string]*BranchMeta{
			"A": {Parent: "main", ParentHead: "main0"},
			"B": {Parent: "A", ParentHead: "atip"},
			"C": {Parent: "A", ParentHead: "atip"},
		},
		Meta: Metadata{MainBranch: "main"},
	}
	cfg.removeBranch("A", func(parent, sha string) bool {
		if parent != "main" || sha != "atip" {
			t.Fatalf("landed(%q, %q)", parent, sha)
		}
		return false
	})
	for _, name := range []string{"B", "C"} {
		if got := cfg.ParentHeadOf(name); got != "main0" {
			t.Fatalf("%s parent_head = %q, want main0 so it keeps A's commits", name, got)
		}
	}

	cfg = &Config{
		Branches: map[string]*BranchMeta{
			"A": {Parent: "main", ParentHead: "main0"},
			"B": {Parent: "A", ParentHead: "atip"},
		},
		Meta: Metadata{MainBranch: "main"},
	}
	cfg.removeBranch("A", func(string, string) bool { return true })
	if got := cfg.ParentHeadOf("B"); got != "atip" {
		t.Fatalf("landed: parent_head = %q, want atip", got)
	}
}

func TestCycleFrom(t *testing.T) {
	cfg := &Config{
		Branches: map[string]*BranchMeta{
			"A": {Parent: "B"},
			"B": {Parent: "C"},
			"C": {Parent: "A"},
			"D": {Parent: "A"},
			"E": {Parent: "main"},
		},
		Meta: Metadata{MainBranch: "main"},
	}
	if got := strings.Join(cfg.CycleFrom("D"), " -> "); got != "A -> B -> C -> A" {
		t.Fatalf("CycleFrom(D) = %q", got)
	}
	if got := cfg.CycleFrom("E"); got != nil {
		t.Fatalf("CycleFrom(E) = %v", got)
	}
}
