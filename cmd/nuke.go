package cmd

import (
	"fmt"
	"strings"

	"github.com/mubbie/gx-cli/internal/git"
	"github.com/mubbie/gx-cli/internal/stack"
	"github.com/mubbie/gx-cli/internal/ui"
	"github.com/spf13/cobra"
)

func init() {
	cmd := &cobra.Command{
		Use:   "nuke <branch-or-pattern>",
		Short: "Delete branches with confidence. Removes local, remote, and tracking refs.",
		Args:  cobra.MaximumNArgs(1),
		RunE:  runNuke,
	}
	cmd.Flags().Bool("local", false, "Only delete local branch")
	cmd.Flags().Bool("dry-run", false, "Show what would be deleted")
	cmd.Flags().BoolP("yes", "y", false, "Skip confirmation")
	cmd.Flags().Bool("orphans", false, "Delete all orphaned branches from the stack")
	rootCmd.AddCommand(cmd)
}

func runNuke(cmd *cobra.Command, args []string) error {
	if err := git.EnsureRepo(); err != nil {
		ui.PrintError(err.Error())
		return nil
	}

	orphans, _ := cmd.Flags().GetBool("orphans")
	if orphans {
		return nukeOrphans(cmd)
	}

	if len(args) == 0 {
		ui.PrintError("Branch name or pattern required. Usage: gx nuke <branch>")
		return nil
	}

	pattern := args[0]
	dryRun, _ := cmd.Flags().GetBool("dry-run")
	localOnly, _ := cmd.Flags().GetBool("local")
	yes, _ := cmd.Flags().GetBool("yes")

	// Resolve branches
	branches := git.ResolveBranches(pattern)
	if len(branches) == 0 {
		ui.PrintError(fmt.Sprintf("No branches matching '%s' found.", pattern))
		return nil
	}

	current, _ := git.CurrentBranch()
	head := git.HeadBranch()
	trunk := stack.ConfiguredTrunk()

	for _, b := range branches {
		if b == current {
			ui.PrintError(fmt.Sprintf("Cannot nuke '%s': it's the current branch. Switch first.", b))
			return nil
		}
		if b == head {
			ui.PrintError(fmt.Sprintf("Cannot nuke '%s': it's the HEAD branch. Blocked for safety.", b))
			return nil
		}
		if b == trunk {
			ui.PrintError(fmt.Sprintf("Cannot nuke '%s': it's the stack's trunk (gx init --trunk). Blocked for safety.", b))
			return nil
		}
	}

	mergedSet := git.MergedBranches(head)

	if dryRun {
		var actions []string
		for _, b := range branches {
			local := git.LocalBranchExists(b)
			remote := git.RemoteBranchExists(b)
			actions = append(actions, fmt.Sprintf("  %s  Local: %v  Remote: %v  Merged: %v", ui.BranchStyle.Render(b), local, remote, mergedSet[b]))
		}
		actions = append(actions, "", fmt.Sprintf("Would delete: %s", ui.WarningStyle.Render(fmt.Sprintf("%d branches", len(branches)))))
		ui.PrintDryRun(actions)
		return nil
	}

	// Show info and warn about stack children
	hasUnmerged := false
	for _, b := range branches {
		if !mergedSet[b] {
			hasUnmerged = true
			fmt.Printf("\n  %s is %s into %s.\n", ui.BranchStyle.Render(b), ui.ErrorStyle.Bold(true).Render("NOT merged"), ui.BranchStyle.Render(head))
		}
		children := stack.Children(b)
		if len(children) > 0 {
			newParent := stack.Parent(b)
			if newParent == "" {
				newParent = head
			}
			ui.PrintWarning(fmt.Sprintf("%s has %d dependent branch(es): %s. They will be re-parented onto %s.", b, len(children), strings.Join(children, ", "), newParent))
		}
	}

	if !yes || hasUnmerged {
		if !ui.Confirm("Proceed with deletion?") {
			ui.PrintInfo("Cancelled.")
			return nil
		}
	}

	if cfg, err := stack.Load(); err == nil {
		branches = cfg.ParentsFirst(branches)
	}
	for _, b := range branches {
		flag := "-d"
		if !mergedSet[b] {
			flag = "-D"
		}
		if git.LocalBranchExists(b) {
			if _, err := git.Run("branch", flag, "--", b); err != nil {
				// Keep the remote copy and the stack entry: the branch still exists.
				ui.PrintError(fmt.Sprintf("Failed to delete local branch %s: %s", b, err))
				continue
			}
			ui.PrintSuccess(fmt.Sprintf("Deleted local branch %s", b))
		}
		if !localOnly && git.RemoteBranchExists(b) {
			// A successful push --delete also removes the tracking ref. Only drop
			// the tracking ref by hand when the remote branch is already gone, so
			// a failed push (offline, no permission) leaves it in place.
			if _, err := git.Run("push", "origin", "--delete", "refs/heads/"+b); err == nil {
				ui.PrintSuccess(fmt.Sprintf("Deleted remote branch origin/%s", b))
			} else if strings.Contains(err.Error(), "remote ref does not exist") {
				git.Run("branch", "-dr", "--", "origin/"+b)
				ui.PrintSuccess(fmt.Sprintf("Deleted stale remote tracking ref origin/%s", b))
			} else {
				ui.PrintError(fmt.Sprintf("Failed to delete remote branch %s: %s", b, err))
			}
		}
		if err := stack.RemoveBranch(b); err != nil {
			ui.PrintWarning(fmt.Sprintf("Failed to update stack config: %s", err))
		}
	}
	return nil
}

func nukeOrphans(cmd *cobra.Command) error {
	dryRun, _ := cmd.Flags().GetBool("dry-run")
	yes, _ := cmd.Flags().GetBool("yes")

	tree := stack.BuildTree()
	if len(tree.Orphans) == 0 {
		ui.PrintInfo("No orphaned branches found.")
		return nil
	}

	fmt.Println()
	fmt.Println(ui.BoldStyle.Render("Orphaned branches:"))
	for _, o := range tree.Orphans {
		fmt.Println("  " + ui.BranchStyle.Render(o.Name))
	}
	fmt.Println()

	if dryRun {
		fmt.Printf("%s would delete %d orphaned branches.\n", ui.WarningStyle.Render("DRY RUN"), len(tree.Orphans))
		return nil
	}

	if !yes {
		if !ui.Confirm(fmt.Sprintf("Delete %d orphaned branches?", len(tree.Orphans))) {
			ui.PrintInfo("Cancelled.")
			return nil
		}
	}

	for _, o := range tree.Orphans {
		if _, err := git.Run("branch", "-D", "--", o.Name); err != nil {
			ui.PrintError(fmt.Sprintf("Failed to delete %s: %s", o.Name, err))
		} else {
			ui.PrintSuccess(fmt.Sprintf("Deleted %s", o.Name))
			stack.RemoveBranch(o.Name)
		}
	}
	return nil
}
