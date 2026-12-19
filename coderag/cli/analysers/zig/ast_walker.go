package ziganalyser

// tree-sitter-zig based extractor. The walker mirrors the structure of
// the C# analyser's ast_walker.go: drive the visitor from the root,
// detect declaration kinds by node type, and dispatch to per-kind
// handlers. Resolution of call sites and type references goes through
// the GlobalIndex populated in index.go.
//
// Notable Zig-AST facts this file relies on (verified by inspecting
// tree-sitter-zig output):
//   - Modifiers like `pub` and declaration keywords like `const`/`fn`
//     are anonymous TOKEN children, not named nodes.
//   - For `pub const X = struct {...};` the identifier X is a direct
//     sibling of the inline struct_declaration under
//     variable_declaration — there's no `_variable_declaration_header`
//     wrapper named node.
//   - For `pub fn name(...) RetType { ... }` the identifier is a direct
//     sibling of parameters / return-type / body — no
//     `_function_prototype` named wrapper in the current grammar
//     revision.

import (
	"fmt"
	"strings"

	sitter "github.com/tree-sitter/go-tree-sitter"
	zig "github.com/tree-sitter-grammars/tree-sitter-zig/bindings/go"
)

// visibilityKeywords gates the EXPORTS list. Only `pub` is exposed in
// the entity model for now.
var visibilityKeywords = map[string]bool{
	"pub": true,
}

func (p *Parser) parse() {
	parser := sitter.NewParser()
	defer parser.Close()
	if err := parser.SetLanguage(sitter.NewLanguage(zig.Language())); err != nil {
		// Grammar ABI mismatch — nothing sensible to extract.
		return
	}
	tree := parser.Parse(p.contentBytes, nil)
	if tree == nil {
		return
	}
	defer tree.Close()
	p.walkRoot(tree.RootNode())
}

// walkRoot visits the top-level container of a Zig source file.
func (p *Parser) walkRoot(root *sitter.Node) {
	p.walkContainerMembers(root, "")
}

// walkContainerMembers walks a node whose children are top-level
// declarations / container fields. parentType is the enclosing type
// name (empty at file scope).
func (p *Parser) walkContainerMembers(node *sitter.Node, parentType string) {
	for i := uint(0); i < node.NamedChildCount(); i++ {
		child := node.NamedChild(i)
		if child == nil {
			continue
		}
		p.walkDecl(child, parentType)
	}
}

// walkDecl dispatches a single declaration node to the right handler.
// Returns the qualified name it produced ("" for non-declarations).
func (p *Parser) walkDecl(n *sitter.Node, parentType string) string {
	if n == nil {
		return ""
	}

	switch n.Kind() {
	case "function_declaration":
		return p.handleFunction(n, parentType)
	case "variable_declaration":
		return p.handleVariable(n, parentType)
	case "test_declaration":
		p.handleTest(n, parentType)
		return ""
	case "comptime_declaration":
		return p.handleComptime(n, parentType)
	case "using_namespace_declaration":
		p.handleUsing(n)
		return ""
	case "container_field":
		p.handleContainerField(n, parentType)
		return ""
	case "struct_declaration",
		"enum_declaration",
		"union_declaration",
		"opaque_declaration":
		// Standalone inline type declarations have no enclosing
		// variable_declaration so we can't read the modifier here;
		// leave visibility empty (the parser still records the entity).
		return p.handleInlineTypeDecl(n, parentType, "")
	case "error_set_declaration":
		return p.handleErrorSet(n, parentType)
	}
	return ""
}

