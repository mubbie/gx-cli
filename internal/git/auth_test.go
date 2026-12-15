package git

import (
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"
)

// isolateCredentials keeps the user's credential helpers and askpass
// programs out of a test, so git can only get a password by prompting.
func isolateCredentials(t *testing.T) {
	t.Helper()
	t.Setenv("GIT_CONFIG_NOSYSTEM", "1")
	t.Setenv("GIT_CONFIG_GLOBAL", t.TempDir()+"/gitconfig")
	t.Setenv("GIT_ASKPASS", "")
	t.Setenv("SSH_ASKPASS", "")
	t.Setenv("GIT_TERMINAL_PROMPT", "")
}

// A remote that asks for a password must make git fail at once with a hint,
// not wait for a username nobody can type.
func TestRunFailsFastOnPasswordPrompt(t *testing.T) {
	isolateCredentials(t)
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("WWW-Authenticate", `Basic realm="test"`)
		w.WriteHeader(http.StatusUnauthorized)
	}))
	defer srv.Close()

	start := time.Now()
	_, err := Run("ls-remote", srv.URL+"/repo.git")
	if err == nil {
		t.Fatal("ls-remote against a 401 remote succeeded")
	}
	if !strings.Contains(err.Error(), "terminal prompts disabled") || !strings.Contains(err.Error(), authHint) {
		t.Fatalf("error does not explain the missing credentials:\n%s", err)
	}
	if d := time.Since(start); d > 20*time.Second {
		t.Fatalf("git took %s to fail", d)
	}

	out, err := RunCombined("ls-remote", srv.URL+"/repo.git")
	if err == nil || !strings.Contains(out, authHint) {
		t.Fatalf("RunCombined output lacks the hint: %q", out)
	}
}

// gx never wants an editor: a git command that would open one must not wait.
func TestRunNeverOpensAnEditor(t *testing.T) {
	dir := setupTestRepo(t)
	chdir(t, dir)
	t.Setenv("GIT_EDITOR", "sh -c 'sleep 60'")
	t.Setenv("VISUAL", "sh -c 'sleep 60'")
	t.Setenv("EDITOR", "sh -c 'sleep 60'")
	start := time.Now()
	if _, err := Run("commit", "--amend"); err != nil {
		t.Fatalf("commit --amend: %v", err)
	}
	if d := time.Since(start); d > 20*time.Second {
		t.Fatalf("git waited %s for an editor", d)
	}
}
