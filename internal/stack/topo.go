package stack

// TopoSortWith sorts branches so parents always come before children,
// using an already-loaded config to avoid redundant Load calls. Branches
// that don't depend on each other keep the order they were given in, so a
// chain like "main feature-a feature-b" without stack metadata stays as
// written instead of being sorted by name.
func TopoSortWith(cfg *Config, branches []string) []string {
	branchSet := make(map[string]bool, len(branches))
	for _, b := range branches {
		branchSet[b] = true
	}
	inDegree := make(map[string]int, len(branches))
	childrenOf := make(map[string][]string, len(branches))
	for _, b := range branches {
		if meta, ok := cfg.Branches[b]; ok && branchSet[meta.Parent] && meta.Parent != b {
			childrenOf[meta.Parent] = append(childrenOf[meta.Parent], b)
			inDegree[b]++
		}
	}

	// Kahn's algorithm, always taking the earliest ready branch in input order.
	result := make([]string, 0, len(branches))
	done := make(map[string]bool, len(branches))
	for len(result) < len(branches) {
		next := ""
		for _, b := range branches {
			if !done[b] && inDegree[b] == 0 {
				next = b
				break
			}
		}
		if next == "" {
			// A cycle: append the rest as given.
			for _, b := range branches {
				if !done[b] {
					done[b] = true
					result = append(result, b)
				}
			}
			break
		}
		done[next] = true
		result = append(result, next)
		for _, child := range childrenOf[next] {
			inDegree[child]--
		}
	}
	return result
}

// TopoSort sorts branches so parents always come before children.
func TopoSort(branches []string) []string {
	cfg, err := Load()
	if err != nil {
		return branches
	}
	return TopoSortWith(cfg, branches)
}