// handleFunction processes `fn name(...) [body]`.
// Visibility is detected by scanning ALL children (including anonymous
// tokens) for the `pub` keyword.
func (p *Parser) handleFunction(n *sitter.Node, parentType string) string {
	name := p.firstIdentifierText(n)
	if name == "" {
		return ""
	}

	qualified := qualifiedName(parentType, name)
	vis := p.visibilityFromAllChildren(n)
	body := findChildByKind(n, "block")

	p.addEntity(Entity{
		Name:        qualified,
		Type:        EntityFunction,
		Description: descriptionWithVis("fn "+name, vis),
		FilePath:    p.sourcePath,
		LineNo:      startLine(n),
		EndLine:     endLine(n),
		Visibility:  vis,
	})

	if parentType != "" {
		p.addRelation(Relation{
			Source:      parentType,
			Target:      qualified,
			Description: parentType + " has method " + name,
			Keywords:    "method, defines",
			Weight:      0.8,
		})
	}

	if vis == "pub" {
		p.exports = append(p.exports, qualified)
	}

	// Walk body for call sites — only when the function is well-formed.
	if body != nil {
		prevFn := p.currentFn
		prevType := p.currentType
		prevScope := p.scope
		p.currentFn = qualified
		p.currentType = parentType
		p.scope = p.scope.Push()
		p.recordParameters(findChildByKind(n, "parameters"))
		p.walkBlock(body)
		p.scope = prevScope
		p.currentType = prevType
		p.currentFn = prevFn
	}

	return qualified
}

// recordParameters registers every fn parameter name in the current
// scope so a later call expression reusing the parameter name is
// correctly suppressed from cross-file resolution. When the parameter
// has a known project type (e.g. `world: *World`), that type is stored
// so `world.method(...)` can resolve to `World.method`.
func (p *Parser) recordParameters(params *sitter.Node) {
	if params == nil {
		return
	}
	for i := uint(0); i < params.NamedChildCount(); i++ {
		child := params.NamedChild(i)
		if child == nil || child.Kind() != "parameter" {
			continue
		}
		nameNode := findChildByKind(child, "identifier")
		if nameNode != nil {
			p.scope.Declare(p.text(nameNode), p.parameterTypeName(child))
		}
	}
}

// handleVariable processes `const|var name [: type] = expr;`.
// When the RHS is an inline type declaration (struct/enum/union/opaque/
// error_set), emit ONLY the type entity (not a separate CONST) so the
// knowledge graph sees one node per declaration. Walk the RHS for
// `@import` calls so the IMPORTS header is populated.
func (p *Parser) handleVariable(n *sitter.Node, parentType string) string {
	name := p.firstIdentifierText(n)
	if name == "" {
		return ""
	}

	qualified := qualifiedName(parentType, name)
	vis := p.visibilityFromAllChildren(n)

	inlineType := findInlineType(n)
	if inlineType != nil {
		// Inline type declaration: emit the type entity (not a separate
		// CONST) so callers see exactly one entity per declaration.
		if inlineType.Kind() == "error_set_declaration" {
			p.handleErrorSet(inlineType, qualified)
		} else {
			p.handleInlineTypeDecl(inlineType, qualified, vis)
		}
	} else if p.hasImportInitializer(n) {
		// `const X = @import("...")` / `.Foo` is a name binding, not a
		// definition: the import itself is captured as an IMPORT entity
		// by the RHS walk below. Emitting a CONST here would create a
		// duplicate "X" that collides with the real type defined in the
		// imported file (e.g. `const Builder = @import("model_sdk.zig")
		// .Builder` shadowing the `Builder` struct).
	} else {
		p.addEntity(Entity{
			Name:        qualified,
			Type:        EntityConst,
			Description: descriptionWithVis("const "+name, vis),
			FilePath:    p.sourcePath,
			LineNo:      startLine(n),
			EndLine:     endLine(n),
			Visibility:  vis,
		})

		if parentType != "" {
			p.addRelation(Relation{
				Source:      parentType,
				Target:      qualified,
				Description: parentType + " has field " + name,
				Keywords:    "field, defines",
				Weight:      0.7,
			})
		}
	}

	if vis == "pub" {
		p.exports = append(p.exports, qualified)
	}

	// Walk the RHS expression for @import calls and other resolution-
	// worthy expressions (assignments, call expressions, etc.).
	p.walkVariableRHS(n)

	return qualified
}

