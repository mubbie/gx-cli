package cmd

import (
	"bytes"
	"fmt"
	"strings"

	"github.com/mubbie/gx-cli/internal/git"
	"github.com/mubbie/gx-cli/internal/stack"
	"github.com/mubbie/gx-cli/internal/ui"
	"github.com/spf13/cobra"
)

func init() {
	cmd := &cobra.Command{
		Use:   "sweep",
		Short: "Clean up merged branches, prune stale refs, and tidy up",
		RunE:  runSweep,
	}
	cmd.Flags().Bool("dry-run", false, "Show what would be cleaned")
	cmd.Flags().BoolP("yes", "y", false, "Skip confirmation prompts")
	rootCmd.AddCommand(cmd)
}

func runSweep(cmd *cobra.Command, args []string) error {
	if err := git.EnsureRepo(); err != nil {
		ui.PrintError(err.Error())
		return nil
	}

	dryRun, _ := cmd.Flags().GetBool("dry-run")
	yes, _ := cmd.Flags().GetBool("yes")
	head := git.HeadBranch()
	current, _ := git.CurrentBranch()
	// Never offered for deletion: the head branch, the configured trunk
	// (which can look merged into the head branch) and the checked-out branch.
	keep := map[string]bool{head: true, current: true}
	if trunk := stack.ConfiguredTrunk(); trunk != "" {
		keep[trunk] = true
	}

	fmt.Println()
	sp := ui.StartSpinner("Scanning for cleanup opportunities...")

	// Merged branches
	mergedMap := git.MergedBranches(head)
	var merged []string
	for name := range mergedMap {
		if !keep[name] {
			merged = append(merged, name)
		}
	}

	// Squash-merged detection
	allOut := git.RunUnchecked("for-each-ref", "--format=%(refname)", "refs/heads/")
	mergedSet := map[string]bool{}
	for _, b := range merged {
		mergedSet[b] = true
	}
	var squashMerged []string
	for _, line := range strings.Split(allOut, "\n") {
		name := strings.TrimPrefix(strings.TrimSpace(line), "refs/heads/")
		if name == "" || keep[name] || mergedSet[name] {
			continue
		}
		cherry := git.RunUnchecked("cherry", "refs/heads/"+head, "refs/heads/"+name)
		if cherry == "" {
			continue
		}
		allMerged := true
		for _, cl := range strings.Split(cherry, "\n") {
			if !strings.HasPrefix(strings.TrimSpace(cl), "-") {
				allMerged = false
				break
			}
		}
		if allMerged {
			squashMerged = append(squashMerged, name)
		}
	}

	// Stale refs
	pruneOut := git.RunUnchecked("remote", "prune", "origin", "--dry-run")
	var staleRefs []string
	for _, line := range strings.Split(pruneOut, "\n") {
		line = strings.TrimSpace(line)
		if strings.Contains(line, "origin/") {
			for _, word := range strings.Fields(line) {
				if strings.Contains(word, "origin/") {
					staleRefs = append(staleRefs, word)
					break
				}
			}
		}
	}

	if len(merged) == 0 && len(squashMerged) == 0 && len(staleRefs) == 0 {
		sp.Stop()
		fmt.Println()
		ui.PrintSuccess("Nothing to clean up. Repository is tidy!")
		return nil
	}

	var buf bytes.Buffer
	fmt.Fprintln(&buf)

	if len(merged) > 0 {
		fmt.Fprintln(&buf, ui.BoldStyle.Render("Merged branches (safe to delete):"))
		for _, b := range merged {
			fmt.Fprintf(&buf, "  %s\n", ui.BranchStyle.Render(b))
		}
		fmt.Fprintln(&buf)
	}
	if len(squashMerged) > 0 {
		fmt.Fprintln(&buf, ui.BoldStyle.Render("Likely squash-merged branches:"))
		for _, b := range squashMerged {
			fmt.Fprintf(&buf, "  %s\n", ui.BranchStyle.Render(b))
		}
		fmt.Fprintln(&buf)
	}
	if len(staleRefs) > 0 {
		fmt.Fprintln(&buf, ui.BoldStyle.Render("Stale remote tracking refs:"))
		for _, r := range staleRefs {
			fmt.Fprintf(&buf, "  %s\n", ui.DimStyle.Render(r))
		}
		fmt.Fprintln(&buf)
	}

	fmt.Fprintf(&buf, "%s %s merged, %s likely squash-merged, %s stale refs\n\n",
		ui.BoldStyle.Render("Summary:"),
		ui.BoldStyle.Render(fmt.Sprintf("%d", len(merged))),
		ui.BoldStyle.Render(fmt.Sprintf("%d", len(squashMerged))),
		ui.BoldStyle.Render(fmt.Sprintf("%d", len(staleRefs))))

	sp.Stop()
	fmt.Print(buf.String())

	if dryRun {
		fmt.Printf("%s would delete %d branches, %d stale refs\n", ui.WarningStyle.Render("DRY RUN"), len(merged)+len(squashMerged), len(staleRefs))
		return nil
	}

	if len(merged) > 0 && (yes || ui.Confirm("Delete merged branches?")) {
		for _, b := range merged {
			if _, err := git.Run("branch", "-d", "--", b); err != nil {
				ui.PrintError(fmt.Sprintf("Failed to delete %s: %s", b, err))
			} else {
				ui.PrintSuccess(fmt.Sprintf("Deleted %s", b))
				forgetStoppedBranch(b)
			}
		}
	}

	if len(squashMerged) > 0 && (yes || ui.Confirm("Delete likely squash-merged branches?")) {
		for _, b := range squashMerged {
			if _, err := git.Run("branch", "-D", "--", b); err != nil {
				ui.PrintError(fmt.Sprintf("Failed to delete %s: %s", b, err))
			} else {
				ui.PrintSuccess(fmt.Sprintf("Deleted %s", b))
				forgetStoppedBranch(b)
			}
		}
	}

	if len(staleRefs) > 0 && (yes || ui.Confirm("Prune stale remote tracking refs?")) {
		if _, err := git.Run("remote", "prune", "origin"); err != nil {
			ui.PrintError(fmt.Sprintf("Failed to prune: %s", err))
		} else {
			ui.PrintSuccess(fmt.Sprintf("Pruned %d stale remote tracking refs", len(staleRefs)))
		}
	}

	stack.CleanDeleted()
	fmt.Println()
	if ui.ErrorPrinted() {
		ui.PrintWarning("Cleanup finished with errors.")
		return nil
	}
	ui.PrintSuccess("Cleanup complete.")
	return nil
}
