package cmd

import (
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"regexp"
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
	cmd.Flags().Bool("continue", false, "Resume a sync that stopped on a rebase conflict")
	rootCmd.AddCommand(cmd)
}

// syncState is everything needed to finish a sync that stopped on a
// conflict. It is saved in the worktree's git dir, next to the stopped
// rebase, and removed once the sync completes.
type syncState struct {
	Chain   []string `json:"chain"`
	Parents []string `json:"parents"`
	// OldHeads holds every chain branch as it was before the sync.
	OldHeads map[string]string `json:"old_heads"`
	// ForkPoints holds, per branch, the commit after which its own commits
	// start: only commits after it are moved onto the parent.
	ForkPoints map[string]string `json:"fork_points"`
	// OwnCommits holds, per branch, how many commits it had after its fork
	// point that the root doesn't contain: after the sync it may have no
	// more than that on top of its parent.
	OwnCommits  map[string]int    `json:"own_commits"`
	Leases      map[string]string `json:"leases"`
	Original    string            `json:"original_branch"`
	OriginalSHA string            `json:"original_sha"`
	Stopped     string            `json:"stopped_at,omitempty"`
	Pushed      []string          `json:"pushed,omitempty"`
	// Finished holds every branch the sync finished before it stopped, with
	// the commit it left the branch on. For a pushed branch that is the
	// commit pushed, which is also its lease.
	Finished map[string]string `json:"finished,omitempty"`
	// ParentHeads and Reflogs say what a later gx sync must still find before
	// it plans anything from this state (see carriedBase): the parent_head
	// stack.json had for each branch it stacks on its parent in Parents, and
	// the reflog of every chain branch (see git.ReflogMark).
	ParentHeads map[string]string `json:"parent_heads,omitempty"`
	Reflogs     map[string]string `json:"reflogs,omitempty"`
	// resumed is set for gx sync --continue.
	resumed bool
	// start holds the branch heads as this run found them. A failed run puts
	// the branches it rewrote back there.
	start map[string]string
	// failed is set when a rebase finished but left a branch somewhere
	// unexpected, or git rebase --abort failed; nothing more may be pushed
	// then. abortFailed tells the second case apart.
	failed      bool
	abortFailed bool
	// rewritten holds the commit each branch was left on by a rebase this
	// process ran. A failed sync only puts back branches still there, so
	// work the user did after the sync started is never thrown away.
	rewritten map[string]string
	// heads and graph describe the branches as they are now; forget() drops
	// them after anything is rebased.
	heads map[string]string
	graph *git.Graph
}

// view returns the current branch heads and the commit graph of the chain
// above its root, loading them once (two git calls) for all the checks that
// follow until the next rebase.
func (s *syncState) view() (map[string]string, *git.Graph) {
	if s.graph == nil {
		s.heads = git.LocalBranchHeads()
		tips := make([]string, 0, len(s.Chain))
		for _, b := range s.Chain[1:] {
			tips = append(tips, s.heads[b])
		}
		s.graph = git.LoadGraph(tips, s.heads[s.Chain[0]])
	}
	return s.heads, s.graph
}

func (s *syncState) forget() { s.heads, s.graph = nil, nil }

// noteRewritten records where the rebase just run left the given branches.
func (s *syncState) noteRewritten(branches ...string) {
	heads, _ := s.view()
	if s.rewritten == nil {
		s.rewritten = make(map[string]string, len(branches))
	}
	for _, b := range branches {
		s.rewritten[b] = heads[b]
	}
}

func syncStatePath() (string, error) {
	dir, err := git.GitDir()
	if err != nil {
		return "", err
	}
	return filepath.Join(dir, "gx", "sync_state.json"), nil
}

func (s *syncState) save() error {
	path, err := syncStatePath()
	if err != nil {
		return err
	}
	if err := os.MkdirAll(filepath.Dir(path), 0o755); err != nil {
		return err
	}
	// A nil map would be written as null, which loading refuses.
	for _, m := range []*map[string]string{&s.OldHeads, &s.ForkPoints, &s.Leases} {
		if *m == nil {
			*m = map[string]string{}
		}
	}
	if s.OwnCommits == nil {
		s.OwnCommits = map[string]int{}
	}
	data, err := json.MarshalIndent(s, "", "  ")
	if err != nil {
		return err
	}
	tmp := path + ".tmp"
	if err := os.WriteFile(tmp, data, 0o644); err != nil {
		return err
	}
	return os.Rename(tmp, path)
}

func loadSyncState() (*syncState, error) {
	path, err := syncStatePath()
	if err != nil {
		return nil, err
	}
	data, err := os.ReadFile(path)
	if os.IsNotExist(err) {
		return nil, nil
	}
	if err != nil {
		return nil, err
	}
	s, err := decodeSyncState(data)
	if err != nil {
		return nil, fmt.Errorf("can't read %s (not a sync state: %s); delete it and run gx sync again", path, err)
	}
	if err := s.validate(); err != nil {
		return nil, fmt.Errorf("can't read %s (%s); delete it and run gx sync again", path, err)
	}
	return s, nil
}

// syncStateFields lists every field of a saved state, whether it must be
// there, and where it goes. Fields left out when empty are optional.
func syncStateFields(s *syncState) []struct {
	name     string
	required bool
	into     any
} {
	return []struct {
		name     string
		required bool
		into     any
	}{
		{"chain", true, &s.Chain}, {"parents", true, &s.Parents}, {"old_heads", true, &s.OldHeads},
		{"fork_points", true, &s.ForkPoints}, {"own_commits", true, &s.OwnCommits}, {"leases", true, &s.Leases},
		{"original_branch", true, &s.Original}, {"original_sha", true, &s.OriginalSHA},
		{"stopped_at", false, &s.Stopped}, {"pushed", false, &s.Pushed}, {"finished", false, &s.Finished},
		{"parent_heads", false, &s.ParentHeads}, {"reflogs", false, &s.Reflogs},
	}
}