// walkVariableRHS locates the expression to the right of `=` in a
// variable_declaration and walks it for call sites and imports.
// Inline type declarations (struct/enum/union/opaque/error_set) are
// skipped here — they have their own dedicated handler in
// handleVariable. Otherwise the walker would descend into function
// bodies a second time and emit duplicate CALL rows.
func (p *Parser) walkVariableRHS(n *sitter.Node) {
	if n == nil {
		return
	}
	if !isLocalVarDeclaration(n) {
		// Plain assignments (`x = expr;`, `a.b = expr;`, `x += expr;`)
		// are also parsed as variable_declaration, but their first named
		// child is an lvalue expression rather than a declared name.
		// Walking every named child catches the RHS regardless of the
		// lvalue shape (e.g. `actor.current_job = selectJob(...)`).
		p.walkNamedChildren(n)
		return
	}
	sawIdent := false
	for i := uint(0); i < n.NamedChildCount(); i++ {
		c := n.NamedChild(i)
		if c == nil {
			continue
		}
		if !sawIdent {
			if c.Kind() == "identifier" {
				sawIdent = true
			}
			continue
		}
		// Skip the inline type — it's already handled by handleVariable.
		if isInlineTypeKind(c.Kind()) {
			continue
		}
		p.walkExpression(c)
	}
}

// isInlineTypeKind returns true for node kinds that represent a type
// declaration rather than an expression. Used to keep walkVariableRHS
// from re-walking declaration bodies.
func isInlineTypeKind(kind string) bool {
	switch kind {
	case "struct_declaration",
		"enum_declaration",
		"union_declaration",
		"opaque_declaration",
		"error_set_declaration":
		return true
	}
	return false
}

// hasImportInitializer reports whether a variable_declaration's RHS is
// an `@import` binding (`const X = @import("foo")[...]`), whose name is
// a module alias rather than a real definition.
func (p *Parser) hasImportInitializer(vd *sitter.Node) bool {
	sawIdent := false
	for i := uint(0); i < vd.NamedChildCount(); i++ {
		c := vd.NamedChild(i)
		if c == nil {
			continue
		}
		if !sawIdent {
			if c.Kind() == "identifier" {
				sawIdent = true
			}
			continue
		}
		return p.exprRootedInImport(c)
	}
	return false
}

// exprRootedInImport returns true when an expression is an @import
// builtin, possibly followed by field accesses (`.Foo`).
func (p *Parser) exprRootedInImport(expr *sitter.Node) bool {
	for expr != nil {
		switch expr.Kind() {
		case "builtin_function":
			return p.builtinName(expr) == "import"
		case "field_expression":
			expr = p.field(expr, "object")
		default:
			return false
		}
	}
	return false
}

// builtinName returns the identifier of a builtin_function (e.g.
// "@import" -> "import"), or "".
func (p *Parser) builtinName(n *sitter.Node) string {
	for i := uint(0); i < n.NamedChildCount(); i++ {
		c := n.NamedChild(i)
		if c != nil && c.Kind() == "builtin_identifier" {
			return strings.TrimPrefix(p.text(c), "@")
		}
	}
	return ""
}

// handleTest processes `test "name" { ... }`.
func (p *Parser) handleTest(n *sitter.Node, parentType string) {
	name := ""
	for i := uint(0); i < n.NamedChildCount(); i++ {
		c := n.NamedChild(i)
		if c == nil {
			continue
		}
		if c.Kind() == "string" || c.Kind() == "multiline_string" || c.Kind() == "identifier" {
			name = p.text(c)
			break
		}
	}
	// Strip surrounding quotes from string literals so the entity name
	// doesn't carry the source's punctuation into the knowledge graph.
	name = strings.Trim(name, "\"")
	name = strings.Trim(name, "'")
	if name == "" {
		name = "anon"
	}

	qualified := qualifiedName(parentType, "test:"+name)
	p.addEntity(Entity{
		Name:        qualified,
		Type:        EntityTest,
		Description: "test " + name,
		FilePath:    p.sourcePath,
		LineNo:      startLine(n),
		EndLine:     endLine(n),
	})

	if body := findChildByKind(n, "block"); body != nil {
		// Test bodies don't produce call edges — they're verification
		// scaffolding rather than real callers. Bump isInsideTest so
		// handleCallExpression drops any calls the walk encounters.
		p.isInsideTest++
		p.walkBlock(body)
		p.isInsideTest--
	}
}

