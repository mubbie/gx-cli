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

	if !git.LocalBranchExists(branch) {
		ui.PrintError(fmt.Sprintf("Branch '%s' does not exist.", branch))
		return nil
	}
	if !git.LocalBranchExists(newTarget) {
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

	dryRun, _ := cmd.Flags().GetBool("dry-run")
	oldParent := cfg.ParentOf(branch)
	plan, ok := planRetarget(branch, newTarget, oldParent, cfg.ParentHeadOf(branch), trunkNames(cfg)[newTarget])
	if !ok {
		return nil
	}
	if oldParent == newTarget && plan.fork == plan.base {
		ui.PrintInfo(fmt.Sprintf("%s is already based on %s. Nothing to do.", branch, newTarget))
		return nil
	}
	shownParent := oldParent
	if shownParent == "" {
		shownParent = safeShort(plan.fork, 7)
	}

	fmt.Println()
	fmt.Printf("%s\n\n", ui.BoldStyle.Render(fmt.Sprintf("Retargeting %s onto %s...", branch, newTarget)))
	fmt.Printf("  Old parent: %s\n", shownParent)
	fmt.Printf("  New parent: %s\n\n", newTarget)

	if dryRun {
		ui.PrintDryRun([]string{
			fmt.Sprintf("Would retarget %s:", branch),
			fmt.Sprintf("  Current parent: %s", shownParent),
			fmt.Sprintf("  New parent:     %s", newTarget),
			"",
			"Steps:",
			"  1. Fetch remote",
			fmt.Sprintf("  2. Run: git rebase --onto %s %s %s", plan.baseName, plan.fork, branch),
			"  3. Push with --force-with-lease",
			"  4. Update stack config",
			"  5. Attempt PR retarget via gh CLI",
		})
		return nil
	}

	if git.RebaseInProgress() {
		ui.PrintError("A rebase is in progress. Finish it with git rebase --continue or git rebase --abort first.")
		return nil
	}
	if !git.IsClean() {
		ui.PrintError("You have uncommitted changes. Stash or commit them before retargeting.")
		return nil
	}
	if path, ok := git.WorktreeBranches()[branch]; ok {
		ui.PrintError(fmt.Sprintf("%s is checked out in another worktree (%s). Switch that worktree to another branch first.", branch, path))
		return nil
	}

	if !ui.Confirm(fmt.Sprintf("Retarget %s onto %s?", branch, newTarget)) {
		ui.PrintInfo("Cancelled.")
		return nil
	}

	fmt.Println("  Fetching latest from remote...")
	git.Run("fetch", "origin")
	// The fetch may have moved origin/<target>; the fork point is unchanged.
	baseName, baseRef := retargetBase(newTarget)
	base := git.RunUnchecked("rev-parse", "--verify", "-q", baseRef)
	oldHead := git.RunUnchecked("rev-parse", "--verify", "-q", "refs/heads/"+branch)
	leases := git.IntegratedRemoteTips("origin", git.LocalBranchHeads(), []string{branch})

	fmt.Printf("  Rebasing %s onto %s (using --onto)...\n", branch, baseName)
	out, err := git.RunCombined(git.RebaseArgs("--onto", base, plan.fork, branch)...)
	if err != nil {
		handleRebaseConflict(out, fmt.Sprintf("gx retarget %s %s", branch, newTarget))
		return nil
	}
	tip := git.RunUnchecked("rev-parse", "--verify", "-q", "refs/heads/"+branch)
	own := git.CountCommits(plan.fork, oldHead)
	if !git.IsAncestor(base, tip) || git.CountCommits(base, tip) > own {
		ui.PrintError(fmt.Sprintf("%s did not end up on %s with only its own %d commits. Nothing was pushed.", branch, baseName, own))
		fmt.Printf("  To put it back: git reset --keep %s\n", oldHead)
		return nil
	}

	if err := git.ForcePushBranches("origin", []string{branch}, leases)[branch]; err != nil {
		ui.PrintError(fmt.Sprintf("Rebased but failed to push: %s", err))
	} else {
		ui.PrintSuccess(fmt.Sprintf("Rebased and pushed %s", branch))
	}

	// parent_head is the local target's tip, even when the branch went onto a
	// newer origin/<target>: the local one may lack commits because the user
	// moved them to the branch, and gx retarget would drop them later if they
	// counted as the target's.
	if err := stack.RecordRelationship(branch, newTarget); err != nil {
		ui.PrintError(fmt.Sprintf("Failed to update stack config: %s", err))
		return nil
	}
	fmt.Printf("  Stack config updated: %s -> %s (was: %s)\n", branch, newTarget, shownParent)

	// Try auto-retarget PR via gh
	ghCmd := exec.Command("gh", "pr", "edit", branch, "--base", newTarget)
	if err := ghCmd.Run(); err == nil {
		ui.PrintSuccess(fmt.Sprintf("PR for %s automatically retargeted to %s", branch, newTarget))
	} else {
		ui.PrintWarning(fmt.Sprintf("Remember to retarget the PR for %s to %s.", branch, newTarget))
	}
	return nil
}