// decodeSyncState reads a saved state strictly: the top level must be an
// object holding every required field, and no field, list item or map value
// may be null. encoding/json would read a null as the zero value, so a
// damaged count of null would pass as 0. Each field is read from its exact
// key only (encoding/json would also take "STOPPED_AT" for stopped_at);
// other keys are ignored.
func decodeSyncState(data []byte) (*syncState, error) {
	var top map[string]json.RawMessage
	if err := json.Unmarshal(data, &top); err != nil || top == nil {
		return nil, errors.New("not an object")
	}
	isNull := func(raw json.RawMessage) bool { return string(raw) == "null" }
	var s syncState
	fields := syncStateFields(&s)
	for _, f := range fields {
		name := f.name
		raw, ok := top[name]
		if !ok {
			if f.required {
				return nil, fmt.Errorf("no %s", name)
			}
			continue
		}
		if isNull(raw) {
			return nil, fmt.Errorf("%s is null", name)
		}
		// Lists and maps may not hold a null either. A value of the wrong
		// kind fails here or in the typed decode below.
		var items []json.RawMessage
		var entries map[string]json.RawMessage
		if json.Unmarshal(raw, &items) == nil {
			for _, v := range items {
				if isNull(v) {
					return nil, fmt.Errorf("%s holds a null", name)
				}
			}
		} else if json.Unmarshal(raw, &entries) == nil {
			for _, v := range entries {
				if isNull(v) {
					return nil, fmt.Errorf("%s holds a null", name)
				}
			}
		}
	}
	for _, f := range fields {
		if raw, ok := top[f.name]; ok {
			if err := json.Unmarshal(raw, f.into); err != nil {
				return nil, errors.New("a field has the wrong type")
			}
		}
	}
	return &s, nil
}

var shaPattern = regexp.MustCompile(`^(?:[0-9a-f]{40}|[0-9a-f]{64})$`)

func isSHA(s string) bool { return shaPattern.MatchString(s) }

// validate checks a loaded state before anything uses it: a chain of at
// least two distinct branches, each with a parent earlier in the chain, a
// full commit ID for every head, fork point and lease, a commit count for
// every branch, and only chain branches anywhere else.
func (s *syncState) validate() error {
	if len(s.Chain) < 2 || len(s.Parents) != len(s.Chain) {
		return errors.New("the chain is incomplete")
	}
	pos := make(map[string]int, len(s.Chain))
	for i, b := range s.Chain {
		if b == "" {
			return errors.New("the chain has an empty branch name")
		}
		if _, dup := pos[b]; dup {
			return fmt.Errorf("%s is in the chain twice", b)
		}
		if !isSHA(s.OldHeads[b]) {
			return fmt.Errorf("no valid old head for %s", b)
		}
		if i == 0 {
			if s.Parents[0] != "" {
				return fmt.Errorf("the root %s has a parent", b)
			}
		} else {
			if _, ok := pos[s.Parents[i]]; !ok {
				return fmt.Errorf("the parent of %s is not earlier in the chain", b)
			}
			if !isSHA(s.ForkPoints[b]) {
				return fmt.Errorf("no valid fork point for %s", b)
			}
			if n, ok := s.OwnCommits[b]; !ok || n < 0 {
				return fmt.Errorf("no valid commit count for %s", b)
			}
		}
		pos[b] = i
	}
	synced := func(b string) bool { i, ok := pos[b]; return ok && i > 0 }
	for b, sha := range s.Leases {
		if !synced(b) || !isSHA(sha) {
			return fmt.Errorf("bad lease for %s", b)
		}
	}
	for b, sha := range s.Finished {
		if !synced(b) || !isSHA(sha) {
			return fmt.Errorf("bad finished commit for %s", b)
		}
	}
	for _, b := range s.Pushed {
		if !synced(b) || s.Leases[b] == "" {
			return fmt.Errorf("bad pushed branch %s", b)
		}
	}
	if s.Stopped != "" && !synced(s.Stopped) {
		return fmt.Errorf("stopped at %s, which is not a synced branch", s.Stopped)
	}
	if s.OriginalSHA != "" && !isSHA(s.OriginalSHA) {
		return errors.New("bad original commit")
	}
	return nil
}

// clearSyncState removes the saved state once chain is synced. The state of a
// stopped sync with unfinished branches outside chain stays: it belongs to
// another stack (or a sibling), which gx sync --continue can still finish.
func clearSyncState(chain []string) {
	if len(stoppedSync().unfinishedOutside(chain)) > 0 {
		return
	}
	if path, err := syncStatePath(); err == nil {
		os.Remove(path)
	}
}

// unfinishedOutside returns the branches a stopped sync still has to finish
// that aren't in chain, leaving out deleted ones.
func (s *syncState) unfinishedOutside(chain []string) []string {
	if s == nil {
		return nil
	}
	var out []string
	for _, b := range s.Chain[1:] {
		if _, done := s.Finished[b]; !done && !contains(chain, b) && git.LocalBranchExists(b) {
			out = append(out, b)
		}
	}
	return out
}

// forgetStoppedBranch makes later syncs plan branch, and the branches stacked
// on it, without the saved state of a stopped sync. nuke, sweep, retarget and
// stack call it for each branch they delete, move or create. The rest of the
// state stays for gx sync --continue, which does its own checks.
func forgetStoppedBranch(branch string) {
	s := stoppedSync()
	if s == nil {
		return
	}
	_, entry := s.ParentHeads[branch]
	_, log := s.Reflogs[branch]
	if entry || log {
		delete(s.ParentHeads, branch)
		delete(s.Reflogs, branch)
		// Best effort: carriedBase checks the branch itself as well.
		_ = s.save()
	}
}

// noteIdentity records, for a state about to be saved, what stack.json and
// the reflogs say about its branches now.
func (s *syncState) noteIdentity(cfg *stack.Config) {
	s.ParentHeads, s.Reflogs = map[string]string{}, map[string]string{}
	for i, b := range s.Chain {
		if i > 0 && cfg.ParentOf(b) == s.Parents[i] {
			s.ParentHeads[b] = cfg.ParentHeadOf(b)
		}
		if mark := git.ReflogMark(git.Reflog(b)); mark != "" {
			s.Reflogs[b] = mark
		}
	}
}

