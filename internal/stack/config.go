// Package stack manages the .git/gx/stack.json configuration and branch tree.
package stack

import (
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
	"sort"
	"strings"
	"time"

	"github.com/mubbie/gx-cli/internal/git"
)

// BranchMeta stores the relationship and state for a stacked branch.
type BranchMeta struct {
	Parent     string `json:"parent"`
	ParentHead string `json:"parent_head"`
	PRNumber   *int   `json:"pr_number,omitempty"`
	// LandedParent is set when gx moved the branch to Parent because its old
	// parent, named here, was deleted after landing in Parent. The branch may
	// still carry that parent's commits, up to ParentHead; retarget leaves
	// them out. Syncing or retargeting the branch clears it.
	LandedParent string `json:"landed_parent,omitempty"`
}

// Metadata stores global config info.
type Metadata struct {
	MainBranch  string `json:"main_branch"`
	LastUpdated string `json:"last_updated"`
}

// Config is the in-memory representation of stack.json.
type Config struct {
	Branches map[string]*BranchMeta `json:"branches"`
	Meta     Metadata               `json:"metadata"`
}

// configDir returns the path to .git/gx/.
func configDir() (string, error) {
	// Use the common git dir so linked worktrees share one stack config
	// (and so it works at all when .git is a file rather than a directory).
	dir, err := git.CommonDir()
	if err != nil {
		return "", err
	}
	return filepath.Join(dir, "gx"), nil
}

// configPath returns the path to .git/gx/stack.json.
func configPath() (string, error) {
	dir, err := configDir()
	if err != nil {
		return "", err
	}
	return filepath.Join(dir, "stack.json"), nil
}

// Load reads stack.json from disk. Returns empty config if missing.
func Load() (*Config, error) {
	path, err := configPath()
	if err != nil {
		return nil, err
	}

	data, err := os.ReadFile(path)
	if os.IsNotExist(err) {
		return &Config{
			Branches: make(map[string]*BranchMeta),
			Meta:     Metadata{MainBranch: git.HeadBranch()},
		}, nil
	}
	if err != nil {
		return nil, err
	}

	var cfg Config
	if err := json.Unmarshal(data, &cfg); err != nil {
		return nil, fmt.Errorf("corrupt stack.json: %w", err)
	}
	if cfg.Branches == nil {
		cfg.Branches = make(map[string]*BranchMeta)
	}

	// Migrate legacy {"relationships": {"child": "parent"}} format
	var raw map[string]json.RawMessage
	if err := json.Unmarshal(data, &raw); err != nil || raw == nil {
		return nil, fmt.Errorf("corrupt stack.json: expected a JSON object")
	}
	for _, key := range []string{"branches", "relationships", "metadata"} {
		if string(raw[key]) == "null" {
			return nil, fmt.Errorf("corrupt stack.json: null %s", key)
		}
	}
	if legacy, ok := raw["relationships"]; ok && raw["branches"] == nil {
		var relationships map[string]string
		if err := json.Unmarshal(legacy, &relationships); err != nil {
			return nil, fmt.Errorf("corrupt stack.json: %w", err)
		}
		for child, parent := range relationships {
			cfg.Branches[child] = &BranchMeta{Parent: parent}
		}
	}
	for child, meta := range cfg.Branches {
		if meta == nil || meta.Parent == "" {
			return nil, fmt.Errorf("corrupt stack.json: invalid parent for %s", child)
		}
	}
	if cfg.Meta.MainBranch == "" {
		cfg.Meta.MainBranch = git.HeadBranch()
	}
	return &cfg, nil
}

// Save writes the config to .git/gx/stack.json.
func (c *Config) Save() error {
	dir, err := configDir()
	if err != nil {
		return err
	}
	if err := os.MkdirAll(dir, 0o755); err != nil {
		return err
	}

	c.Meta.LastUpdated = time.Now().UTC().Format(time.RFC3339)
	data, err := json.MarshalIndent(c, "", "  ")
	if err != nil {
		return err
	}

	path, err := configPath()
	if err != nil {
		return err
	}

	// Atomic write: temp file + rename
	tmp := path + ".tmp"
	if err := os.WriteFile(tmp, data, 0o644); err != nil {
		return err
	}
	return os.Rename(tmp, path)
}

