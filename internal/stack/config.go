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
	parentHead, _ := git.Run("rev-parse", parent)
	cfg.Branches[child] = &BranchMeta{Parent: parent, ParentHead: parentHead}
	return cfg.Save()
}

// UpdateParentHead updates the stored parent HEAD for a branch.
func UpdateParentHead(child, newHead string) error {
	cfg, err := Load()
	if err != nil {
		return err
	}
	if meta, ok := cfg.Branches[child]; ok {
		meta.ParentHead = newHead
		return cfg.Save()
	}
	return nil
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

// ParentHead returns the stored parent HEAD SHA, or empty string.
func ParentHead(branch string) string {
	cfg, err := Load()
	if err != nil {
		return ""
	}
	return cfg.ParentHeadOf(branch)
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
	cfg.removeBranch(branch)
	return cfg.Save()
}

func (c *Config) removeBranch(branch string) {
	newParent := c.Meta.MainBranch
	if meta, ok := c.Branches[branch]; ok {
		newParent = meta.Parent
	}
	delete(c.Branches, branch)
	for name, meta := range c.Branches {
		if meta.Parent != branch {
			continue
		}
		if newParent == "" || newParent == name || newParent == branch {
			delete(c.Branches, name)
		} else {
			meta.Parent = newParent
		}
	}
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
	sort.Strings(gone)
	for _, name := range gone {
		cfg.removeBranch(name)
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