func runSync(cmd *cobra.Command, args []string) error {
	if err := git.EnsureRepo(); err != nil {
		return err
	}
	if resume, _ := cmd.Flags().GetBool("continue"); resume {
		dryRun, _ := cmd.Flags().GetBool("dry-run")
		noFetch, _ := cmd.Flags().GetBool("no-fetch")
		return continueSync(dryRun, noFetch)
	}

	original, _ := git.CurrentBranch()
	originalSHA := git.RunUnchecked("rev-parse", "--verify", "-q", "HEAD")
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
		var added []string
		chain, added, err = explicitChain(cfg, args)
		if err != nil {
			return err
		}
		for _, b := range added {
			ui.PrintInfo(fmt.Sprintf("Including %s: a branch in this sync is stacked on it.", b))
		}
	}

	for _, b := range chain {
		if cycle := cfg.CycleFrom(b); cycle != nil {
			return fmt.Errorf("stack.json has a cycle: %s. Fix the parents in .git/gx/stack.json, then run gx sync again", strings.Join(cycle, " -> "))
		}
	}

	if len(chain) < 2 {
		ui.PrintInfo("Need at least 2 branches (root + 1 child) to sync.")
		return nil
	}
	if err := checkTrunkNotRebased(cfg, chain); err != nil {
		return err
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

	state := &syncState{
		Chain:       chain,
		Parents:     parents,
		OldHeads:    make(map[string]string, len(chain)),
		ForkPoints:  make(map[string]string, len(chain)),
		OwnCommits:  make(map[string]int, len(chain)),
		Original:    original,
		OriginalSHA: originalSHA,
	}
	for _, b := range chain {
		state.OldHeads[b] = heads[b]
	}
	state.start = state.OldHeads
	var problems []string
	_, before := state.view()
	prev := stoppedSync()
	var leftOut []leftOutCommits
	for i, b := range syncBranches {
		p := parents[i+1]
		fork, _ := git.ForkPointWith(before.IsAncestor, heads[b], heads[p], cfg.ParentHeadOf(b))
		if fork == "" {
			problems = append(problems, fmt.Sprintf("%s and %s have no common history", b, p))
		}
		// A stopped sync may know of later commits that were the parent's.
		if base := prev.carriedBase(cfg, b, p, heads[b]); isLater(before.IsAncestor, fork, base) {
			leftOut = append(leftOut, findLeftOut(b, p, heads, fork, base)...)
			fork = base
		}
		state.ForkPoints[b] = fork
		state.OwnCommits[b] = before.CountNew(fork, heads[b])
	}
	problems = append(problems, lockedBranches(syncBranches)...)
	blocker := updateRefsBlocker(state, heads)

	if dryRun {
		strategy := "--update-refs strategy"
		if blocker != "" {
			strategy = "--onto strategy (" + blocker + ")"
		}
		major, minor, _ := git.Version()
		actions := []string{
			fmt.Sprintf("Would sync stack: %s", strings.Join(chain, " -> ")),
			"",
			fmt.Sprintf("Git %d.%d detected, will use %s", major, minor, strategy),
		}
		for i, b := range syncBranches {
			actions = append(actions, fmt.Sprintf("Rebase %s onto %s", b, parents[i+1]))
		}
		actions = append(actions, leftOutPlan(leftOut)...)
		actions = append(actions, fmt.Sprintf("Push %s with %s", strings.Join(syncBranches, ", "), strings.Join(git.ForcePushArgs(), " ")))
		// Dry run never touches the network: compare against the last-known remote ref.
		if st := git.CheckUpstream(root, false); st.Behind > 0 {
			problems = append(problems, fmt.Sprintf("%s is %d commit%s behind %s", root, st.Behind, ui.Plural(st.Behind), st.Ref))
		}
		if len(problems) > 0 {
			actions = append(actions, "")
			for _, p := range problems {
				actions = append(actions, "Would abort: "+p)
			}
		}
		ui.PrintDryRun(actions)
		return nil
	}

	if git.RebaseInProgress() {
		return fmt.Errorf("a rebase is in progress. Finish it with git rebase --continue (then gx sync --continue to resume a stopped sync) or git rebase --abort")
	}
	if !git.IsClean() {
		return fmt.Errorf("you have uncommitted changes. Stash or commit them before syncing")
	}
	if err := refuseProblems(problems, root, noFetch); err != nil {
		return err
	}
	if len(syncBranches) >= 5 {
		if !ui.Confirm(fmt.Sprintf("Sync %d branches?", len(syncBranches))) {
			ui.PrintInfo("Cancelled.")
			return nil
		}
	}

	printLeftOut(leftOut)
	// Before rewriting anything, note which remote tips each branch already contains.
	state.Leases = git.IntegratedRemoteTips("origin", heads, syncBranches)
	// A saved state of an earlier stopped sync stays until this run has
	// changed something: then it saves its own state (stopped) or clears
	// it (done). A run that fails with nothing changed leaves it as it was,
	// so that sync can still be continued.

	var ok bool
	if blocker == "" {
		switch syncUpdateRefs(state) {
		case updateRefsDone:
			ok = true
		case updateRefsConflict:
			ui.PrintInfo("A commit conflicts. Rebasing branch by branch (--onto) to stop in the branch it belongs to.")
			ok = syncOnto(state)
		}
	} else {
		ui.PrintInfo(fmt.Sprintf("Rebasing branch by branch (--onto): %s.", blocker))
		ok = syncOnto(state)
	}
	if !ok {
		return syncStopped(cfg, state)
	}
	return finishSync(cfg, state)
}

// stoppedSync returns the saved state of a sync that stopped and is now
// planned afresh, or nil without a readable one.
func stoppedSync() *syncState {
	if prev, err := loadSyncState(); err == nil {
		return prev
	}
	return nil
}

// carriedBase returns the last commit of parent's below b's own commits that
// the stopped sync s knew, or "" unless s provably still describes b, now on
// tip. gx sync then plans b from stack.json and the parent's tip alone: a
// commit dropped from the parent that comes back on b is seen and dropped
// again, a commit of b's left out by mistake may be lost.
//
// All of this must hold:
//
//   - s synced b onto the same parent and hadn't finished it (a finished
//     branch has an up-to-date parent_head);
//   - stack.json has the parent and parent_head for b that it had then;
//   - the reflogs of b and parent start with what they held then. Git deletes
//     the reflog with the branch and moves it on a rename, so a branch that
//     was deleted and made again, or took over the name, has another one;
//   - b still contains its own commits as the sync knew them: the commit it
//     was on, with commits on top of the fork point planned for it, or the
//     result of its rebase onto the commit the sync left parent on, as git
//     recorded it in the reflog when the user finished that rebase. A branch
//     reset and built anew contains neither. One that contains both (merged
//     by hand) is ambiguous.
func (s *syncState) carriedBase(cfg *stack.Config, b, parent, tip string) string {
	if s == nil {
		return ""
	}
	i := indexOf(s.Chain, b)
	if i <= 0 || s.Parents[i] != parent || s.Finished[b] != "" {
		return ""
	}
	if head, ok := s.ParentHeads[b]; !ok || cfg.ParentOf(b) != parent || cfg.ParentHeadOf(b) != head {
		return ""
	}
	log := git.Reflog(b)
	n := git.ReflogContinues(log, s.Reflogs[b])
	if n == 0 || log[n-1].SHA != s.OldHeads[b] || git.ReflogContinues(git.Reflog(parent), s.Reflogs[parent]) == 0 {
		return ""
	}
	old, fork := s.OldHeads[b], s.ForkPoints[b]
	onOld := old != fork && git.IsAncestor(fork, old) && git.IsAncestor(old, tip)
	rebased := false
	if onto := s.Finished[parent]; onto != "" {
		for j := n; j < len(log) && !rebased; j++ {
			rebased = log[j].FinishedRebase(b, onto) && log[j].SHA != onto &&
				git.IsAncestor(old, log[j-1].SHA) && git.IsAncestor(log[j].SHA, tip)
		}
	}
	switch {
	case onOld && !rebased:
		return fork
	case rebased && !onOld:
		return s.Finished[parent]
	}
	return ""
}

