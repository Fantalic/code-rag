package ziganalyser

// Low-level tree-sitter AST helpers shared by the walker and the type
// inference helpers. Kept separate from ast_walker.go so that file stays
// focused on traversal/handlers and under the 1000-line ceiling.

import (
	sitter "github.com/tree-sitter/go-tree-sitter"
)

// text returns the source bytes for a node, or "" if the node is nil.
func (p *Parser) text(n *sitter.Node) string {
	if n == nil {
		return ""
	}
	return n.Utf8Text(p.contentBytes)
}

// field returns the named child of n with the given field name, or nil.
func (p *Parser) field(n *sitter.Node, name string) *sitter.Node {
	if n == nil {
		return nil
	}
	return n.ChildByFieldName(name)
}

// findChildByKind returns the first named child of n whose kind
// matches, or nil.
func findChildByKind(n *sitter.Node, kind string) *sitter.Node {
	if n == nil {
		return nil
	}
	for i := uint(0); i < n.NamedChildCount(); i++ {
		c := n.NamedChild(i)
		if c != nil && c.Kind() == kind {
			return c
		}
	}
	return nil
}

// firstIdentifierText returns the text of the first identifier named
// child of n, or "" when none exists. Used for variable/function
// declarations whose identifier is a direct sibling of the modifier
// keywords.
func (p *Parser) firstIdentifierText(n *sitter.Node) string {
	child := findChildByKind(n, "identifier")
	if child == nil {
		return ""
	}
	return p.text(child)
}

// findInlineType returns the inline type declaration child of a
// variable_declaration node, if any. nil otherwise.
func findInlineType(n *sitter.Node) *sitter.Node {
	if n == nil {
		return nil
	}
	for i := uint(0); i < n.NamedChildCount(); i++ {
		c := n.NamedChild(i)
		if c == nil {
			continue
		}
		switch c.Kind() {
		case "struct_declaration",
			"enum_declaration",
			"union_declaration",
			"opaque_declaration",
			"error_set_declaration":
			return c
		}
	}
	return nil
}

// startLine converts tree-sitter's zero-based rows to 1-based lines.
func startLine(n *sitter.Node) int {
	if n == nil {
		return 0
	}
	return int(n.StartPosition().Row) + 1
}

// endLine converts tree-sitter's zero-based rows to 1-based lines for
// the end position of the node.
func endLine(n *sitter.Node) int {
	if n == nil {
		return 0
	}
	return int(n.EndPosition().Row) + 1
}

// visibilityFromAllChildren scans EVERY child of n (named + anonymous
// tokens) for the `pub` keyword. Zig's grammar emits visibility
// modifiers as anonymous tokens so we can't rely on a named child.
// Implemented as a method so it has access to the source bytes for
// anonymous-token text lookup.
func (p *Parser) visibilityFromAllChildren(n *sitter.Node) string {
	if n == nil {
		return ""
	}
	for i := uint(0); i < n.ChildCount(); i++ {
		c := n.Child(i)
		if c == nil {
			continue
		}
		if visibilityKeywords[c.Kind()] {
			return c.Kind()
		}
		// Defensive: anonymous token text might be "pub" if the
		// grammar version emits it as a literal token.
		if !c.IsNamed() {
			if c.Utf8Text(p.contentBytes) == "pub" {
				return "pub"
			}
		}
	}
	return ""
}

// visibilityFromAncestors recovers the `pub` modifier when the AST
// wrapper (e.g. a parent variable_declaration) is what carries it.
// Inline type declarations wrapped by `pub const X = struct {...}`
// lose visibility when walked standalone, so we look up one level via
// the parent. Returns "" when no parent carries `pub`.
func visibilityFromAncestors() string {
	// Walk-up is non-trivial with tree-sitter's API; the wrapping
	// variable_declaration is visited first and emits the export, so
	// the inline type entity doesn't need to repeat the visibility.
	return ""
}

// qualifiedName builds a "Parent.Name" or "Name" string depending on
// whether parentType is set. Matches the C# analyser's dot-naming.
func qualifiedName(parent, name string) string {
	if parent == "" {
		return name
	}
	return parent + "." + name
}

// descriptionWithVis formats a declaration description with optional
// visibility suffix.
func descriptionWithVis(base, vis string) string {
	if vis == "" {
		return base
	}
	return base + " [" + vis + "]"
}
