package cmd

import (
	"encoding/json"
	"errors"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"

	"github.com/mubbie/gx-cli/internal/ui"
	"github.com/spf13/pflag"
)

func gitT(t *testing.T, dir string, args ...string) string {
	t.Helper()
	c := exec.Command("git", args...)
	c.Dir = dir
	out, err := c.CombinedOutput()
	if err != nil {
		t.Fatalf("git %v: %s\n%s", args, err, out)
	}
	return strings.TrimSpace(string(out))
}

func commitFile(t *testing.T, dir, name string) {
	t.Helper()
	if err := os.WriteFile(filepath.Join(dir, name), []byte(name+"\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	gitT(t, dir, "add", name)
	gitT(t, dir, "commit", "--quiet", "-m", "add "+name)
}

func runGx(t *testing.T, dir string, args ...string) error {
	t.Helper()
	orig, _ := os.Getwd()
	if err := os.Chdir(dir); err != nil {
		t.Fatal(err)
	}
	defer os.Chdir(orig)
	resetFlags()
	ui.ResetErrorPrinted()
	rootCmd.SetArgs(args)
	err := rootCmd.Execute()
	if err == nil && ui.ErrorPrinted() {
		// The binary exits 1 in this case (see Execute).
		err = errors.New("gx " + strings.Join(args, " ") + " reported an error")
	}
	return err
}

// resetFlags restores every flag to its default. Cobra keeps parsed flag
// values on the command objects, so without this one in-process run would
// leak flags (like --no-fetch) into the next.
func resetFlags() {
	for _, c := range rootCmd.Commands() {
		c.Flags().VisitAll(func(f *pflag.Flag) {
			if sv, ok := f.Value.(pflag.SliceValue); ok {
				sv.Replace(nil)
			} else {
				f.Value.Set(f.DefValue)
			}
			f.Changed = false
		})
	}
}

// Regression for issue #4: syncing onto a root branch that is behind origin
// must not silently "succeed" against the stale local ref.
func TestSyncAbortsWhenRootIsBehindOrigin(t *testing.T) {
	base := t.TempDir()
	seed := filepath.Join(base, "seed")
	gitT(t, base, "init", "--quiet", "-b", "main", seed)
	gitT(t, seed, "config", "user.name", "Test User")
	gitT(t, seed, "config", "user.email", "test@example.com")
	commitFile(t, seed, "README.md")
	bare := filepath.Join(base, "origin.git")
	gitT(t, base, "clone", "--quiet", "--bare", seed, bare)

	local := filepath.Join(base, "local")
	other := filepath.Join(base, "other")
	for _, d := range []string{local, other} {
		gitT(t, base, "clone", "--quiet", bare, d)
		gitT(t, d, "config", "user.name", "Test User")
		gitT(t, d, "config", "user.email", "test@example.com")
	}

	// Stack feature/b on main locally.
	gitT(t, local, "checkout", "--quiet", "-b", "feature/b")
	commitFile(t, local, "b.txt")
	mainHead := gitT(t, local, "rev-parse", "main")
	cfg := map[string]any{
		"branches": map[string]any{
			"feature/b": map[string]any{"parent": "main", "parent_head": mainHead},
		},
		"metadata": map[string]any{"main_branch": "main"},
	}
	data, _ := json.Marshal(cfg)
	os.MkdirAll(filepath.Join(local, ".git", "gx"), 0o755)
	if err := os.WriteFile(filepath.Join(local, ".git", "gx", "stack.json"), data, 0o644); err != nil {
		t.Fatal(err)
	}

	// A parent PR lands on origin/main; the local clone has not fetched it.
	commitFile(t, other, "merged.txt")
	gitT(t, other, "push", "--quiet", "origin", "main")

	before := gitT(t, local, "rev-parse", "feature/b")
	if err := runGx(t, local, "sync"); err == nil || !strings.Contains(err.Error(), "behind") {
		t.Fatalf("expected stale root error, got %v", err)
	}
	if after := gitT(t, local, "rev-parse", "feature/b"); after != before {
		t.Fatalf("sync rebased feature/b onto stale main (%s -> %s)", before, after)
	}
	if _, err := exec.Command("git", "-C", local, "ls-remote", "--exit-code", "origin", "feature/b").Output(); err == nil {
		t.Fatal("sync pushed feature/b despite stale root")
	}

	// After updating main, sync picks up the merged commit.
	gitT(t, local, "fetch", "--quiet", "origin", "main:main")
	if err := runGx(t, local, "sync"); err != nil {
		t.Fatal(err)
	}
	gitT(t, local, "merge-base", "--is-ancestor", "origin/main", "feature/b")
	if cur := gitT(t, local, "rev-parse", "--abbrev-ref", "HEAD"); cur != "feature/b" {
		t.Fatalf("expected to return to feature/b, on %s", cur)
	}
}