// isLater reports whether base is a later commit than fork on the same line.
// When neither contains the other, fork stands: base then never leaves out
// anything but the commits between the two.
func isLater(isAncestor func(a, b string) bool, fork, base string) bool {
	return fork != "" && base != "" && base != fork && isAncestor(fork, base)
}

// leftOutCommits are commits a sync leaves out of a branch only because of
// what a stopped sync saved: a plan without it would keep them.
type leftOutCommits struct {
	branch, parent, tip string
	commits             []string // "<short SHA> <subject>", newest first
}

// findLeftOut lists the commits in fork..base that parent doesn't have, not
// even rebased or amended (the same patch, or the same author, time and
// subject). It returns nothing when there are none.
func findLeftOut(b, parent string, heads map[string]string, fork, base string) []leftOutCommits {
	const format = "--format=%H%x09%an%x09%ae%x09%at%x09%s"
	kept := map[string]bool{}
	for _, line := range strings.Split(git.RunUnchecked("cherry", heads[parent], base, fork), "\n") {
		if sha, ok := strings.CutPrefix(line, "- "); ok {
			kept[sha] = true
		}
	}
	inParent := map[string]bool{}
	for _, line := range strings.Split(git.RunUnchecked("log", "--no-show-signature", format, base+".."+heads[parent]), "\n") {
		_, stamp, _ := strings.Cut(line, "\t")
		inParent[stamp] = true
	}
	var commits []string
	for _, line := range strings.Split(git.RunUnchecked("log", "--no-show-signature", "--no-merges", format, fork+".."+base, "^"+heads[parent]), "\n") {
		sha, stamp, ok := strings.Cut(line, "\t")
		if !ok || kept[sha] || inParent[stamp] {
			continue
		}
		f := strings.SplitN(stamp, "\t", 4)
		commits = append(commits, safeShort(sha, 7)+" "+f[len(f)-1])
	}
	if len(commits) == 0 {
		return nil
	}
	return []leftOutCommits{{branch: b, parent: parent, tip: heads[b], commits: commits}}
}

func (l leftOutCommits) summary() string {
	return fmt.Sprintf("%d commit%s that %s no longer has", len(l.commits), ui.Plural(len(l.commits)), l.parent)
}

func leftOutPlan(list []leftOutCommits) []string {
	var lines []string
	for _, l := range list {
		lines = append(lines, fmt.Sprintf("Leave out of %s %s:", l.branch, l.summary()))
		for _, c := range l.commits {
			lines = append(lines, "  "+c)
		}
	}
	return lines
}

// printLeftOut says which commits the sync is about to leave out of a branch
// and how to get them back.
func printLeftOut(list []leftOutCommits) {
	for _, l := range list {
		ui.PrintWarning(fmt.Sprintf("Leaving out of %s %s:", l.branch, l.summary()))
		for _, c := range l.commits {
			fmt.Println("    " + c)
		}
		fmt.Printf("  %s was on %s. To get that back: git branch <name> %s\n", l.branch, l.tip, l.tip)
	}
}

// continueSync resumes a sync that stopped on a conflict, once the user has
// finished (or aborted) that rebase. With dryRun it only shows what it would
// do.
//
// Before it changes anything, it checks that the stopped sync can still be
// finished as planned, and refuses with nothing changed otherwise:
//
//	(a) every branch the sync finished is still on the commit it left it
//	    on; for a pushed branch that is the commit pushed (its lease);
//	(b) the branch the sync stopped in is either back on its pre-sync
//	    commit (the rebase was aborted) or contains its parent: the commits
//	    on top, including the resolution and any added since, are the
//	    branch's own;
//	(c) the root and every branch the sync hasn't reached are still on their
//	    pre-sync commits;
//	(d) the checks a fresh gx sync makes first still pass: no rebase in
//	    progress, a clean tree, no trunk to rebase, no branch checked out in
//	    another worktree, and a root that isn't behind its remote;
//	(e) the saved state is complete and well formed (see validate).
func continueSync(dryRun, noFetch bool) error {
	state, err := loadSyncState()
	if err != nil {
		return err
	}
	if state == nil {
		return fmt.Errorf("there is no stopped gx sync to continue")
	}
	state.resumed = true
	if git.RebaseInProgress() {
		ui.PrintError("A rebase is still in progress.")
		fmt.Println("  Fix the conflicts, then run: git add <files> && git rebase --continue")
		fmt.Println("  Or give up on this branch for now: git rebase --abort")
		fmt.Println("  Then run gx sync --continue again.")
		return fmt.Errorf("finish the rebase first")
	}
	if !git.IsClean() {
		return fmt.Errorf("you have uncommitted changes. Stash or commit them before continuing the sync")
	}
	cfg, err := stack.Load()
	if err != nil {
		return err
	}
	if err := checkTrunkNotRebased(cfg, state.Chain); err != nil {
		return err
	}
	if err := checkContinuable(state); err != nil {
		return err
	}
	root := state.Chain[0]
	problems := lockedBranches(state.Chain[1:])
	leftOut := continueLeftOut(cfg, state)
	if dryRun {
		if st := git.CheckUpstream(root, false); st.Behind > 0 {
			problems = append(problems, fmt.Sprintf("%s is %d commit%s behind %s", root, st.Behind, ui.Plural(st.Behind), st.Ref))
		}
		actions := append(continuePlan(state), leftOutPlan(leftOut)...)
		if len(problems) > 0 {
			actions = append(actions, "")
			for _, p := range problems {
				actions = append(actions, "Would abort: "+p)
			}
		}
		ui.PrintDryRun(actions)
		return nil
	}
	if err := refuseProblems(problems, root, noFetch); err != nil {
		return err
	}
	heads, _ := state.view()
	state.start = make(map[string]string, len(heads))
	for b, sha := range heads {
		state.start[b] = sha
	}
	fmt.Println()
	fmt.Printf("%s %s\n\n", ui.BoldStyle.Render("Continuing sync:"), strings.Join(state.Chain, " -> "))
	printLeftOut(leftOut)
	if !syncOnto(state) {
		return syncStopped(cfg, state)
	}
	return finishSync(cfg, state)
}