// RecordRelationship adds or updates a parent-child relationship.
func RecordRelationship(child, parent string) error {
	cfg, err := Load()
	if err != nil {
		return err
	}
	parentHead, _ := git.Run("rev-parse", "--verify", "-q", "refs/heads/"+parent)
	cfg.Branches[child] = &BranchMeta{Parent: parent, ParentHead: parentHead}
	return cfg.Save()
}

// ParentOf returns the parent from an already-loaded config.
func (c *Config) ParentOf(branch string) string {
	if meta, ok := c.Branches[branch]; ok {
		return meta.Parent
	}
	return ""
}

// ParentHeadOf returns the stored parent HEAD SHA from an already-loaded config.
func (c *Config) ParentHeadOf(branch string) string {
	if meta, ok := c.Branches[branch]; ok {
		return meta.ParentHead
	}
	return ""
}

// LandedParentOf returns the deleted parent whose commits the branch may
// still carry (see BranchMeta.LandedParent), or empty string.
func (c *Config) LandedParentOf(branch string) string {
	if meta, ok := c.Branches[branch]; ok {
		return meta.LandedParent
	}
	return ""
}

// ChildrenOf returns all branches that have the given branch as their parent.
func (c *Config) ChildrenOf(branch string) []string {
	var result []string
	for name, meta := range c.Branches {
		if meta.Parent == branch {
			result = append(result, name)
		}
	}
	sort.Strings(result)
	return result
}

// StackChainOf walks up from branch to root, returns [root, ..., branch].
func (c *Config) StackChainOf(branch string) []string {
	chain := []string{branch}
	visited := map[string]bool{branch: true}
	current := branch
	for {
		meta, ok := c.Branches[current]
		if !ok {
			break
		}
		if visited[meta.Parent] {
			break
		}
		visited[meta.Parent] = true
		chain = append(chain, meta.Parent)
		current = meta.Parent
	}
	for i, j := 0, len(chain)-1; i < j; i, j = i+1, j-1 {
		chain[i], chain[j] = chain[j], chain[i]
	}
	return chain
}

// CycleFrom follows parents up from branch and returns the loop it runs
// into, e.g. [A B A], or nil when the walk ends at an untracked branch.
func (c *Config) CycleFrom(branch string) []string {
	seen := make(map[string]int)
	var path []string
	for cur := branch; ; {
		if i, ok := seen[cur]; ok {
			return append(path[i:], cur)
		}
		seen[cur] = len(path)
		path = append(path, cur)
		meta, ok := c.Branches[cur]
		if !ok {
			return nil
		}
		cur = meta.Parent
	}
}

// DescendantsOf walks down from branch, returns all descendants in order.
func (c *Config) DescendantsOf(branch string) []string {
	var result []string
	visited := map[string]bool{branch: true}
	var walk func(current string)
	walk = func(current string) {
		for _, child := range c.ChildrenOf(current) {
			if visited[child] {
				continue
			}
			visited[child] = true
			result = append(result, child)
			walk(child)
		}
	}
	walk(branch)
	return result
}

// Parent returns the parent branch name, or empty string.
func Parent(branch string) string {
	cfg, err := Load()
	if err != nil {
		return ""
	}
	return cfg.ParentOf(branch)
}

// Children returns all branches that have the given branch as their parent.
func Children(branch string) []string {
	cfg, err := Load()
	if err != nil {
		return nil
	}
	return cfg.ChildrenOf(branch)
}

// StackChain walks up from branch to root, returns [root, ..., branch].
func StackChain(branch string) []string {
	cfg, err := Load()
	if err != nil {
		return []string{branch}
	}
	return cfg.StackChainOf(branch)
}

// Descendants walks down from branch, returns all descendants in order.
func Descendants(branch string) []string {
	cfg, err := Load()
	if err != nil {
		return nil
	}
	return cfg.DescendantsOf(branch)
}

// RemoveBranch removes a branch from the config. Branches stacked on it are
// re-parented onto its parent, so deleting a branch never drops the rest of
// its stack from the config.
func RemoveBranch(branch string) error {
	cfg, err := Load()
	if err != nil {
		return err
	}
	cfg.removeBranch(branch, landedIn)
	return cfg.Save()
}

