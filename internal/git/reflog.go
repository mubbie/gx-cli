package git

import (
	"crypto/sha256"
	"encoding/hex"
	"fmt"
	"strconv"
	"strings"
)

// ReflogEntry is one move of a branch: the commit it was put on, and the
// time and message git recorded for it.
type ReflogEntry struct {
	SHA     string
	Time    string
	Message string
}

// FinishedRebase reports whether the entry is git finishing a rebase of
// branch onto the commit onto. Git words it "rebase (finish): refs/heads/B
// onto <commit>", older versions "rebase finished: ...".
func (e ReflogEntry) FinishedRebase(branch, onto string) bool {
	return strings.Contains(e.Message, "finish") && strings.HasSuffix(e.Message, ": refs/heads/"+branch+" onto "+onto)
}

// Reflog returns the recorded moves of a local branch, oldest first, or
// nothing when git keeps no reflog for it.
func Reflog(branch string) []ReflogEntry {
	// %gd with a date format holds the time instead of a number that changes
	// with every move.
	out, err := Run("log", "-g", "--no-show-signature", "--date=raw", "--format=%H%x09%gd%x09%gs", "refs/heads/"+branch, "--")
	if err != nil || out == "" {
		return nil
	}
	lines := strings.Split(out, "\n")
	log := make([]ReflogEntry, 0, len(lines))
	for i := len(lines) - 1; i >= 0; i-- {
		f := strings.SplitN(lines[i], "\t", 3)
		if len(f) < 2 {
			return nil
		}
		e := ReflogEntry{SHA: f[0], Time: f[1][strings.LastIndex(f[1], "@{")+1:]}
		if len(f) == 3 {
			e.Message = f[2]
		}
		log = append(log, e)
	}
	return log
}

// ReflogMark identifies a reflog as it is now: how many entries it has and a
// hash of them, or "" for an empty one.
func ReflogMark(log []ReflogEntry) string {
	if len(log) == 0 {
		return ""
	}
	h := sha256.New()
	for _, e := range log {
		fmt.Fprintf(h, "%s\t%s\t%s\n", e.SHA, e.Time, e.Message)
	}
	return fmt.Sprintf("%d:%s", len(log), hex.EncodeToString(h.Sum(nil)))
}

// ReflogContinues returns how many entries log had when mark was taken if it
// still starts with exactly those, and 0 if it doesn't: the branch was
// deleted and made again, another one was renamed to its name, or git
// expired old entries.
func ReflogContinues(log []ReflogEntry, mark string) int {
	count, _, _ := strings.Cut(mark, ":")
	n, err := strconv.Atoi(count)
	if err != nil || n <= 0 || n > len(log) || ReflogMark(log[:n]) != mark {
		return 0
	}
	return n
}