// continueLeftOut lists what --continue leaves out of the branches the sync
// hasn't reached because of the fork points it saved.
func continueLeftOut(cfg *stack.Config, state *syncState) []leftOutCommits {
	heads, graph := state.view()
	var out []leftOutCommits
	for i := 1; i < len(state.Chain); i++ {
		b, p := state.Chain[i], state.Parents[i]
		if heads[b] != state.OldHeads[b] || state.Finished[b] != "" {
			continue
		}
		fork, _ := git.ForkPointWith(graph.IsAncestor, heads[b], heads[p], cfg.ParentHeadOf(b))
		if base := state.ForkPoints[b]; isLater(graph.IsAncestor, fork, base) {
			out = append(out, findLeftOut(b, p, heads, fork, base)...)
		}
	}
	return out
}

// lockedBranches describes each of branches that is checked out in another
// worktree: git can't rebase it there.
func lockedBranches(branches []string) []string {
	locked := git.WorktreeBranches()
	var problems []string
	for _, b := range branches {
		if path, ok := locked[b]; ok {
			problems = append(problems, fmt.Sprintf("%s is checked out in another worktree (%s); switch that worktree to another branch first", b, path))
		}
	}
	return problems
}

// refuseProblems stops a sync before it changes anything when the checks
// found a problem or the root is behind its remote.
func refuseProblems(problems []string, root string, noFetch bool) error {
	if len(problems) > 0 {
		for _, p := range problems {
			ui.PrintError("Can't sync: " + p + ".")
		}
		return fmt.Errorf("sync stopped before changing anything")
	}
	if !rootIsFresh(root, !noFetch) {
		return fmt.Errorf("sync stopped because %s is behind its upstream", root)
	}
	return nil
}

// checkContinuable checks rules (a) to (c) of continueSync, taking the
// branch the sync stopped in as the user left it.
func checkContinuable(state *syncState) error {
	heads, _ := state.view()
	root := state.Chain[0]
	if sha, ok := heads[root]; !ok {
		return fmt.Errorf("branch %s no longer exists. Run gx sync again", root)
	} else if sha != state.OldHeads[root] {
		// The finished branches sit on the root as it was; a root that moved
		// since would need them all rebased (and pushed) again.
		return fmt.Errorf("%s changed since the sync stopped. Run gx sync again", root)
	}
	for i := 1; i < len(state.Chain); i++ {
		b := state.Chain[i]
		sha, ok := heads[b]
		if !ok {
			return fmt.Errorf("branch %s no longer exists. Run gx sync again", b)
		}
		if lease := state.Leases[b]; contains(state.Pushed, b) && sha != lease {
			return fmt.Errorf("%s changed since the sync pushed it. Put it back with git branch -f %s %s (or git reset --keep %s on it), or run gx sync again", b, b, lease, lease)
		}
		switch done, ok := state.Finished[b]; {
		case ok:
			if sha != done {
				return fmt.Errorf("%s changed since the sync stopped. Run gx sync again", b)
			}
		case sha == state.OldHeads[b]:
			// Not reached yet, or its rebase was aborted: it is rebased from
			// its fork point as planned.
		case b == state.Stopped:
			if err := acceptResolved(state, i); err != nil {
				return err
			}
		default:
			return fmt.Errorf("%s changed since the sync stopped. Run gx sync again", b)
		}
	}
	return nil
}

// acceptResolved takes chain[i], the branch the sync stopped in, as the user
// left it. Its parent is the root or a finished branch, both checked to be
// where the sync left them, so it is the commit the stopped rebase moved the
// branch onto. When the branch contains it, every commit on top counts as
// the branch's own, including the resolution and commits added since.
func acceptResolved(state *syncState, i int) error {
	b, p := state.Chain[i], state.Parents[i]
	heads, graph := state.view()
	if graph.IsAncestor(heads[p], heads[b]) {
		state.ForkPoints[b] = heads[p]
		if n := graph.CountNew(heads[p], heads[b]); n > state.OwnCommits[b] {
			state.OwnCommits[b] = n
		}
		return nil
	}
	return fmt.Errorf("%s changed since the sync stopped and does not contain %s. Run gx sync again", b, p)
}

// continuePlan describes what gx sync --continue would do, for --dry-run:
// rebase every branch that isn't on its parent's tip or whose parent is
// rebased, then push every branch not pushed yet.
func continuePlan(state *syncState) []string {
	actions := []string{fmt.Sprintf("Would continue sync: %s", strings.Join(state.Chain, " -> ")), ""}
	moved := map[string]bool{}
	var push []string
	for i := 1; i < len(state.Chain); i++ {
		b, p := state.Chain[i], state.Parents[i]
		if moved[p] || verifySynced(state, i) != nil {
			moved[b] = true
			actions = append(actions, fmt.Sprintf("Rebase %s onto %s", b, p))
		}
		if !contains(state.Pushed, b) {
			push = append(push, b)
		}
	}
	if len(moved) == 0 {
		actions = append(actions, "Every branch already sits on its parent")
	}
	if len(push) > 0 {
		actions = append(actions, fmt.Sprintf("Push %s with %s", strings.Join(push, ", "), strings.Join(git.ForcePushArgs(), " ")))
	}
	return actions
}

