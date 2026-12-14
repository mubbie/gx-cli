package cmd

import (
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"time"

	"github.com/mubbie/gx-cli/internal/git"
	"github.com/mubbie/gx-cli/internal/ui"
	"github.com/spf13/cobra"
)

const (
	undoMergeConflict = "merge_conflict"
	undoRebase        = "rebase"
	undoCherryPick    = "cherry_pick"
	undoStage         = "stage"
	undoAmend         = "amend"
	undoMergeCommit   = "merge_commit"
	undoCommit        = "commit"
)

func init() {
	undoCmd := &cobra.Command{
		Use:   "undo",
		Short: "Smart undo. Detects the last git action and reverses it.",
		RunE:  runUndo,
	}
	undoCmd.Flags().Bool("dry-run", false, "See what would be undone")
	undoCmd.Flags().Bool("history", false, "Show undo/redo history")
	rootCmd.AddCommand(undoCmd)

	rootCmd.AddCommand(&cobra.Command{
		Use:   "redo",
		Short: "Redo the last undo",
		RunE:  runRedo,
	})
}

type undoState struct {
	Type      string
	Desc      string
	Command   string   // shown to the user
	Args      []string // git arguments actually run
	ActionMsg string
}

func newUndoState(typ, desc, actionMsg string, args ...string) *undoState {
	return &undoState{Type: typ, Desc: desc, Command: "git " + strings.Join(args, " "), Args: args, ActionMsg: actionMsg}
}

func detectUndoState() *undoState {
	gitDir, err := git.GitDir()
	if err != nil {
		return nil
	}

	// Priority 1: Merge conflict
	if git.FileExists(filepath.Join(gitDir, git.MergeHeadPath)) {
		return newUndoState(undoMergeConflict, "merge conflict in progress", "Abort the merge. Returns to pre-merge state.", "merge", "--abort")
	}

	// Priority 2: Rebase
	if git.DirExists(filepath.Join(gitDir, git.RebaseMergePath)) || git.DirExists(filepath.Join(gitDir, git.RebaseApplyPath)) {
		return newUndoState(undoRebase, "rebase in progress", "Abort the rebase. Returns to pre-rebase state.", "rebase", "--abort")
	}

	if git.FileExists(filepath.Join(gitDir, git.CherryPickHeadPath)) {
		return newUndoState(undoCherryPick, "cherry-pick in progress", "Abort the cherry-pick. Returns to pre-cherry-pick state.", "cherry-pick", "--abort")
	}

	// Priority 3: Staged files
	staged := git.RunUnchecked("diff", "--cached", "--name-only")
	if staged != "" {
		count := len(strings.Split(staged, "\n"))
		return newUndoState(undoStage, fmt.Sprintf("%d staged file%s", count, ui.Plural(count)), "Unstage all files. Changes stay in your working tree.", "reset", "-q", "HEAD")
	}

	// Priority 4: the newest reflog entry of the current branch (of HEAD when
	// detached). Only that entry describes the commit HEAD points at now:
	// older entries may belong to other branches (checkouts are logged in
	// HEAD's reflog), so resetting to them would move this branch somewhere
	// unrelated.
	ref, short := "HEAD", "HEAD"
	if branch, err := git.CurrentBranch(); err == nil {
		ref, short = "refs/heads/"+branch, branch
	}
	action := strings.ToLower(git.RunUnchecked("reflog", "show", "--format=%gs", "-n", "1", ref, "--"))
	isCommit := strings.HasPrefix(action, "commit")
	isMerge := strings.HasPrefix(action, "merge ")
	if (!isCommit && !isMerge) || strings.HasPrefix(action, "commit (initial)") {
		return nil
	}
	_, shortHash, msg, _, date := git.LastCommit()
	if shortHash == "" {
		return nil
	}
	// Check for an amend first: amending a merge commit leaves a commit with
	// two parents, and undoing that must restore the merge as it was before
	// the amend, not drop the merge.
	if strings.HasPrefix(action, "commit (amend)") {
		return &undoState{undoAmend, "amended commit", "git reset --soft " + short + "@{1}",
			[]string{"reset", "--soft", ref + "@{1}"}, "Restore pre-amend state. Your changes will be preserved."}
	}
	parents := strings.Fields(git.RunUnchecked("rev-list", "--parents", "-n", "1", "HEAD"))
	if len(parents) > 2 {
		return newUndoState(undoMergeCommit, fmt.Sprintf("merge commit \"%s\" (%s)", msg, shortHash),
			"Reset to before the merge commit. Uncommitted changes are kept; git refuses if they would be overwritten.",
			"reset", "--keep", "HEAD~1")
	}
	if isMerge || len(parents) < 2 {
		// A fast-forward merge or a root commit: there is no single commit to drop.
		return nil
	}
	return newUndoState(undoCommit, fmt.Sprintf("commit \"%s\" (%s, %s)", msg, shortHash, git.TimeAgo(date)),
		"Soft reset to previous commit. Your changes will be preserved in staging.", "reset", "--soft", "HEAD~1")
}

