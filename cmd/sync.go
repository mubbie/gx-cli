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
		Use:          "sync [branches...]",
		Short:        "Rebase and push a chain of stacked branches in sequence",
		RunE:         runSync,
		SilenceUsage: true,
	}
	cmd.Flags().Bool("stack", false, "Auto-detect and sync the current branch's full stack")
	cmd.Flags().Bool("dry-run", false, "Show what would happen")
	cmd.Flags().Bool("no-fetch", false, "Don't fetch the root branch's remote before checking it is up to date")
	rootCmd.AddCommand(cmd)
}

func runSync(cmd *cobra.Command, args []string) error {
	if err := git.EnsureRepo(); err != nil {
		return err
	}

	original, _ := git.CurrentBranch()
	stackFlag, _ := cmd.Flags().GetBool("stack")
	dryRun, _ := cmd.Flags().GetBool("dry-run")
	noFetch, _ := cmd.Flags().GetBool("no-fetch")

	cfg, err := stack.Load()
	if err != nil {
		return err
	}

	var chain []string
	if stackFlag || len(args) == 0 {
		chain = autoDetectChain(cfg)
		if len(chain) == 0 {
			if stackFlag {
				ui.PrintInfo("No stack detected for the current branch.")
				return nil
			}
			return fmt.Errorf("no branches specified. Use --stack or provide branch names")
		}
	} else {
		chain = stack.TopoSortWith(cfg, args)
	}

	if len(chain) < 2 {
		ui.PrintInfo("Need at least 2 branches (root + 1 child) to sync.")
		return nil
	}

	root := chain[0]
	syncBranches := chain[1:]
	parents := chainParents(cfg, chain)

	heads := git.LocalBranchHeads()
	for _, b := range chain {
		if _, ok := heads[b]; !ok {
			ui.PrintError(fmt.Sprintf("Branch '%s' does not exist.", b))
			if b == root {
				fmt.Println("  Its stacked branches need a new parent. Run: gx retarget <branch> <new-parent>")
			}
			return fmt.Errorf("cannot sync a stack with a missing branch")
		}
	}

	fmt.Println()
	fmt.Printf("%s %s\n\n", ui.BoldStyle.Render("Syncing stack:"), strings.Join(chain, " -> "))

	useUpdateRefs := git.SupportsUpdateRefs()

	if dryRun {
		strategy := "--update-refs"
		if !useUpdateRefs {
			strategy = "--onto (fallback)"
		}
		major, minor, _ := git.Version()
		actions := []string{
			fmt.Sprintf("Would sync stack: %s", strings.Join(chain, " -> ")),
			"",
			fmt.Sprintf("Git %d.%d detected, will use %s strategy", major, minor, strategy),
		}
		for i, b := range syncBranches {
			actions = append(actions, fmt.Sprintf("Rebase %s onto %s", b, parents[i+1]))
		}
		actions = append(actions, fmt.Sprintf("Push %s with %s", strings.Join(syncBranches, ", "), strings.Join(git.ForcePushArgs(), " ")))
		// Dry run never touches the network: compare against the last-known remote ref.
		if st := git.CheckUpstream(root, false); st.Behind > 0 {
			actions = append(actions, "", fmt.Sprintf("Would abort: %s is %d commit%s behind %s", root, st.Behind, ui.Plural(st.Behind), st.Ref))
		}
		ui.PrintDryRun(actions)
		return nil
	}

	if len(syncBranches) >= 5 {
		if !ui.Confirm(fmt.Sprintf("Sync %d branches?", len(syncBranches))) {
			ui.PrintInfo("Cancelled.")
			return nil
		}
	}

	// --update-refs only works on linear chains; validate that each branch
	// in the chain is the parent of the next one.
	if useUpdateRefs && !isLinearChain(cfg, chain) {
		ui.PrintInfo("Stack has siblings. Falling back to --onto iteration.")
		useUpdateRefs = false
	}

	if !git.IsClean() {
		return fmt.Errorf("you have uncommitted changes. Stash or commit them before syncing")
	}

	if !rootIsFresh(root, !noFetch) {
		return fmt.Errorf("sync stopped because %s is behind its upstream", root)
	}
	// Before rewriting anything, note which remote tips each branch already contains.
	leases := git.IntegratedRemoteTips("origin", heads, syncBranches)

	var success bool
	if useUpdateRefs {
		success = syncUpdateRefs(chain, root)
	} else {
		if !git.SupportsUpdateRefs() {
			ui.PrintInfo("Using --onto fallback (Git < 2.38).")
		}
		// else: already printed "Stack has siblings" message
		success = syncOnto(chain, parents, heads)
	}

	if !success {
		return fmt.Errorf("stack rebase failed")
	}
	var syncErr error
	// Update parent heads (batch: load once, update all, save once)
	heads = git.LocalBranchHeads()
	for i, branch := range syncBranches {
		parentRef, ok := heads[parents[i+1]]
		if !ok {
			syncErr = fmt.Errorf("branch %s disappeared during sync", parents[i+1])
			break
		}
		if meta, ok := cfg.Branches[branch]; ok {
			meta.ParentHead = parentRef
		}
	}
	if syncErr == nil {
		if err := cfg.Save(); err != nil {
			syncErr = fmt.Errorf("failed to save stack: %w", err)
		}
	}

	if syncErr == nil {
		fmt.Println()
		fmt.Println("  Pushing updated branches...")
		results := git.ForcePushBranches("origin", syncBranches, leases)
		for _, branch := range syncBranches {
			if err := results[branch]; err != nil {
				syncErr = fmt.Errorf("one or more branches failed to push")
				ui.PrintWarning(fmt.Sprintf("Failed to push %s: %s", branch, err))
			} else {
				ui.PrintSuccess(fmt.Sprintf("Pushed %s", branch))
			}
		}
	}

	if original != "" {
		if err := git.Checkout(original); err != nil {
			return fmt.Errorf("failed to restore %s: %w", original, err)
		}
	}
	if syncErr != nil {
		return syncErr
	}
	fmt.Println()
	ui.PrintSuccess(fmt.Sprintf("Stack sync complete. %d branches updated.", len(syncBranches)))
	return nil
}

