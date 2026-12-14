package cmd

import (
	"fmt"
	"os/exec"

	"github.com/mubbie/gx-cli/internal/git"
	"github.com/mubbie/gx-cli/internal/stack"
	"github.com/mubbie/gx-cli/internal/ui"
	"github.com/spf13/cobra"
)

func init() {
	cmd := &cobra.Command{
		Use:   "retarget [branch] <new-target>",
		Short: "Rebase a branch onto a new base and update stack config",
		Args:  cobra.RangeArgs(1, 2),
		RunE:  runRetarget,
	}
	cmd.Flags().Bool("dry-run", false, "Show what would happen")
	rootCmd.AddCommand(cmd)
}

func runRetarget(cmd *cobra.Command, args []string) error {
	if err := git.EnsureRepo(); err != nil {
		ui.PrintError(err.Error())
		return nil
	}

	var branch, newTarget string
	if len(args) == 2 {
		branch = args[0]
		newTarget = args[1]
	} else if len(args) == 1 {
		var err error
		branch, err = git.CurrentBranch()
		if err != nil {
			ui.PrintError(err.Error())
			return nil
		}
		newTarget = args[0]
	}

	if !git.BranchExists(branch) {
		ui.PrintError(fmt.Sprintf("Branch '%s' does not exist.", branch))
		return nil
	}
	if !git.BranchExists(newTarget) {
		ui.PrintError(fmt.Sprintf("Target branch '%s' does not exist.", newTarget))
		return nil
	}

	if newTarget == branch {
		ui.PrintError("A branch can't be retargeted onto itself.")
		return nil
	}
	cfg, err := stack.Load()
	if err != nil {
		ui.PrintError(err.Error())
		return nil
	}
	for _, d := range cfg.DescendantsOf(branch) {
		if d == newTarget {
			ui.PrintError(fmt.Sprintf("%s is stacked on %s. Retargeting onto it would create a cycle.", newTarget, branch))
			return nil
		}
	}

	// Find old parent
	oldParent := cfg.ParentOf(branch)
	oldParentRef := cfg.ParentHeadOf(branch)
	if oldParentRef == "" {
		oldParentRef = oldParent
	}
	if oldParentRef == "" {
		mb, err := git.MergeBase(branch, newTarget)
		if err != nil {
			ui.PrintError(fmt.Sprintf("Cannot determine old parent for %s.", branch))
			return nil
		}
		oldParentRef = mb
		oldParent = mb
		ui.PrintWarning(fmt.Sprintf("No saved parent for %s. Using merge-base.", branch))
	}

	if oldParent == newTarget {
		ui.PrintInfo(fmt.Sprintf("%s is already based on %s. Nothing to do.", branch, newTarget))
		return nil
	}

	dryRun, _ := cmd.Flags().GetBool("dry-run")

	fmt.Println()
	fmt.Printf("%s\n\n", ui.BoldStyle.Render(fmt.Sprintf("Retargeting %s onto %s...", branch, newTarget)))
	fmt.Printf("  Old parent: %s\n", oldParent)
	fmt.Printf("  New parent: %s\n\n", newTarget)

	remoteTarget := retargetBase(newTarget)

	if dryRun {
		ui.PrintDryRun([]string{
			fmt.Sprintf("Would retarget %s:", branch),
			fmt.Sprintf("  Current parent: %s", oldParent),
			fmt.Sprintf("  New parent:     %s", newTarget),
			"",
			"Steps:",
			"  1. Fetch remote",
			fmt.Sprintf("  2. Run: git rebase --onto %s %s %s", remoteTarget, oldParentRef, branch),
			"  3. Push with --force-with-lease",
			"  4. Update stack config",
			"  5. Attempt PR retarget via gh CLI",
		})
		return nil
	}

	if !ui.Confirm(fmt.Sprintf("Retarget %s onto %s?", branch, newTarget)) {
		ui.PrintInfo("Cancelled.")
		return nil
	}

	if !git.IsClean() {
		ui.PrintWarning("You have uncommitted changes. Stash or commit them before retargeting.")
		return nil
	}

	// Fetch
	fmt.Println("  Fetching latest from remote...")
	git.Run("fetch", "origin")
	remoteTarget = retargetBase(newTarget)

	leases := git.IntegratedRemoteTips("origin", git.LocalBranchHeads(), []string{branch})

	// Rebase
	fmt.Printf("  Rebasing %s onto %s (using --onto)...\n", branch, remoteTarget)
	out, err := git.RunCombined("rebase", "--onto", remoteTarget, oldParentRef, branch)
	if err != nil {
		handleRebaseConflict([]string{branch}, out)
		if git.RebaseInProgress() {
			fmt.Printf("    3. Run: gx retarget %s %s\n", branch, newTarget)
		}
		return nil
	}
	// Push
	if err := git.ForcePushBranches("origin", []string{branch}, leases)[branch]; err != nil {
		ui.PrintWarning(fmt.Sprintf("Rebased but failed to push: %s", err))
	} else {
		ui.PrintSuccess(fmt.Sprintf("Rebased and pushed %s", branch))
	}

	// Update config
	if err := stack.RecordRelationship(branch, newTarget); err != nil {
		ui.PrintWarning(fmt.Sprintf("Failed to update stack config: %s", err))
	} else if base, err := git.Run("rev-parse", remoteTarget); err == nil {
		// The branch now sits on remoteTarget, which may be origin/<target>.
		stack.UpdateParentHead(branch, base)
	}
	fmt.Printf("  Stack config updated: %s -> %s (was: %s)\n", branch, newTarget, oldParent)

	// Try auto-retarget PR via gh
	ghCmd := exec.Command("gh", "pr", "edit", branch, "--base", newTarget)
	if err := ghCmd.Run(); err == nil {
		ui.PrintSuccess(fmt.Sprintf("PR for %s automatically retargeted to %s", branch, newTarget))
	} else {
		ui.PrintWarning(fmt.Sprintf("Remember to retarget the PR for %s to %s.", branch, newTarget))
	}
	return nil
}

// retargetBase picks what to rebase onto: origin/<target> when the local
// branch has nothing the remote lacks (so a stale local trunk is not used),
// otherwise the local branch, so unpushed commits of a stacked parent are kept.
func retargetBase(target string) string {
	remote := "origin/" + target
	if !git.RemoteBranchExists(target) {
		return target
	}
	if _, err := git.Run("merge-base", "--is-ancestor", "refs/heads/"+target, "refs/remotes/"+remote); err == nil {
		return remote
	}
	return target
}