// handleComptime processes `comptime { ... }` blocks. We don't drill
// into them for calls (comptime evaluation order is ambiguous) but we
// still emit the entity so the name shows up in queries.
func (p *Parser) handleComptime(n *sitter.Node, parentType string) string {
	name := "comptime@" + fmt.Sprint(startLine(n))
	qualified := qualifiedName(parentType, name)
	p.addEntity(Entity{
		Name:        qualified,
		Type:        EntityConst,
		Description: "comptime block",
		FilePath:    p.sourcePath,
		LineNo:      startLine(n),
		EndLine:     endLine(n),
	})
	if body := findChildByKind(n, "block"); body != nil {
		p.walkBlock(body)
	}
	return qualified
}

// handleUsing processes `usingnamespace @import("foo")`.
func (p *Parser) handleUsing(n *sitter.Node) {
	path := extractImportPath(n)
	if path == "" {
		return
	}
	p.imports = append(p.imports, path)
	p.addEntity(Entity{
		Name:        "using:" + path,
		Type:        EntityUsing,
		Description: "usingnamespace " + path,
		FilePath:    p.sourcePath,
		LineNo:      startLine(n),
		EndLine:     endLine(n),
	})
}

// extractImportPath pulls the string literal out of a `usingnamespace`
// node. Zig's grammar only allows `@import("…")` here so we look for
// the first string child of the first builtin_function descendant.
func extractImportPath(n *sitter.Node) string {
	if n == nil {
		return ""
	}
	builtin := findChildByKind(n, "builtin_function")
	if builtin == nil {
		return ""
	}
	args := findChildByKind(builtin, "arguments")
	if args == nil {
		return ""
	}
	for i := uint(0); i < args.NamedChildCount(); i++ {
		arg := args.NamedChild(i)
		if arg == nil {
			continue
		}
		if arg.Kind() == "string" || arg.Kind() == "multiline_string" {
			return strings.Trim(arg.Utf8Text(nil), "\"")
		}
	}
	return ""
}

// handleContainerField processes a field declaration inside a struct
// / union / opaque body.
func (p *Parser) handleContainerField(n *sitter.Node, parentType string) {
	if parentType == "" {
		return
	}
	nameNode := findChildByKind(n, "identifier")
	if nameNode == nil {
		return
	}
	name := p.text(nameNode)
	if name == "" {
		return
	}
	qualified := qualifiedName(parentType, name)
	p.addEntity(Entity{
		Name:        qualified,
		Type:        EntityConst,
		Description: descriptionWithVis("field "+name, ""),
		FilePath:    p.sourcePath,
		LineNo:      startLine(n),
		EndLine:     endLine(n),
	})
	p.addRelation(Relation{
		Source:      parentType,
		Target:      qualified,
		Description: parentType + " has field " + name,
		Keywords:    "field, defines",
		Weight:      0.7,
	})
}

// handleInlineTypeDecl emits an entity for an inline type declaration
// (struct / enum / union / opaque). vis is the visibility recovered
// from the wrapping variable_declaration so the export list reflects
// the `pub const X = ...` modifier.
//
// Zig's tree-sitter grammar does NOT wrap the body of these nodes in
// a `body` field — the `{` token and `_container_members` are direct
// children — so we walk the node itself when there's no body wrapper.
func (p *Parser) handleInlineTypeDecl(n *sitter.Node, parentType string, vis string) string {
	info := struct {
		entityType EntityType
		kind       string
	}{
		EntityStruct, "struct",
	}
	switch n.Kind() {
	case "struct_declaration":
		info = struct{ entityType EntityType; kind string }{EntityStruct, "struct"}
	case "enum_declaration":
		info = struct{ entityType EntityType; kind string }{EntityEnum, "enum"}
	case "union_declaration":
		info = struct{ entityType EntityType; kind string }{EntityUnion, "union"}
	case "opaque_declaration":
		info = struct{ entityType EntityType; kind string }{EntityOpaque, "opaque"}
	default:
		return ""
	}

	qualified := parentType
	if qualified == "" {
		// Truly anonymous inline type (e.g. `struct {...}` as an
		// argument). No stable identity — skip.
		return ""
	}

	p.addEntity(Entity{
		Name:        qualified,
		Type:        info.entityType,
		Description: descriptionWithVis(info.kind, vis),
		FilePath:    p.sourcePath,
		LineNo:      startLine(n),
		EndLine:     endLine(n),
		Visibility:  vis,
	})

	// Walk for nested members. Zig's grammar nests members directly
	// inside the type declaration, not in a `body` wrapper.
	switch info.entityType {
	case EntityEnum:
		p.walkEnumMembers(n, qualified)
	default:
		p.walkContainerMembers(n, qualified)
	}

	return qualified
}