func runUndo(cmd *cobra.Command, args []string) error {
	if err := git.EnsureRepo(); err != nil {
		ui.PrintError(err.Error())
		return nil
	}

	history, _ := cmd.Flags().GetBool("history")
	if history {
		showUndoHistory()
		return nil
	}

	state := detectUndoState()
	if state == nil {
		ui.PrintInfo("Nothing to undo.")
		return nil
	}

	dryRun, _ := cmd.Flags().GetBool("dry-run")

	fmt.Println()
	fmt.Printf("%s %s\n", ui.BoldStyle.Render("Detected:"), state.Desc)
	fmt.Println()
	fmt.Printf("  %s  %s\n", ui.LabelStyle.Render("Action:"), state.ActionMsg)
	fmt.Printf("  %s  %s\n", ui.LabelStyle.Render("Command:"), ui.DimStyle.Render(state.Command))

	if dryRun {
		ui.PrintDryRun([]string{
			"Would run: " + state.Command,
			"Result:    " + state.ActionMsg,
		})
		return nil
	}

	if !ui.Confirm("Proceed with undo?") {
		ui.PrintInfo("Cancelled.")
		return nil
	}

	preRef := git.RunUnchecked("rev-parse", "HEAD")
	indexTree := ""
	if state.Type == undoStage {
		// Remember the exact index so redo can restore it.
		indexTree = git.RunUnchecked("write-tree")
	}

	if _, err := git.Run(state.Args...); err != nil {
		ui.PrintError(fmt.Sprintf("Undo failed: %s", err))
		return nil
	}

	postRef := git.RunUnchecked("rev-parse", "HEAD")
	saveUndoHistory(undoEntry{
		Action:    state.Type,
		Desc:      "Undo " + state.Desc,
		Command:   state.Command,
		PreRef:    preRef,
		PostRef:   postRef,
		IndexTree: indexTree,
	})

	fmt.Println()
	switch state.Type {
	case undoStage:
		ui.PrintSuccess("Unstaged files. Your changes are preserved in the working tree.")
	case undoCommit:
		ui.PrintSuccess("Undone. Your changes from that commit are now staged.")
		ui.PrintInfo("Run `gx redo` to reverse this.")
	case undoMergeConflict:
		ui.PrintSuccess("Merge aborted. Working tree restored to pre-merge state.")
	case undoRebase:
		ui.PrintSuccess("Rebase aborted. Working tree restored to pre-rebase state.")
	case undoCherryPick:
		ui.PrintSuccess("Cherry-pick aborted.")
	case undoAmend:
		ui.PrintSuccess("Restored pre-amend state.")
	case undoMergeCommit:
		ui.PrintSuccess("Merge commit undone.")
	default:
		ui.PrintSuccess("Undone.")
	}
	return nil
}

