"""Graph/model helper functions and language vocabularies for the LightRAG client."""

import os
from typing import Any, Optional

from .models import GraphResponse


def _extract_entity_name(node: dict[str, Any], fallback: str) -> str:
    """Extract entity name from node with fallback chain."""
    name = (
        node.get("properties", {}).get("entity_name")
        or node.get("name")
        or node.get("id")
    )
    if not name:
        name = fallback
    return name


def _safe_entity_data(node: dict[str, Any], fallback_name: str) -> dict[str, Any]:
    """Build entity_data dict for EntityInfo construction with safe name extraction."""
    node_id = node.get("id") or node.get("name") or ""
    name = (
        node.get("properties", {}).get("entity_name")
        or node.get("name")
        or node.get("id")
    )
    if not name:
        name = fallback_name
    props = node.get("properties") or {}
    return {
        "id": node_id,
        "name": name,
        "type": props.get("entity_type"),
        "properties": props,
        # Source span / canonicality are stored as graph properties; lift the
        # known ones to first-class fields so agents get them without digging.
        "start_line": _as_int(props.get("start_line")),
        "end_line": _as_int(props.get("end_line")),
        "canonical": props.get("canonical") if "canonical" in props else None,
    }


def _as_int(value: Any) -> Optional[int]:
    """Best-effort int conversion for graph property values (None on failure)."""
    if value is None or value == "":
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _node_display_name(node: dict[str, Any]) -> str:
    """Canonical display name of a graph node (entity_name > name > id)."""
    return (
        node.get("properties", {}).get("entity_name")
        or node.get("name")
        or node.get("id")
        or ""
    )


def _module_qualified_match(node: dict[str, Any], wanted: str) -> bool:
    """True if `wanted` names `node` using its file module as a prefix.

    Analysers for some languages (e.g. Zig) emit free functions unqualified,
    so the node id is just `walkPose` even though the file is `puppet.zig`.
    We accept `puppet.walkPose` when the module component equals the file
    stem and the remainder matches the node name (exactly or as a suffix,
    which also covers `camp_view.Bunny.playback` and
    `game.camp_view.Bunny.playback`).
    """
    parts = [p for p in (wanted or "").split(".") if p]
    if len(parts) < 2:
        return False
    props = node.get("properties") or {}
    fp = node.get("file_path") or props.get("file_path", "")
    if not fp:
        return False
    stem = os.path.splitext(os.path.basename(str(fp).replace("\\", "/")))[0].lower()
    node_id = (node.get("id") or node.get("name") or "").lower()
    display = _node_display_name(node).lower()
    names = {
        str(v).lower()
        for v in (node_id, display, props.get("entity_name"), props.get("entity_id"))
        if v
    }
    for i in range(1, len(parts)):
        mod = parts[i - 1].lower()
        rest = ".".join(parts[i:]).lower()
        if stem != mod:
            continue
        if any(n == rest or n.endswith("." + rest) for n in names):
            return True
    return False


def _find_entity_node(graph: GraphResponse, entity_name: str) -> Optional[dict]:
    """Single source of truth for entity lookup across tools.

    Resolution order:
      1. exact match on node id or entity_name,
      2. unique qualified-suffix match (e.g. 'Snake.Tile' -> 'Ns.Snake.Tile'),
      3. unique module-qualified match (e.g. 'puppet.walkPose' -> node
         'walkPose' defined in 'puppet.zig'; 'camp_view.Bunny.playback' ->
         'Bunny.playback' in 'camp_view.zig').
    Returns the raw node dict or None. All user-facing lookups should go
    through this so `exists`, `get_nodes`, and `node_details` agree.
    """
    wanted = (entity_name or "").strip()
    if not wanted:
        return None
    suffix = "." + wanted
    suffix_matches: list[dict] = []
    for node in graph.nodes:
        node_id = node.get("id") or node.get("name") or ""
        display = _node_display_name(node)
        if wanted in (node_id, display):
            return node
        if node_id.endswith(suffix) or display.endswith(suffix):
            suffix_matches.append(node)
    # Only accept an ambiguous-suffix match when it is unambiguous.
    distinct = {(_find_entity_node_key(n)) for n in suffix_matches}
    if len(distinct) == 1:
        return suffix_matches[0]
    # Fallback: module-qualified names (module component == file stem).
    qualified_matches = [
        n for n in graph.nodes if _module_qualified_match(n, wanted)
    ]
    distinct_qualified = {(_find_entity_node_key(n)) for n in qualified_matches}
    if len(distinct_qualified) == 1:
        return qualified_matches[0]
    return None


def _find_entity_node_key(node: dict[str, Any]) -> str:
    """Dedup key for suffix-match candidates (file_path + name)."""
    props = node.get("properties") or {}
    fp = node.get("file_path") or props.get("file_path", "")
    return f"{fp}|{_node_display_name(node)}"


# Signature entity types used to infer a language from older nodes without file paths.

_ZIG_ONLY_TYPES = frozenset(
    {
        "FUNCTION",
        "CONST",
        "VAR",
        "ERROR_SET",
        "UNION",
        "OPAQUE",
        "ENUM_MEMBER",
        "EXPORTS",
        "IMPORT",
        "TEST",
    }
)
_CSHARP_ONLY_TYPES = frozenset(
    {"CLASS", "NAMESPACE", "METHOD", "PROPERTY", "INTERFACE"}
)