// walkEnumMembers treats every container_field inside an enum body
// as a member (Zig enums list their variants the same way structs
// list fields).
func (p *Parser) walkEnumMembers(body *sitter.Node, enumName string) {
	for i := uint(0); i < body.NamedChildCount(); i++ {
		c := body.NamedChild(i)
		if c == nil || c.Kind() != "container_field" {
			continue
		}
		nameNode := findChildByKind(c, "identifier")
		if nameNode == nil {
			continue
		}
		name := p.text(nameNode)
		if name == "" {
			continue
		}
		qualified := qualifiedName(enumName, name)
		p.addEntity(Entity{
			Name:        qualified,
			Type:        EntityEnumMember,
			Description: enumName + "." + name,
			FilePath:    p.sourcePath,
			LineNo:      startLine(c),
			EndLine:     endLine(c),
		})
		p.addRelation(Relation{
			Source:      enumName,
			Target:      qualified,
			Description: enumName + "." + name,
			Keywords:    "member, has",
			Weight:      0.7,
		})
	}
}

// handleErrorSet processes `error { Name1, Name2, ... }`. Each name
// becomes an ENUM_MEMBER so callers can resolve error references.
// When called from handleVariable with a non-empty parentType, emit
// the ERROR_SET entity (not a separate CONST).
func (p *Parser) handleErrorSet(n *sitter.Node, parentType string) string {
	qualified := parentType
	if qualified == "" {
		// Standalone error set — synthesise a name from the source line.
		qualified = "error@" + fmt.Sprint(startLine(n))
		p.addEntity(Entity{
			Name:        qualified,
			Type:        EntityErrorSet,
			Description: "error set",
			FilePath:    p.sourcePath,
			LineNo:      startLine(n),
			EndLine:     endLine(n),
		})
	} else {
		// Called from handleVariable; emit only the error-set entity
		// (the wrapping const name is the parent type, so we don't
		// duplicate it as CONST here).
		p.addEntity(Entity{
			Name:        qualified,
			Type:        EntityErrorSet,
			Description: "error set",
			FilePath:    p.sourcePath,
			LineNo:      startLine(n),
			EndLine:     endLine(n),
		})
	}

	for i := uint(0); i < n.NamedChildCount(); i++ {
		c := n.NamedChild(i)
		if c == nil || c.Kind() != "identifier" {
			continue
		}
		memberName := p.text(c)
		if memberName == "" {
			continue
		}
		memberQualified := qualifiedName(qualified, memberName)
		p.addEntity(Entity{
			Name:        memberQualified,
			Type:        EntityEnumMember,
			Description: qualified + "." + memberName,
			FilePath:    p.sourcePath,
			LineNo:      startLine(c),
			EndLine:     endLine(c),
		})
		p.addRelation(Relation{
			Source:      qualified,
			Target:      memberQualified,
			Description: qualified + "." + memberName,
			Keywords:    "member, has",
			Weight:      0.7,
		})
	}
	return qualified
}

// walkBlock walks a `{ ... }` body for local declarations and call
// expressions. Opens a new scope on entry, restores it on exit.
func (p *Parser) walkBlock(block *sitter.Node) {
	if block == nil {
		return
	}
	prev := p.scope
	p.scope = p.scope.Push()
	defer func() { p.scope = prev }()

	for i := uint(0); i < block.NamedChildCount(); i++ {
		child := block.NamedChild(i)
		if child == nil {
			continue
		}
		switch child.Kind() {
		case "variable_declaration":
			p.handleLocalVar(child)
		case "expression_statement":
			p.walkExpression(child)
		case "block":
			p.walkBlock(child)
		case "if_statement", "for_statement", "while_statement",
			"labeled_statement", "switch_expression",
			"block_expression", "comptime_statement", "defer_statement",
			"errdefer_statement", "nosuspend_statement", "suspend_statement":
			p.walkNestedStatement(child)
		}
	}
}