// syncStopped saves the state of a sync that hit a conflict, records and
// pushes the branches that were finished before it, and explains how to go on.
func syncStopped(cfg *stack.Config, state *syncState) error {
	if state.failed {
		if state.abortFailed {
			// The output above says what went wrong and what to do; the CLI
			// exits 1 after printing an error.
			return nil
		}
		return fmt.Errorf("sync stopped: a branch did not end up where expected")
	}
	inProgress := git.RebaseInProgress()
	if !inProgress && len(state.rewritten) == 0 {
		// Nothing was rebased in this run (a checkout failed, or git refused
		// to start the rebase): nothing is recorded or pushed either.
		fmt.Println()
		fmt.Println("  Nothing was changed.")
		if state.resumed {
			fmt.Println("  Fix the problem above, then run: gx sync --continue")
		} else {
			if err := restoreOriginal(state); err != nil {
				ui.PrintWarning(err.Error())
			}
		}
		return fmt.Errorf("stack rebase failed")
	}
	// A branch counts as finished when it comes before the one the sync
	// stopped in, sits on its parent and that parent is the root or finished
	// too, so nothing is pushed on top of a stale parent. Branches after the
	// stop are left alone, even one that already sits on its parent.
	var done []string
	finished := map[string]bool{state.Chain[0]: true}
	stop := indexOf(state.Chain, state.Stopped)
	if stop < 0 {
		stop = len(state.Chain)
	}
	for i := 1; i < stop; i++ {
		if b := state.Chain[i]; finished[state.Parents[i]] && verifySynced(state, i) == nil {
			finished[b] = true
			done = append(done, b)
		}
	}
	if len(done) > 0 {
		recordParentHeads(cfg, state, done)
		var toPush []string
		for _, b := range done {
			if !contains(state.Pushed, b) {
				toPush = append(toPush, b)
			}
		}
		pushSynced(state, toPush)
	}
	heads, _ := state.view()
	state.Finished = make(map[string]string, len(done))
	for _, b := range done {
		state.Finished[b] = heads[b]
	}
	if prev := stoppedSync(); len(prev.unfinishedOutside(state.Chain)) > 0 {
		ui.PrintWarning(fmt.Sprintf("This replaces the stopped sync of %s: gx sync --continue can't finish that one any more. Run gx sync on it again after this one.", strings.Join(prev.Chain, " -> ")))
	}
	state.noteIdentity(cfg)
	if err := state.save(); err != nil {
		ui.PrintWarning(fmt.Sprintf("Could not save the sync state (%s). Afterwards, run gx sync again.", err))
	}
	fmt.Println()
	if inProgress {
		if len(done) == 0 {
			fmt.Printf("  Sync stopped at %s. No branch was pushed.\n", state.Stopped)
		} else {
			fmt.Printf("  Sync stopped at %s. Branches after it were not updated or pushed.\n", state.Stopped)
		}
		return fmt.Errorf("stack rebase stopped on a conflict")
	}
	fmt.Printf("  Sync stopped at %s. Fix the problem above, then run: gx sync --continue\n", state.Stopped)
	return fmt.Errorf("stack rebase failed")
}

// finishSync checks every branch, records the new parent heads, pushes and
// returns to the branch the sync started on.
func finishSync(cfg *stack.Config, state *syncState) error {
	for i := 1; i < len(state.Chain); i++ {
		if err := verifySynced(state, i); err != nil {
			reportUnexpected(state, err)
			return fmt.Errorf("sync stopped: a branch did not end up where expected")
		}
	}
	clearSyncState(state.Chain)
	branches := state.Chain[1:]
	syncErr := recordParentHeads(cfg, state, branches)
	var toPush []string
	for _, b := range branches {
		if !contains(state.Pushed, b) {
			toPush = append(toPush, b)
		}
	}
	if syncErr == nil && !pushSynced(state, toPush) {
		syncErr = fmt.Errorf("one or more branches failed to push")
	}
	if err := restoreOriginal(state); err != nil {
		return err
	}
	if syncErr != nil {
		return syncErr
	}
	fmt.Println()
	ui.PrintSuccess(fmt.Sprintf("Stack sync complete. %d branches updated.", len(branches)))
	return nil
}

func restoreOriginal(state *syncState) error {
	switch {
	case state.Original != "":
		if err := git.Checkout(state.Original); err != nil {
			return fmt.Errorf("failed to restore %s: %w", state.Original, err)
		}
	case state.OriginalSHA != "":
		if _, err := git.Run("checkout", "--quiet", "--detach", state.OriginalSHA); err != nil {
			return fmt.Errorf("failed to restore the detached HEAD at %s: %w", safeShort(state.OriginalSHA, 7), err)
		}
	}
	return nil
}

func recordParentHeads(cfg *stack.Config, state *syncState, branches []string) error {
	heads, _ := state.view()
	for _, b := range branches {
		p := state.Parents[indexOf(state.Chain, b)]
		sha, ok := heads[p]
		if !ok {
			return fmt.Errorf("branch %s disappeared during sync", p)
		}
		if meta, ok := cfg.Branches[b]; ok {
			meta.ParentHead = sha
		}
	}
	if err := cfg.Save(); err != nil {
		return fmt.Errorf("failed to save stack: %w", err)
	}
	return nil
}

func pushSynced(state *syncState, branches []string) bool {
	if len(branches) == 0 {
		return true
	}
	fmt.Println()
	fmt.Println("  Pushing updated branches...")
	ok := true
	heads, _ := state.view()
	results := git.ForcePushBranches("origin", branches, state.Leases)
	for _, b := range branches {
		if err := results[b]; err != nil {
			ok = false
			ui.PrintWarning(fmt.Sprintf("Failed to push %s: %s", b, err))
		} else {
			ui.PrintSuccess(fmt.Sprintf("Pushed %s", b))
			if !contains(state.Pushed, b) {
				state.Pushed = append(state.Pushed, b)
			}
			// Any later push of b must expect what was just pushed.
			if state.Leases == nil {
				state.Leases = map[string]string{}
			}
			state.Leases[b] = heads[b]
		}
	}
	return ok
}

// verifySynced checks that chain[i] sits on its parent's current tip and
// holds no more commits on top of it than it had after its fork point, so a
// rebase that skipped the branch or dragged in someone else's commits is
// caught before anything is pushed.
func verifySynced(state *syncState, i int) error {
	b, p := state.Chain[i], state.Parents[i]
	heads, graph := state.view()
	parentTip, tip := heads[p], heads[b]
	if parentTip == "" || tip == "" {
		return fmt.Errorf("%s or %s no longer exists", b, p)
	}
	if !graph.IsAncestor(parentTip, tip) {
		return fmt.Errorf("%s does not contain the current %s", b, p)
	}
	// The parent contains the root, so this counts every commit of b's
	// that the parent lacks.
	own := state.OwnCommits[b]
	if got := graph.CountNew(parentTip, tip); got < 0 || got > own {
		return fmt.Errorf("%s has %d commits on top of %s, but only %d of its own", b, got, p, own)
	}
	return nil
}

