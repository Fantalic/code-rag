package ziganalyser

// Best-effort local type inference for the Zig walker. Zig method
// dispatch needs a receiver's type; the walker tracks it for local
// variables, parameters, and `self` so calls like
// `renderer.setAlbedoTexture(...)` and `self.applyLook(...)` resolve
// to `Type.method` entities. Anything uncertain yields "" so the
// call-resolution path stays conservative.

import (
	"strings"

	sitter "github.com/tree-sitter/go-tree-sitter"
)

// knownTypeName returns name unchanged when the GlobalIndex knows it
// as a declared type or as the owner of at least one method
// (`Name.something`). Otherwise it returns "" — this guards type
// inference against builtin/qualified types such as std.mem.Allocator.
func (p *Parser) knownTypeName(name string) string {
	if name == "" || p.index == nil {
		return ""
	}
	if p.index.Types[name] != nil {
		return name
	}
	prefix := name + "."
	for fn := range p.index.Functions {
		if strings.HasPrefix(fn, prefix) {
			return name
		}
	}
	return ""
}

// typeHeadName extracts the head type identifier from a type-expression
// node, unwrapping pointer/optional/error-union/array wrappers and
// ignoring generic arguments. Examples:
//
//	pointer_type `*VoxelRenderer`       -> "VoxelRenderer"
//	field_expression `rl.Camera3D`      -> "Camera3D"
//	call_expression `std.ArrayList(T)`  -> "ArrayList"
//	builtin_type `anytype` / `u8`       -> ""
func (p *Parser) typeHeadName(n *sitter.Node) string {
	if n == nil {
		return ""
	}
	switch n.Kind() {
	case "identifier":
		return p.text(n)
	case "field_expression":
		// Qualified type: the last identifier is the type name itself.
		return p.text(p.field(n, "member"))
	case "call_expression":
		// Generic type instantiation `Head(Args)`: keep the head, not
		// the type arguments (otherwise `ArrayList(Order)` would look
		// like Order).
		return p.typeHeadName(p.field(n, "function"))
	case "pointer_type", "nullable_type", "optional_type",
		"error_union_type", "array_type", "slice_type", "sentinel_type":
		if n.NamedChildCount() == 0 {
			return ""
		}
		// The wrapped/element type is the last named child (array
		// length expressions are named children before it).
		return p.typeHeadName(n.NamedChild(n.NamedChildCount() - 1))
	default:
		return ""
	}
}

// parameterTypeName resolves a `parameter` node's type to a known
// project type name, or "". The first named child is the parameter
// identifier; the next named child is its type expression.
func (p *Parser) parameterTypeName(param *sitter.Node) string {
	if param == nil {
		return ""
	}
	sawName := false
	for i := uint(0); i < param.NamedChildCount(); i++ {
		c := param.NamedChild(i)
		if c == nil {
			continue
		}
		if !sawName {
			if c.Kind() == "identifier" {
				sawName = true
			}
			continue
		}
		return p.knownTypeName(p.typeHeadName(c))
	}
	return ""
}

// typeAnnotationNode returns the explicit type node of a
// variable_declaration (the named child between the variable name and
// the `=` token), or nil when the declaration has no type annotation.
// Zig always writes `=`, so the first `=` ends the header.
func typeAnnotationNode(n *sitter.Node) *sitter.Node {
	if n == nil {
		return nil
	}
	sawName := false
	for i := uint(0); i < n.ChildCount(); i++ {
		c := n.Child(i)
		if c == nil {
			continue
		}
		if !c.IsNamed() {
			if c.Kind() == "=" {
				return nil
			}
			continue
		}
		if !sawName {
			if c.Kind() == "identifier" {
				sawName = true
			}
			continue
		}
		return c
	}
	return nil
}

// initializerNode returns the expression node to the right of the `=`
// token in a variable_declaration, or nil.
func initializerNode(n *sitter.Node) *sitter.Node {
	if n == nil {
		return nil
	}
	sawEq := false
	for i := uint(0); i < n.ChildCount(); i++ {
		c := n.Child(i)
		if c == nil {
			continue
		}
		if !c.IsNamed() {
			if c.Kind() == "=" {
				sawEq = true
			}
			continue
		}
		if sawEq {
			return c
		}
	}
	return nil
}