// handleLocalVar registers a local-scope name (with its inferred type
// when one is known) and then descends into the initializer expression
// for call-site detection.
func (p *Parser) handleLocalVar(n *sitter.Node) {
	name := p.firstIdentifierText(n)
	// Zig's grammar also parses plain assignments (`x = expr;`,
	// `a.b = expr;`) as variable_declaration nodes. Only `const`/`var`
	// introduce a binding; redeclaring on assignment would wipe an
	// inferred type. Assignments like `a.b = ...` have no direct
	// identifier child, so never bail out before walking the RHS.
	if name != "" && isLocalVarDeclaration(n) {
		// Infer before declaring so `var x = x` style self-references
		// don't pick up the new binding's empty type.
		typeName := p.inferLocalType(n)
		p.scope.Declare(name, typeName)
	}
	// Walk the RHS for call sites and imports — same logic as
	// top-level variable declarations.
	p.walkVariableRHS(n)
}

// walkNestedStatement recurses into a nested control-flow statement,
// pushing a new scope for any `{ ... }` body. Blocks are walked with
// local scoping; every other statement/expression is handed to
// walkExpression, whose generic descent walks conditions, continue
// clauses, loop iterables and nested else/switch arms so calls inside
// control-flow headers are not lost.
func (p *Parser) walkNestedStatement(n *sitter.Node) {
	if n == nil {
		return
	}
	switch n.Kind() {
	case "block":
		p.walkBlock(n)
	case "block_expression":
		if body := findChildByKind(n, "block"); body != nil {
			p.walkBlock(body)
		} else {
			p.walkExpression(n)
		}
	default:
		p.walkExpression(n)
	}
}

// walkNamedChildren walks every named child of n through
// walkExpression. Used where the grammar's field names are not
// guaranteed to exist: walking all named children never drops a
// nested call site.
func (p *Parser) walkNamedChildren(n *sitter.Node) {
	if n == nil {
		return
	}
	for i := uint(0); i < n.NamedChildCount(); i++ {
		c := n.NamedChild(i)
		if c != nil {
			p.walkExpression(c)
		}
	}
}