# Entity types that are not code symbols — metadata emitted alongside the
# real entities. `dead_code` ignores them so COVERAGE reports, imports,
# test declarations, and agent notes don't show up as "dead symbols".
_NON_SYMBOL_TYPES = frozenset(
    {"EXPORTS", "COVERAGE", "CHANGELOG", "IMPORT", "USING", "TEST", "NOTE"}
)

# Code-symbol-only subsets used for language detection fallback.
_SIG_ZIG = _ZIG_ONLY_TYPES - _NON_SYMBOL_TYPES
_SIG_CS = _CSHARP_ONLY_TYPES - _NON_SYMBOL_TYPES


# Language-aware depth vocabularies. Each language maps to a pair of
# frozensets: (top-level container types, member types). The C#
# analyser and the Zig analyser store different `entity_type` strings
# for the same concept, so depth filtering and type documentation
# must be language-aware.

_ZIG_TOP_LEVEL_TYPES = frozenset(
    {
        "STRUCT",
        "ENUM",
        "UNION",
        "OPAQUE",
        "ERROR_SET",
    }
)
_ZIG_MEMBER_TYPES = frozenset(
    {
        "FUNCTION",
        "CONST",
        "VAR",
        "ENUM_MEMBER",
    }
)
_CSHARP_TOP_LEVEL_TYPES = frozenset(
    {
        "CLASS",
        "INTERFACE",
        "STRUCT",
        "ENUM",
        "NAMESPACE",
    }
)
_CSHARP_MEMBER_TYPES = frozenset(
    {
        "METHOD",
        "PROPERTY",
    }
)
_PYTHON_TOP_LEVEL_TYPES = frozenset({"CLASS"})
_PYTHON_MEMBER_TYPES = frozenset({"FUNCTION", "METHOD", "PROPERTY", "CONST", "VAR"})

# Mapping: language name → (top-level types, member types).
_LANGUAGE_VOCAB: dict[str, tuple[frozenset[str], frozenset[str]]] = {
    "zig": (_ZIG_TOP_LEVEL_TYPES, _ZIG_MEMBER_TYPES),
    "csharp": (_CSHARP_TOP_LEVEL_TYPES, _CSHARP_MEMBER_TYPES),
    "python": (_PYTHON_TOP_LEVEL_TYPES, _PYTHON_MEMBER_TYPES),
}


def _graph_languages(nodes: list[dict[str, Any]]) -> set[str]:
    """Detect every language present in the graph nodes.

    Uses node ``file_path`` (node-level or ``properties.file_path``,
    case-insensitive): ``.py`` → ``"python"``, ``.zig`` → ``"zig"``,
    ``.cs`` → ``"csharp"``. Also keeps the signature-count fallback
    for older nodes without useful paths (zig count > 0 adds
    ``"zig"``, csharp count > 0 adds ``"csharp"``). If nothing is
    detected, returns ``{"csharp"}`` to preserve the old fallback.
    """
    langs: set[str] = set()
    # Extension-based detection.
    for node in nodes:
        fp = (
            node.get("file_path") or (node.get("properties") or {}).get("file_path", "")
        ).lower()
        if fp.endswith(".py"):
            langs.add("python")
        elif fp.endswith(".zig"):
            langs.add("zig")
        elif fp.endswith(".cs"):
            langs.add("csharp")
    # Signature-count fallback for older nodes without useful paths.
    # Only count actual code-symbol types — EXPORTS, IMPORT, TEST,
    # etc. are metadata and should not influence language detection.
    zig = 0
    csharp = 0
    for node in nodes:
        ntype = ((node.get("properties") or {}).get("entity_type") or "").upper()
        if ntype in _SIG_ZIG:
            zig += 1
        elif ntype in _SIG_CS:
            csharp += 1
    if zig > 0:
        langs.add("zig")
    if csharp > 0:
        langs.add("csharp")
    return langs if langs else {"csharp"}


def _graph_language(nodes: list[dict[str, Any]]) -> str:
    """Return the single dominant language of the graph.

    Uses ``_graph_languages`` and applies deterministic priority:
    python > zig > csharp. Deprecated for callers that need all
    languages — use ``_graph_languages`` instead.
    """
    langs = _graph_languages(nodes)
    if "python" in langs:
        return "python"
    if "zig" in langs:
        return "zig"
    return "csharp"


def _top_level_types(lang: str | set[str]) -> set[str]:
    """Container/type entities for a given language (depth-1 view).

    Accepts a single language string or a set of languages. When a
    set is provided the returned set is the union of all vocabulary
    top-level types for every language in the set. Falls back to the
    C# vocabulary when no known language is present.
    """
    if isinstance(lang, str):
        lang = {lang}
    result: set[str] = set()
    for l in lang:
        entry = _LANGUAGE_VOCAB.get(l)
        if entry:
            result.update(entry[0])
    return result or set(_CSHARP_TOP_LEVEL_TYPES)


def _member_types(lang: str | set[str]) -> set[str]:
    """Member entities for a given language (added at depth-2).

    Accepts a single language string or a set of languages. When a
    set is provided the returned set is the union of all vocabulary
    member types for every language in the set. Falls back to the
    C# vocabulary when no known language is present.
    """
    if isinstance(lang, str):
        lang = {lang}
    result: set[str] = set()
    for l in lang:
        entry = _LANGUAGE_VOCAB.get(l)
        if entry:
            result.update(entry[1])
    return result or set(_CSHARP_MEMBER_TYPES)