// reportUnexpected stops a sync whose rebase finished but left a branch
// somewhere unexpected. It puts every branch it rewrote and hasn't pushed
// back where it was before the sync, and returns to the starting branch.
func reportUnexpected(state *syncState, err error) {
	ui.PrintError("Sync stopped: " + err.Error() + ". Nothing more was pushed.")
	state.failed = true
	restored, kept, left := restoreOldHeads(state)
	state.forget()
	// A run that put every branch back where it found them changed nothing,
	// so a saved state is kept: for --continue it still describes the repo,
	// and for a fresh sync it is the earlier stopped sync, untouched.
	keep := len(kept) == 0 && len(left) == 0
	if !keep {
		clearSyncState(state.Chain)
	}
	if len(restored) > 0 {
		when := "the sync"
		if state.resumed {
			when = "gx sync --continue"
		}
		fmt.Printf("  Put %s back where %s before %s.\n", strings.Join(restored, ", "), wasWere(len(restored)), when)
	}
	if len(kept) > 0 {
		fmt.Printf("  Left %s as %s: changed outside this run of gx sync.\n", strings.Join(kept, ", "), isAre(len(kept)))
	}
	if len(left) > 0 {
		fmt.Println("  These branches could not be put back; to do it by hand:")
		for _, b := range left {
			fmt.Printf("    git branch -f %s %s\n", b, state.restorePoint(b))
		}
		fmt.Println("  (use git reset --keep <commit> for the branch you are on)")
	}
	if keep && state.resumed {
		fmt.Println("  The stopped sync is kept: run gx sync --continue again, or gx sync to start over.")
	}
	if err := restoreOriginal(state); err != nil {
		ui.PrintWarning(err.Error())
	}
}

func wasWere(n int) string {
	if n == 1 {
		return "it was"
	}
	return "they were"
}

func isAre(n int) string {
	if n == 1 {
		return "it is"
	}
	return "they are"
}

// restorePoint returns the commit a failed run puts b back on: where this run
// found it.
func (s *syncState) restorePoint(b string) string {
	if sha, ok := s.start[b]; ok {
		return sha
	}
	return s.OldHeads[b]
}

// restoreOldHeads moves each chain branch that this run of the sync rewrote
// but didn't push back to where this run found it (its pre-sync commit for a
// fresh sync). A branch is only moved while
// it is still where this run's rebase left it, so commits made after the
// sync started (like a resolved conflict) are never thrown away; those
// branches are returned in kept. Each move is a compare-and-swap against the
// commit the branch is on now. It also returns the branches it couldn't move.
func restoreOldHeads(state *syncState) (restored, kept, left []string) {
	if git.RebaseInProgress() {
		return nil, nil, append(left, state.Chain[1:]...)
	}
	heads := git.LocalBranchHeads()
	current, _ := git.CurrentBranch()
	for _, b := range state.Chain[1:] {
		old, now := state.restorePoint(b), heads[b]
		if now == old || contains(state.Pushed, b) {
			continue
		}
		if now != "" && now != state.rewritten[b] {
			kept = append(kept, b)
			continue
		}
		var err error
		switch {
		case now == "":
			err = fmt.Errorf("branch %s no longer exists", b)
		case b == current:
			_, err = git.Run("reset", "--quiet", "--keep", old)
		default:
			_, err = git.Run("update-ref", "-m", "gx sync: put back after a failed sync", "refs/heads/"+b, old, now)
		}
		if err != nil {
			left = append(left, b)
		} else {
			restored = append(restored, b)
		}
	}
	return restored, kept, left
}

// updateRefsBlocker returns why a single `git rebase --update-refs` can't
// sync this chain correctly, or "" if it can. It only updates the branches
// it finds inside the rebased range, so every branch must still contain its
// parent's tip, and no other branch may point into that range (it would be
// moved along).
func updateRefsBlocker(state *syncState, heads map[string]string) string {
	chain := state.Chain
	if !git.SupportsUpdateRefs() {
		return "Git < 2.38"
	}
	if !isLinearChain(state) {
		return "the stack has siblings"
	}
	for i := 2; i < len(chain); i++ {
		if state.ForkPoints[chain[i]] != heads[chain[i-1]] {
			return fmt.Sprintf("%s is not based on the current %s", chain[i], chain[i-1])
		}
	}
	fork := state.ForkPoints[chain[1]]
	if fork == "" {
		return "no common history"
	}
	tip := heads[chain[len(chain)-1]]
	inRange := make(map[string]bool)
	merges := false
	for _, line := range strings.Split(git.RunUnchecked("rev-list", "--parents", fork+".."+tip), "\n") {
		if f := strings.Fields(line); len(f) > 0 {
			inRange[f[0]] = true
			merges = merges || len(f) > 2
		}
	}
	// A rebase flattens merges, and a child that merged its parent would
	// have its own commits moved into the parent.
	if merges {
		return "the stack contains merge commits"
	}
	// --update-refs only moves branches whose tip it replays: a branch with
	// no commits of its own would stay behind.
	for _, b := range chain[1 : len(chain)-1] {
		if !inRange[heads[b]] {
			return fmt.Sprintf("%s has no commits of its own", b)
		}
	}
	moving := make(map[string]bool, len(chain))
	for _, b := range chain[1:] {
		moving[b] = true
	}
	for _, name := range sortedKeys(heads) {
		if !moving[name] && inRange[heads[name]] {
			return fmt.Sprintf("branch %s points into the stack and would be moved too", name)
		}
	}
	return ""
}

// updateRefsResult is how a single --update-refs rebase of the whole chain went.
type updateRefsResult int

const (
	updateRefsDone     updateRefsResult = iota // every branch is rebased
	updateRefsFailed                           // it failed; see syncStopped
	updateRefsConflict                         // it hit a conflict and was aborted: nothing changed
)