// walkExpression inspects an expression node for call sites.
// Unknown node kinds fall through to a generic "walk every named
// child" pass so deeply nested expressions (assignment, struct
// initialisers, etc.) still get their call sites found.
func (p *Parser) walkExpression(n *sitter.Node) {
	if n == nil {
		return
	}
	switch n.Kind() {
	case "block":
		p.walkBlock(n)
	case "block_expression":
		// Block expressions wrap the actual `block` node; walk it with
		// local scoping. Fall back to generic descent if a grammar
		// revision emits a block_expression without a block child.
		if body := findChildByKind(n, "block"); body != nil {
			p.walkBlock(body)
		} else {
			for i := uint(0); i < n.NamedChildCount(); i++ {
				c := n.NamedChild(i)
				if c != nil {
					p.walkExpression(c)
				}
			}
		}
	case "call_expression":
		p.handleCallExpression(n)
		// Walk the callee AND every argument. Zig's grammar has no
		// dedicated "arguments" wrapper — arguments are direct named
		// children — so a nested call like
		// `print("x", .{ OrderService.highestId(inv) })` is only found
		// by walking all children here.
		for i := uint(0); i < n.NamedChildCount(); i++ {
			c := n.NamedChild(i)
			if c != nil {
				p.walkExpression(c)
			}
		}
	case "field_expression", "assignment_expression",
		"binary_expression", "unary_expression":
		// Walk all named children instead of looking up grammar field
		// names: the grammar's field set varies across revisions, and a
		// missed field silently drops the RHS call (e.g. `a + foo()`).
		p.walkNamedChildren(n)
	case "expression_statement", "return_expression", "defer_statement",
		"errdefer_statement", "labeled_statement":
		for i := uint(0); i < n.NamedChildCount(); i++ {
			c := n.NamedChild(i)
			if c != nil {
				p.walkExpression(c)
			}
		}
	case "if_expression", "for_expression", "while_expression":
		for i := uint(0); i < n.NamedChildCount(); i++ {
			c := n.NamedChild(i)
			if c != nil {
				p.walkExpression(c)
			}
		}
	case "switch_expression":
		for i := uint(0); i < n.NamedChildCount(); i++ {
			c := n.NamedChild(i)
			if c == nil {
				continue
			}
			if c.Kind() == "switch_case" {
				for j := uint(0); j < c.NamedChildCount(); j++ {
					sc := c.NamedChild(j)
					if sc != nil {
						p.walkExpression(sc)
					}
				}
			}
		}
	case "try_expression", "catch_expression", "async_expression",
		"await_expression", "nosuspend_expression", "comptime_expression":
		for i := uint(0); i < n.NamedChildCount(); i++ {
			c := n.NamedChild(i)
			if c != nil {
				p.walkExpression(c)
			}
		}
	case "builtin_function":
		p.handleBuiltinCall(n)
	case "struct_initializer", "anonymous_struct_initializer":
		// Struct initialisers wrap call expressions; walk every child.
		for i := uint(0); i < n.NamedChildCount(); i++ {
			c := n.NamedChild(i)
			if c != nil {
				p.walkExpression(c)
			}
		}
	default:
		// Generic descent: walk every named child so call sites buried
		// inside unknown expression wrappers still surface.
		for i := uint(0); i < n.NamedChildCount(); i++ {
			c := n.NamedChild(i)
			if c != nil {
				p.walkExpression(c)
			}
		}
	}
}