type retargetPlan struct {
	fork     string // commits after this are the branch's own and get moved
	base     string // SHA of what they are moved onto
	baseName string // origin/<target> or <target>
}

// planRetarget works out which commits of branch are its own: those after
// its old parent's tip or the recorded parent_head, whichever the branch still
// contains and is newer. When the branch no longer contains either but already
// sits on the target (a retarget that stopped on a conflict and was finished
// by hand), the fork point is the target itself, so nothing is replayed twice.
//
// When the target already is the branch's parent, there is nothing to do
// unless it is a trunk the parent_head has landed in: nuke or sweep moved the
// branch there after its parent was merged, or the trunk moved on. Any other
// parent may have lost commits below parent_head that the branch is to keep.
func planRetarget(branch, target, oldParent, parentHead string, trunk bool) (retargetPlan, bool) {
	var baseRef string
	p := retargetPlan{}
	p.baseName, baseRef = retargetBase(target)
	p.base = git.RunUnchecked("rev-parse", "--verify", "-q", baseRef)
	tip := git.RunUnchecked("rev-parse", "--verify", "-q", "refs/heads/"+branch)
	oldParentTip := ""
	if oldParent != "" {
		oldParentTip = git.RunUnchecked("rev-parse", "--verify", "-q", "refs/heads/"+oldParent)
	}
	tipOK, headOK := git.IsAncestor(oldParentTip, tip), git.IsAncestor(parentHead, tip)
	switch {
	case oldParent == target:
		p.fork = p.base
		if trunk && headOK && git.Integrated(p.base, parentHead) {
			p.fork = parentHead
		}
	case headOK && !(tipOK && git.IsAncestor(parentHead, oldParentTip)):
		p.fork = parentHead
	case tipOK:
		p.fork = oldParentTip
	case git.IsAncestor(p.base, tip):
		p.fork = p.base
	case oldParentTip != "":
		p.fork, _ = git.MergeBase(tip, oldParentTip)
	}
	if p.fork == "" {
		mb, err := git.MergeBase(tip, p.base)
		if err != nil {
			ui.PrintError(fmt.Sprintf("Cannot determine old parent for %s.", branch))
			return p, false
		}
		ui.PrintWarning(fmt.Sprintf("No saved parent for %s. Using merge-base.", branch))
		p.fork = mb
	}
	return p, true
}

// retargetBase picks what to rebase onto: origin/<target> when there is one,
// otherwise the local branch. It returns the name to show and the full ref to
// use.
func retargetBase(target string) (name, ref string) {
	if git.RemoteBranchExists(target) {
		return "origin/" + target, "refs/remotes/origin/" + target
	}
	return target, "refs/heads/" + target
}