// isLocalVarDeclaration reports whether a variable_declaration node is
// an actual `const`/`var` declaration rather than a plain assignment
// (`x = expr;`), which the grammar also wraps in the same node kind.
func isLocalVarDeclaration(n *sitter.Node) bool {
	if n == nil {
		return false
	}
	for i := uint(0); i < n.ChildCount(); i++ {
		c := n.Child(i)
		if c == nil {
			continue
		}
		if c.IsNamed() {
			return false
		}
		if c.Kind() == "const" || c.Kind() == "var" {
			return true
		}
		// Other leading tokens (e.g. `comptime`) may precede the keyword.
	}
	return false
}

// inferLocalType returns the inferred type name for a local
// variable_declaration, preferring an explicit annotation and falling
// back to the initializer expression. Returns "" when the type is
// unknown or absent from the index.
func (p *Parser) inferLocalType(n *sitter.Node) string {
	if p.index == nil {
		return ""
	}
	if typeNode := typeAnnotationNode(n); typeNode != nil {
		if t := p.knownTypeName(p.typeHeadName(typeNode)); t != "" {
			return t
		}
	}
	return p.inferExprType(initializerNode(n))
}

// inferExprType inspects an initializer expression and returns a known
// type name when the expression constructs or allocates that type.
func (p *Parser) inferExprType(n *sitter.Node) string {
	for n != nil {
		switch n.Kind() {
		case "try_expression", "catch_expression", "await_expression",
			"async_expression", "nosuspend_expression", "comptime_expression":
			if n.NamedChildCount() == 0 {
				return ""
			}
			// First named child is the wrapped expression (for
			// catch_expression it is the fallible payload).
			n = n.NamedChild(0)
		case "call_expression":
			return p.inferCallResultType(n)
		case "builtin_function":
			// `@as(T, expr)` evaluates to T.
			if p.builtinName(n) == "as" {
				if args := findChildByKind(n, "arguments"); args != nil && args.NamedChildCount() > 0 {
					return p.knownTypeName(p.typeHeadName(args.NamedChild(0)))
				}
			}
			return ""
		case "struct_initializer":
			// `Type{ ... }` constructs Type.
			if id := findChildByKind(n, "identifier"); id != nil {
				return p.knownTypeName(p.text(id))
			}
			return ""
		case "identifier":
			// `const copy = existing;` inherits the local's type.
			if t, ok := p.scope.LookupLocal(p.text(n)); ok {
				return t
			}
			return ""
		default:
			return ""
		}
	}
	return ""
}

// inferCallResultType returns the known type produced by a call such as
// `Type.init(...)`, `mod.Type.init(...)`, or `allocator.create(Type)`.
func (p *Parser) inferCallResultType(call *sitter.Node) string {
	if call == nil || p.index == nil {
		return ""
	}
	fn := p.field(call, "function")
	if fn == nil || fn.Kind() != "field_expression" {
		return ""
	}
	member := p.text(p.field(fn, "member"))
	obj := p.field(fn, "object")
	if member == "" || obj == nil {
		return ""
	}
	// `allocator.create(T)` returns `*T`; infer T from the first arg.
	if member == "create" {
		arg := firstCallArgument(call)
		if arg == nil {
			return ""
		}
		return p.knownTypeName(p.typeHeadName(arg))
	}
	// `Type.init(...)` / `Type.method(...)`, possibly module-qualified
	// like `texture_atlas.TextureAtlas.init(...)`, returns Type when the
	// receiver head is a known type or method owner.
	return p.knownTypeName(p.typeHeadName(obj))
}

// firstCallArgument returns the first argument named child of a
// call_expression (named child 0 is the callee), or nil.
func firstCallArgument(call *sitter.Node) *sitter.Node {
	if call == nil || call.NamedChildCount() < 2 {
		return nil
	}
	return call.NamedChild(1)
}