// handleCallExpression resolves a `callee(args)` site to a fully
// qualified callee. Zig method dispatch needs type information the
// index does not track, so resolution is deliberately conservative:
//
//  1. `foo(...)` — a bare identifier. Resolved only when `foo` is a
//     unique file-scope free function (owner == ""), e.g.
//     `applyLinearDamping(...)` in solver.zig.
//  2. `Type.foo(...)` — a field access whose object is a simple
//     identifier naming a KNOWN type in the index. Resolved to
//     `Type.foo` when that method exists in the index, e.g.
//     `OrderService.highestId(inv)`.
//  3. Anything else (`self.x.foo()`, local vars, `svc.place()`) is
//     dropped: guessing here produced spurious cross-file edges (e.g.
//     `self.cells.deinit()` resolving to an unrelated free `deinit`).
//
// The qualified callee name is emitted so the resulting relation
// target matches an actual entity node instead of dangling.
func (p *Parser) handleCallExpression(n *sitter.Node) {
	if n == nil {
		return
	}

	// Suppress calls inside test bodies before any resolution work.
	if p.isInsideTest > 0 {
		return
	}

	fnNode := p.field(n, "function")
	if fnNode == nil {
		return
	}

	// resolvedName is the fully-qualified callee; resolvedFile its file.
	resolvedName := ""
	resolvedFile := ""
	owner := ""

	switch fnNode.Kind() {
	case "identifier":
		callee := p.text(fnNode)
		if callee != "" && !p.isLocalName(callee) && p.index != nil {
			// A bare call inside a struct/union method resolves to a
			// sibling method of the enclosing type first, e.g.
			// `clamp(...)` inside `Actor.decayNeeds` -> `Actor.clamp`.
			if p.currentType != "" {
				if cands, ok := p.index.Functions[p.currentType+"."+callee]; ok && len(cands) > 0 {
					resolvedName = p.currentType + "." + callee
					resolvedFile = cands[0].FilePath
					owner = p.currentType
				}
			}
			if resolvedName == "" {
				if cands, ok := p.index.Functions[callee]; ok && len(cands) == 1 && cands[0].Owner == "" {
					resolvedName = callee
					resolvedFile = cands[0].FilePath
				}
			}
		}
	case "field_expression":
		member := p.text(p.field(fnNode, "member"))
		obj := p.field(fnNode, "object")
		// Only a simple-identifier receiver can be resolved. Chained
		// receivers like `self.cells.deinit()` have a nested
		// field_expression object whose type we cannot know — skip.
		if member != "" && obj != nil && obj.Kind() == "identifier" {
			qualifier := p.text(obj)
			if qualifier != "" && p.index != nil {
				// Case 0: `self.method(...)` inside a type's method body.
				// p.currentType is the enclosing struct/union type.
				if resolvedName == "" && qualifier == "self" && p.currentType != "" {
					if cands, ok := p.index.Functions[p.currentType+"."+member]; ok && len(cands) > 0 {
						resolvedName = p.currentType + "." + member
						resolvedFile = cands[0].FilePath
						owner = p.currentType
					}
				}
				// Case 0b: receiver is a typed local variable or typed
				// parameter, e.g. `renderer.setAlbedoTexture(...)` where
				// renderer was inferred as VoxelRenderer.
				if resolvedName == "" {
					if localType, ok := p.scope.LookupLocal(qualifier); ok && localType != "" {
						if cands, ok := p.index.Functions[localType+"."+member]; ok && len(cands) > 0 {
							resolvedName = localType + "." + member
							resolvedFile = cands[0].FilePath
							owner = localType
						}
					}
				}
				// Cases A/B apply only to unshadowed qualifiers. A local
				// variable/parameter whose type is unknown stays skipped
				// (world.step(), ...).
				if resolvedName == "" && !p.isLocalName(qualifier) {
					switch {
					// Case A: the qualifier names a declared type → a
					// concrete method call, e.g. OrderService.highestId(...).
					case p.index.Types[qualifier] != nil:
						if cands, ok := p.index.Functions[qualifier+"."+member]; ok && len(cands) > 0 {
							resolvedName = qualifier + "." + member
							resolvedFile = cands[0].FilePath
							owner = qualifier
						}
					// Case B: the qualifier is a module alias
					// (const m = @import(...)) and `member` is a unique
					// file-scope free function, e.g.
					// solver.applyLinearDamping(...).
					default:
						if cands, ok := p.index.Functions[member]; ok && len(cands) == 1 && cands[0].Owner == "" {
							resolvedName = member
							resolvedFile = cands[0].FilePath
						}
					}
				}
			}
		}
	case "builtin_function":
		// @import("std") etc. — handled by handleBuiltinCall.
		p.handleBuiltinCall(n)
	}

	if resolvedName == "" {
		// Unresolved — drop. Avoids phantom UNKNOWN nodes downstream.
		return
	}

	p.addCall(CallSite{
		CallerFile:   p.sourcePath,
		CallerMethod: p.currentFn,
		CalleeName:   resolvedName,
		CalleeOwner:  owner,
		LineNo:       startLine(n),
		ResolvedFile: resolvedFile,
	})
}

// isLocalName reports whether name is declared in the current lexical
// scope (parameter or local variable), so call sites reusing those
// names are not resolved as project symbols.
func (p *Parser) isLocalName(name string) bool {
	_, isLocal := p.scope.LookupLocal(name)
	return isLocal
}

// handleBuiltinCall treats a few well-known builtins as imports.
// Other builtins are ignored — they're standard-library utilities, not
// user-defined code.
func (p *Parser) handleBuiltinCall(n *sitter.Node) {
	if p.builtinName(n) != "import" {
		return
	}

	args := findChildByKind(n, "arguments")
	if args == nil {
		return
	}
	for i := uint(0); i < args.NamedChildCount(); i++ {
		arg := args.NamedChild(i)
		if arg == nil {
			continue
		}
		if arg.Kind() == "string" || arg.Kind() == "multiline_string" {
			path := strings.Trim(p.text(arg), "\"")
			p.imports = append(p.imports, path)
			p.addEntity(Entity{
				Name:        "import:" + path,
				Type:        EntityImport,
				Description: "@import(\"" + path + "\")",
				FilePath:    p.sourcePath,
				LineNo:      startLine(n),
				EndLine:     endLine(n),
			})
			return
		}
	}
}