// landedIn reports whether the commits up to sha are in branch or in
// origin/<branch>, which has them first when a PR was merged and the local
// branch isn't updated yet (merged, rebased, cherry-picked or squashed).
// Unknown counts as not landed.
func landedIn(branch, sha string) bool {
	for _, ref := range []string{"refs/heads/" + branch, "refs/remotes/origin/" + branch} {
		tip, err := git.Run("rev-parse", "--verify", "-q", ref)
		if err == nil && tip != "" && git.Integrated(tip, sha) {
			return true
		}
	}
	return false
}

// removeBranch drops branch from the config and moves its children onto its
// parent. A child's parent_head marks where the child's own commits start,
// and retarget leaves out everything before it. It still points at the
// removed branch, which is right when that branch's work has landed in the
// new parent: LandedParent then tells retarget there is something to leave
// out. Otherwise parent_head is moved back to where the removed branch
// started, so the child keeps those commits instead of losing them.
// landed may be nil to skip that check (the child keeps its parent_head).
func (c *Config) removeBranch(branch string, landed func(parent, sha string) bool) {
	newParent := c.Meta.MainBranch
	removedHead, removedLanded := "", ""
	if meta, ok := c.Branches[branch]; ok {
		newParent = meta.Parent
		removedHead, removedLanded = meta.ParentHead, meta.LandedParent
	}
	delete(c.Branches, branch)
	for _, name := range sortedNames(c.Branches) {
		meta := c.Branches[name]
		if meta.Parent != branch {
			continue
		}
		if newParent == "" || newParent == name || newParent == branch {
			delete(c.Branches, name)
			continue
		}
		meta.Parent = newParent
		if landed == nil || meta.ParentHead == "" {
			continue
		}
		if landed(newParent, meta.ParentHead) {
			meta.LandedParent = branch
		} else {
			meta.ParentHead, meta.LandedParent = removedHead, removedLanded
		}
	}
}

func sortedNames(m map[string]*BranchMeta) []string {
	names := make([]string, 0, len(m))
	for name := range m {
		names = append(names, name)
	}
	sort.Strings(names)
	return names
}

// ParentsFirst sorts names so that a branch comes after the ones it is
// stacked on. Removed in that order, a child is always moved onto a branch
// that is still there, where the check for landed commits can look.
func (c *Config) ParentsFirst(names []string) []string {
	depth := make(map[string]int, len(names))
	for _, name := range names {
		depth[name] = len(c.StackChainOf(name))
	}
	sorted := append([]string(nil), names...)
	sort.Slice(sorted, func(i, j int) bool {
		if depth[sorted[i]] != depth[sorted[j]] {
			return depth[sorted[i]] < depth[sorted[j]]
		}
		return sorted[i] < sorted[j]
	})
	return sorted
}

// CleanDeleted removes entries for branches that no longer exist locally,
// re-parenting their children (see RemoveBranch).
func CleanDeleted() error {
	cfg, err := Load()
	if err != nil {
		return err
	}
	existing := make(map[string]bool)
	out := git.RunUnchecked("for-each-ref", "--format=%(refname)", "refs/heads/")
	for _, ref := range strings.Split(out, "\n") {
		if name := strings.TrimPrefix(ref, "refs/heads/"); name != "" && name != ref {
			existing[name] = true
		}
	}
	var gone []string
	for name := range cfg.Branches {
		if !existing[name] {
			gone = append(gone, name)
		}
	}
	if len(gone) == 0 {
		return nil
	}
	for _, name := range cfg.ParentsFirst(gone) {
		cfg.removeBranch(name, landedIn)
	}
	return cfg.Save()
}

// ConfigExists returns true if .git/gx/stack.json exists.
func ConfigExists() bool {
	path, err := configPath()
	if err != nil {
		return false
	}
	_, err = os.Stat(path)
	return err == nil
}

// ConfiguredTrunk returns the trunk recorded by gx init (--trunk), or "" when
// there is no readable stack config.
func ConfiguredTrunk() string {
	if !ConfigExists() {
		return ""
	}
	cfg, err := Load()
	if err != nil {
		return ""
	}
	return cfg.Meta.MainBranch
}