// rootIsFresh refuses to sync onto a root branch that is behind its remote.
// Rebasing onto a stale local root would "succeed" without picking up commits
// that already landed upstream (e.g. a merged parent PR), see issue #4.
func rootIsFresh(root string, fetch bool) bool {
	st := git.CheckUpstream(root, fetch)
	if st.FetchErr != nil {
		ui.PrintWarning(fmt.Sprintf("Could not fetch the latest %s; using the last-known remote state.", root))
	}
	if st.Behind == 0 {
		return true
	}
	ui.PrintError(fmt.Sprintf("%s is %d commit%s behind %s. Syncing now would rebase onto a stale %s.", root, st.Behind, ui.Plural(st.Behind), st.Ref, root))
	fmt.Println()
	fmt.Println("  Update it first, then re-run gx sync:")
	fmt.Printf("    git checkout %s && git pull --ff-only\n", root)
	return false
}

func syncUpdateRefs(chain []string, root string) bool {
	tip := chain[len(chain)-1]
	fmt.Printf("  Rebasing stack onto %s (using --update-refs)...\n", root)

	if err := git.Checkout(tip); err != nil {
		ui.PrintError(fmt.Sprintf("Failed to checkout %s: %s", tip, err))
		return false
	}

	out, err := git.RunCombined("rebase", "--update-refs", root)
	if err != nil {
		handleRebaseConflict(chain, out)
		return false
	}

	for _, branch := range chain[1:] {
		ui.PrintSuccess(fmt.Sprintf("Rebased %s", branch))
	}
	return true
}

// syncOnto rebases each branch onto its own parent (parents[i] for chain[i]),
// so siblings in a branching stack stay siblings.
func syncOnto(chain, parents []string, preRebaseSHA map[string]string) bool {
	fmt.Println("  Rebasing stack (using --onto fallback)...")

	for i := 1; i < len(chain); i++ {
		parent := parents[i]
		branch := chain[i]

		var out string
		var err error
		if parent == chain[0] {
			out, err = git.RunCombined("rebase", parent, branch)
		} else {
			newParentSHA, _ := git.Run("rev-parse", parent)
			out, err = git.RunCombined("rebase", "--onto", newParentSHA, preRebaseSHA[parent], branch)
		}

		if err != nil {
			handleRebaseConflict(chain[i:], out)
			return false
		}
		ui.PrintSuccess(fmt.Sprintf("Rebased %s", branch))
	}
	return true
}

// chainParents returns, for each position in a topologically sorted chain,
// the branch it should be rebased onto: its recorded stack parent when that
// parent is earlier in the chain, otherwise the previous branch (for chains
// given on the command line without stack metadata). parents[0] is "".
func chainParents(cfg *stack.Config, chain []string) []string {
	parents := make([]string, len(chain))
	pos := make(map[string]int, len(chain))
	for i, b := range chain {
		if i > 0 {
			parents[i] = chain[i-1]
			if p := cfg.ParentOf(b); p != "" {
				if j, ok := pos[p]; ok && j < i {
					parents[i] = p
				}
			}
		}
		pos[b] = i
	}
	return parents
}

func autoDetectChain(cfg *stack.Config) []string {
	current, err := git.CurrentBranch()
	if err != nil {
		return nil
	}
	chain := cfg.StackChainOf(current)
	inChain := make(map[string]bool, len(chain))
	for _, b := range chain {
		inChain[b] = true
	}
	// A cycle in the metadata could list an ancestor again as a descendant.
	for _, b := range cfg.DescendantsOf(current) {
		if !inChain[b] {
			inChain[b] = true
			chain = append(chain, b)
		}
	}
	return chain
}

// isLinearChain returns true if each branch in chain[1:] has exactly one child
// (the next branch in the chain), meaning there are no siblings.
func isLinearChain(cfg *stack.Config, chain []string) bool {
	for i := 0; i < len(chain)-1; i++ {
		children := cfg.ChildrenOf(chain[i])
		if len(children) != 1 || children[0] != chain[i+1] {
			return false
		}
	}
	return true
}
