package cmd

import (
	"fmt"
	"os"

	"github.com/mubbie/gx-cli/internal/git"
	"github.com/mubbie/gx-cli/internal/stack"
	"github.com/spf13/cobra"
)

func init() {
	rootCmd.AddCommand(&cobra.Command{
		Use:   "parent",
		Short: "Print the parent branch name (for scripting)",
		RunE:  runParent,
	})
}

func runParent(cmd *cobra.Command, args []string) error {
	if err := git.EnsureRepo(); err != nil {
		os.Exit(1)
	}

	current, err := git.CurrentBranch()
	if err != nil {
		os.Exit(1)
	}

	head := git.HeadBranch()
	if current == head {
		os.Exit(1)
	}

	parent := stack.Parent(current)
	if parent == "" {
		// The detected trunk falls back to "main", which may not exist:
		// print nothing rather than a branch name git can't resolve.
		if !git.LocalBranchExists(head) {
			os.Exit(1)
		}
		parent = head
	}
	fmt.Println(parent)
	return nil
}