// syncUpdateRefs rebases a linear chain with one `git rebase --update-refs`.
// On a conflict it aborts that rebase, which puts every branch back, so the
// caller can redo the chain branch by branch and stop in the branch that
// conflicts. Left stopped, the --update-refs rebase would move every branch
// at once when the user finishes it, and gx sync --continue could no longer
// tell the commits that rebase made from ones the user changed afterwards.
func syncUpdateRefs(state *syncState) updateRefsResult {
	chain := state.Chain
	root, tip := chain[0], chain[len(chain)-1]
	fmt.Printf("  Rebasing stack onto %s (using --update-refs)...\n", root)
	heads, _ := state.view()
	rootSHA := heads[root]
	// --update-refs never moves a branch that is checked out, and the branch
	// sync was started from still counts as checked out while git rebases
	// another one. Start from the tip so only the tip is checked out, and
	// the rebase moves it directly.
	if err := git.Checkout(tip); err != nil {
		ui.PrintError(fmt.Sprintf("Failed to check out %s: %s", tip, err))
		return updateRefsFailed
	}
	state.Stopped = chain[1]
	out, err := git.RunCombined(append([]string{"rebase", "--update-refs", "--onto", rootSHA, state.ForkPoints[chain[1]]}, git.NotAnOption(tip)...)...)
	state.forget()
	if err != nil {
		if !git.RebaseInProgress() {
			handleRebaseConflict(out, "gx sync --continue")
			return updateRefsFailed
		}
		if abortOut, err := git.RunCombined("rebase", "--abort"); err != nil {
			ui.PrintError("Rebase conflict encountered, and git rebase --abort failed: " + strings.TrimSpace(abortOut))
			fmt.Println("  Finish or abort the rebase by hand, then run gx sync again.")
			// Nothing is saved or pushed, and a saved state of an earlier
			// stopped sync is left as it was.
			state.failed = true
			state.abortFailed = true
			return updateRefsFailed
		}
		state.Stopped = ""
		return updateRefsConflict
	}
	state.Stopped = ""
	state.noteRewritten(chain[1:]...)
	for i := 1; i < len(chain); i++ {
		if err := verifySynced(state, i); err != nil {
			reportUnexpected(state, err)
			return updateRefsFailed
		}
		ui.PrintSuccess(fmt.Sprintf("Rebased %s", chain[i]))
	}
	return updateRefsDone
}

// syncOnto rebases each branch that isn't already on its parent's current
// tip, moving only the commits after its fork point.
func syncOnto(state *syncState) bool {
	fmt.Println("  Rebasing stack (using --onto)...")
	for i := 1; i < len(state.Chain); i++ {
		b := state.Chain[i]
		if verifySynced(state, i) != nil {
			heads, _ := state.view()
			state.Stopped = b
			out, err := git.RunCombined(git.RebaseArgs("--onto", heads[state.Parents[i]], state.ForkPoints[b], b)...)
			state.forget()
			if err != nil {
				handleRebaseConflict(out, "gx sync --continue")
				return false
			}
			state.Stopped = ""
			state.noteRewritten(b)
			if err := verifySynced(state, i); err != nil {
				reportUnexpected(state, err)
				return false
			}
		}
		ui.PrintSuccess(fmt.Sprintf("Rebased %s", b))
	}
	return true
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

// trunkNames returns the branches sync must never rebase or force-push:
// the configured trunk, the repository's detected head branch, and main and
// master.
func trunkNames(cfg *stack.Config) map[string]bool {
	names := map[string]bool{"main": true, "master": true}
	if cfg.Meta.MainBranch != "" {
		names[cfg.Meta.MainBranch] = true
	}
	if h := git.HeadBranch(); h != "" {
		names[h] = true
	}
	return names
}

// checkTrunkNotRebased refuses a plan that would rebase and force-push a
// trunk branch: only chain[0] stays where it is.
func checkTrunkNotRebased(cfg *stack.Config, chain []string) error {
	trunks := trunkNames(cfg)
	for _, b := range chain[1:] {
		if trunks[b] {
			return fmt.Errorf("refusing to sync: %s is a trunk branch and would be rebased onto %s. A trunk can only be the first branch of a sync", b, chain[indexOf(chain, b)-1])
		}
	}
	return nil
}

// explicitChain turns the branches given on the command line into the chain
// to sync. The first branch is the root (or the trunk, when it is listed),
// and it is never rebased. Duplicates are dropped, and a tracked branch whose
// stack parent was left out is preceded by that parent (returned in added),
// so its commits aren't dropped. A branch stacked on something outside the
// sync entirely is refused, as is an order that would rebase the root.
func explicitChain(cfg *stack.Config, args []string) (chain, added []string, err error) {
	var list []string
	member := make(map[string]bool, len(args))
	for _, b := range args {
		if !member[b] {
			member[b] = true
			list = append(list, b)
		}
	}
	root := list[0]
	trunks := trunkNames(cfg)
	for _, b := range list {
		if trunks[b] {
			root = b
			break
		}
	}
	// The root can't be stacked on another branch of the sync: it would have
	// to be rebased onto it. A cycle back to the root is reported later.
	var above []string
	seen := map[string]bool{root: true}
	p := cfg.ParentOf(root)
	for ; p != "" && !seen[p]; p = cfg.ParentOf(p) {
		seen[p] = true
		above = append(above, p)
	}
	if p != root {
		for _, a := range above {
			if member[a] {
				return nil, nil, fmt.Errorf("%s is listed first, but it is stacked on %s, which is also listed. Put %s first", root, a, a)
			}
		}
	}
	ordered := []string{root}
	for _, b := range list {
		if b == root {
			continue
		}
		// Walk up the recorded parents until one is part of the sync.
		var missing []string
		seen := map[string]bool{b: true}
		p := cfg.ParentOf(b)
		for p != "" && !member[p] && !seen[p] {
			seen[p] = true
			missing = append(missing, p)
			p = cfg.ParentOf(p)
		}
		if len(missing) > 0 && !member[p] {
			return nil, nil, fmt.Errorf("%s is stacked on %s, which is not part of this sync and not stacked on %s. Sync %s with its own stack, or move it onto %s first with gx retarget %s %s", b, missing[0], root, b, root, b, root)
		}
		for j := len(missing) - 1; j >= 0; j-- {
			if !member[missing[j]] {
				member[missing[j]] = true
				added = append(added, missing[j])
				ordered = append(ordered, missing[j])
			}
		}
		ordered = append(ordered, b)
	}
	chain = stack.TopoSortWith(cfg, ordered)
	if chain[0] != root {
		return nil, nil, fmt.Errorf("%s is listed first, but it is stacked on %s, which is also listed. Put %s first", root, cfg.ParentOf(root), chain[0])
	}
	return chain, added, nil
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

// isLinearChain returns true if every branch of the chain is rebased onto
// the branch just before it, meaning no two branches being synced share a
// parent. Branches outside the chain, like another stack on the same trunk,
// don't matter: --update-refs only moves what it replays, and anything
// pointing into the rebased range is refused separately.
func isLinearChain(state *syncState) bool {
	for i := 2; i < len(state.Chain); i++ {
		if state.Parents[i] != state.Chain[i-1] {
			return false
		}
	}
	return true
}

func indexOf(list []string, s string) int {
	for i, v := range list {
		if v == s {
			return i
		}
	}
	return -1
}

func contains(list []string, s string) bool {
	return indexOf(list, s) >= 0
}