func runRedo(cmd *cobra.Command, args []string) error {
	if err := git.EnsureRepo(); err != nil {
		ui.PrintError(err.Error())
		return nil
	}

	entries := loadUndoHistory()
	if len(entries) == 0 {
		ui.PrintInfo("Nothing to redo.")
		return nil
	}

	var last *undoEntry
	for i := len(entries) - 1; i >= 0; i-- {
		if !entries[i].Undone {
			last = &entries[i]
			break
		}
	}
	if last == nil {
		ui.PrintInfo("Nothing to redo.")
		return nil
	}

	currentHead := git.RunUnchecked("rev-parse", "HEAD")
	if last.PostRef != "" && currentHead != last.PostRef {
		ui.PrintError("Cannot redo. Repo state has changed since last undo.")
		fmt.Printf("  Expected HEAD at %s, but found %s.\n", safeShort(last.PostRef, 7), safeShort(currentHead, 7))
		ui.PrintInfo("Use `gx undo --history` to review past actions.")
		return nil
	}

	if last.Action == undoMergeConflict || last.Action == undoRebase || last.Action == undoCherryPick {
		ui.PrintInfo("An aborted merge, rebase or cherry-pick can't be redone. Start it again with git.")
		return nil
	}
	if last.PreRef == "" {
		ui.PrintError("Cannot redo. No pre-state reference found.")
		return nil
	}

	fmt.Println()
	fmt.Printf("%s %s\n", ui.BoldStyle.Render("Redoing:"), last.Desc)

	if !ui.Confirm("Proceed with redo?") {
		ui.PrintInfo("Cancelled.")
		return nil
	}

	// None of these touch uncommitted changes in the working tree: --soft
	// leaves it alone, --keep refuses instead of overwriting local edits, and
	// read-tree only replaces the index.
	var redoArgs []string
	switch {
	case last.Action == undoStage && last.IndexTree != "":
		redoArgs = []string{"read-tree", last.IndexTree}
	case last.Action == undoStage:
		redoArgs = []string{"add", "-A"}
	case last.Action == undoMergeCommit:
		redoArgs = []string{"reset", "--keep", last.PreRef}
	default:
		redoArgs = []string{"reset", "--soft", last.PreRef}
	}
	if _, err := git.Run(redoArgs...); err != nil {
		ui.PrintError(fmt.Sprintf("Redo failed: %s", err))
		return nil
	}

	last.Undone = true
	saveUndoEntries(entries)

	fmt.Println()
	ui.PrintSuccess("Redone.")
	return nil
}

// Undo history persistence

type undoEntry struct {
	Timestamp string `json:"timestamp"`
	Action    string `json:"action_detected"`
	Desc      string `json:"description"`
	Command   string `json:"undo_command"`
	PreRef    string `json:"pre_state_ref"`
	PostRef   string `json:"post_state_ref"`
	IndexTree string `json:"index_tree,omitempty"`
	Undone    bool   `json:"undone"`
}

func undoHistoryPath() string {
	// Undo history tracks HEAD movements, which are per-worktree.
	gitDir, err := git.GitDir()
	if err != nil {
		return ""
	}
	return filepath.Join(gitDir, "gx", "undo_history.json")
}

func loadUndoHistory() []undoEntry {
	path := undoHistoryPath()
	if path == "" {
		return nil
	}
	data, err := os.ReadFile(path)
	if err != nil {
		return nil
	}
	var wrapper struct {
		Entries []undoEntry `json:"entries"`
	}
	if json.Unmarshal(data, &wrapper) != nil {
		return nil
	}
	return wrapper.Entries
}

func saveUndoEntries(entries []undoEntry) {
	path := undoHistoryPath()
	if path == "" {
		return
	}
	if err := os.MkdirAll(filepath.Dir(path), 0o755); err != nil {
		return
	}
	if len(entries) > 50 {
		entries = entries[len(entries)-50:]
	}
	data, err := json.MarshalIndent(map[string]any{"entries": entries}, "", "  ")
	if err != nil {
		return
	}
	tmp := path + ".tmp"
	if err := os.WriteFile(tmp, data, 0o644); err != nil {
		return
	}
	os.Rename(tmp, path)
}

func saveUndoHistory(entry undoEntry) {
	entry.Timestamp = time.Now().UTC().Format(time.RFC3339)
	saveUndoEntries(append(loadUndoHistory(), entry))
}

func safeShort(s string, n int) string {
	if len(s) < n {
		return s
	}
	return s[:n]
}

func showUndoHistory() {
	entries := loadUndoHistory()
	if len(entries) == 0 {
		ui.PrintInfo("No undo/redo history.")
		return
	}

	fmt.Println()
	fmt.Println(ui.BoldStyle.Render("Undo/Redo History (last 10):"))
	fmt.Println()

	start := 0
	if len(entries) > 10 {
		start = len(entries) - 10
	}

	var rows [][]string
	num := 1
	for i := len(entries) - 1; i >= start; i-- {
		e := entries[i]
		status := "active"
		if e.Undone {
			status = "redone"
		}
		rows = append(rows, []string{fmt.Sprintf("%d", num), git.TimeAgo(e.Timestamp), e.Action, e.Desc, status})
		num++
	}
	ui.PrintTable([]string{"#", "Time", "Action", "Description", "Status"}, rows, "")
}
