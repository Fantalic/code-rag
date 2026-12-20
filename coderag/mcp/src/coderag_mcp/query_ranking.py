"""Hybrid lexical ranking and entity filters for query_codebase."""

import fnmatch
import re
from typing import Any

from .util import _node_name

# --- Hybrid lexical ranking and filters for query_codebase -------------------

# Bare identifiers that carry little meaning on their own; demoted unless the
# user's query explicitly asks for that word.
_GENERIC_ENTITY_NAMES = frozenset(
    {
        "name", "names", "value", "values", "id", "ids", "slots", "slot",
        "data", "item", "items", "type", "types", "key", "keys", "index",
        "count", "size", "state", "status", "result", "results", "args", "arg",
        "x", "y", "z", "w", "row", "col", "path", "file", "text", "label",
        "desc", "description", "flags", "enabled", "active", "visible",
        "color", "colour", "time", "speed", "pos", "position", "min", "max",
        "width", "height", "len", "length", "info", "config", "options",
        "list", "map", "set", "node", "root", "parent", "child", "children",
        "source", "target", "src", "dst", "current", "total", "next", "prev",
        "self", "this", "other",
    }
)

# Common English/query filler words ignored when matching query terms.
_QUERY_STOPWORDS = frozenset(
    {
        "a", "an", "the", "of", "to", "in", "on", "at", "by", "for", "from",
        "with", "and", "or", "not", "is", "are", "was", "were", "be", "been",
        "do", "does", "did", "how", "what", "where", "when", "which", "who",
        "why", "can", "could", "should", "would", "will", "find", "show",
        "list", "get", "code", "use", "used", "uses", "into", "about", "all",
        "any", "this", "that", "these", "those", "it", "its",
    }
)

_QUERY_TOKEN_RE = re.compile(r"[a-z_][a-z0-9_./]*|\d+")
_CAMEL_SPLIT_RE = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")
_CAMEL_BOUNDARY_RE = re.compile(r"[a-z0-9][A-Z]")

_LEXICAL_WEIGHT_EXACT = 2.0
_LEXICAL_WEIGHT = 0.8
_LEXICAL_STRONG_THRESHOLD = 2.5
_LEXICAL_MAX_ADDED = 100

# Metadata-only entity types that match by filename/path but are not real
# code symbols; penalized/deprioritized unless the query names the type.
_SYNTHETIC_ENTITY_TYPES = frozenset({"CHANGELOG", "EXPORTS", "COVERAGE", "IMPORT"})
_SYNTHETIC_PENALTY = 5.0


def _query_terms(query: str) -> list[str]:
    """Lowercased query terms, dropping common English/query filler words."""
    terms: list[str] = []
    for match in _QUERY_TOKEN_RE.findall((query or "").lower()):
        term = match.strip("._/")
        if not term or term in _QUERY_STOPWORDS or term in terms:
            continue
        terms.append(term)
    return terms


def _is_exact_identifier_query(query: str) -> bool:
    """True for a single identifier-like token (foo_bar, A.B, FooBar, ALLCAPS)."""
    q = (query or "").strip()
    if not q or any(ch.isspace() for ch in q):
        return False
    if any(ch in q for ch in "_./"):
        return True
    if _CAMEL_BOUNDARY_RE.search(q):
        return True
    return len(q) >= 3 and q.isupper() and any(ch.isalpha() for ch in q)


def _identifier_parts(text: str) -> list[str]:
    """Lowercase comparison parts from an identifier (_, ., /, camelCase)."""
    parts: list[str] = []
    for chunk in re.split(r"[^A-Za-z0-9]+", text or ""):
        for part in _CAMEL_SPLIT_RE.split(chunk):
            if part:
                parts.append(part.lower())
    return parts


def _bare_entity_name(name: str) -> str:
    """Last segment of an entity name/id (after '.', '/', or synthetic ':')."""
    text = str(name or "").strip()
    if ":" in text:
        text = text.rsplit(":", 1)[-1]
    for sep in ("/", "."):
        if sep in text:
            text = text.rsplit(sep, 1)[-1]
    return text.strip().lower()


def _lexical_score(
    query: str, name: str, file_path: str = "", description: str = ""
) -> float:
    """Lexical match score between the query and an entity's textual fields."""
    q = (query or "").strip().lower()
    if not q:
        return 0.0
    name_l = str(name or "").lower()
    bare = _bare_entity_name(name)
    path_l = str(file_path or "").replace("\\", "/").lower()
    desc_l = str(description or "").lower()
    score = 0.0
    if q == name_l or q == bare:
        score += 12.0
    if q in name_l:
        score += 6.0
    if path_l and q in path_l:
        score += 4.0
    if desc_l and q in desc_l:
        score += 1.0
    terms = _query_terms(query)
    parts = set(_identifier_parts(name))
    for term in terms:
        if term == name_l or term == bare:
            score += 6.0
        if term in parts:
            score += 3.0
        if term in name_l:
            score += 2.5
        if path_l and term in path_l:
            score += 1.5
        if desc_l and term in desc_l:
            score += 0.4
    if bare in _GENERIC_ENTITY_NAMES and bare not in terms:
        score -= 4.0
    return score


def _entity_names(ent: dict[str, Any]) -> set[str]:
    """Every identifier a payload entity can be referenced by."""
    return {
        str(ent.get(key))
        for key in ("entity_name", "name", "id")
        if ent.get(key)
    }


def _entity_props(
    ent: dict[str, Any], nodes_by_name: dict[str, dict[str, Any]]
) -> dict[str, Any]:
    """Graph node properties for a payload entity when the graph knows it."""
    name = ent.get("entity_name") or ent.get("name") or ent.get("id") or ""
    node = nodes_by_name.get(str(name)) if name else None
    if node is None:
        return {}
    return node.get("properties") or {}


def _entity_type_upper(
    ent: dict[str, Any], props: dict[str, Any]
) -> str:
    """Entity type from the payload or graph node props, uppercased."""
    return str(
        ent.get("entity_type")
        or ent.get("type")
        or props.get("entity_type")
        or ""
    ).strip().upper()


def _filter_values(entity_type: str) -> set[str]:
    """Parse the comma-separated `entity_type` filter into lowercase values."""
    return {
        part.strip().lower()
        for part in (entity_type or "").split(",")
        if part.strip()
    }


def _passes_filters(
    ent: dict[str, Any],
    props: dict[str, Any],
    type_filters: set[str],
    path_filter: str,
) -> bool:
    """True when an entity matches the optional type and path filters."""
    if type_filters:
        etype = str(
            ent.get("entity_type")
            or ent.get("type")
            or props.get("entity_type")
            or ""
        ).strip().lower()
        if etype not in type_filters:
            return False
    pattern = str(path_filter or "").strip().replace("\\", "/").lower()
    if pattern:
        path = str(ent.get("file_path") or props.get("file_path") or "")
        path_norm = path.replace("\\", "/").lower()
        if not path_norm:
            return False
        if any(ch in pattern for ch in "*?["):
            if not fnmatch.fnmatchcase(path_norm, pattern):
                return False
        elif pattern not in path_norm:
            return False
    return True


def _apply_entity_filters(
    entities: list[Any],
    nodes_by_name: dict[str, dict[str, Any]],
    entity_type: str,
    path_filter: str,
) -> list[Any]:
    """Filter payload entities by type/path without ranking (graph unreachable)."""
    type_filters = _filter_values(entity_type)
    if not type_filters and not str(path_filter or "").strip():
        return entities
    kept: list[Any] = []
    for ent in entities:
        if not isinstance(ent, dict):
            kept.append(ent)
            continue
        props = _entity_props(ent, nodes_by_name)
        if _passes_filters(ent, props, type_filters, path_filter):
            kept.append(ent)
    return kept


def _node_candidate_entity(node: dict[str, Any]) -> dict[str, Any]:
    """Payload-like entity dict built from a graph node."""
    props = node.get("properties") or {}
    return {
        "entity_name": _node_name(node),
        "entity_type": props.get("entity_type") or "",
        "description": props.get("description") or "",
        "source_id": props.get("source_id") or "",
        "file_path": props.get("file_path") or node.get("file_path") or "",
    }


def _rank_and_filter_entities(
    query: str,
    entities: list[Any],
    graph_nodes: list[dict[str, Any]],
    nodes_by_name: dict[str, dict[str, Any]],
    entity_type: str = "",
    path_filter: str = "",
) -> list[Any]:
    """Hybrid semantic+lexical sort with strong graph-only candidate recovery.

    Payload entities keep a semantic base score from their vector rank and are
    never dropped except by explicit filters. Graph-only nodes with a strong
    name/path lexical match are added (capped) so exact identifiers are found
    even when vector search missed them.
    """
    type_filters = _filter_values(entity_type)
    raw_count = max(len(entities), 1)
    weight = _LEXICAL_WEIGHT_EXACT if _is_exact_identifier_query(query) else _LEXICAL_WEIGHT
    query_terms = set(_query_terms(query))

    existing_names: set[str] = set()
    for ent in entities:
        if isinstance(ent, dict):
            existing_names.update(n.lower() for n in _entity_names(ent))

    # (combined_score, original_index, lower_name, entity)
    records: list[tuple[float, int, str, Any]] = []
    for idx, ent in enumerate(entities):
        base = 1.0 - (idx / raw_count) * 0.8
        if not isinstance(ent, dict):
            records.append((base, idx, "", ent))
            continue
        props = _entity_props(ent, nodes_by_name)
        if not _passes_filters(ent, props, type_filters, path_filter):
            continue
        name = str(ent.get("entity_name") or ent.get("name") or ent.get("id") or "")
        etype = _entity_type_upper(ent, props)
        if etype in _SYNTHETIC_ENTITY_TYPES and etype.lower() not in query_terms:
            # Keep synthetic metadata entities in results, but ignore their
            # filename-heavy lexical matches so real symbols always rank above
            # them unless the user explicitly asked for that metadata type.
            score = base - _SYNTHETIC_PENALTY
        else:
            file_path = str(ent.get("file_path") or props.get("file_path") or "")
            description = str(
                ent.get("description") or props.get("description") or ""
            )
            lexical = _lexical_score(query, name, file_path, description)
            score = base + weight * lexical
        records.append((score, idx, name.lower(), ent))

    added: list[tuple[float, dict[str, Any]]] = []
    for node in graph_nodes:
        if not isinstance(node, dict):
            continue
        candidate = _node_candidate_entity(node)
        name = str(candidate.get("entity_name") or "")
        if not name or name.lower() in existing_names:
            continue
        props = node.get("properties") or {}
        if not _passes_filters(candidate, props, type_filters, path_filter):
            continue
        etype = _entity_type_upper(candidate, props)
        if etype in _SYNTHETIC_ENTITY_TYPES and etype.lower() not in query_terms:
            # Never recover synthetic metadata as a graph-only candidate.
            continue
        file_path = candidate.get("file_path", "")
        description = candidate.get("description", "")
        lexical = _lexical_score(query, name, file_path, description)
        # Description-only matches must not pull in unrelated graph nodes.
        name_path_score = _lexical_score(query, name, file_path, "")
        threshold = (
            1.0 if str(path_filter or "").strip() else _LEXICAL_STRONG_THRESHOLD
        )
        if name_path_score < threshold or lexical < threshold:
            continue
        existing_names.add(name.lower())
        added.append((lexical, candidate))

    added.sort(
        key=lambda item: (-item[0], str(item[1].get("entity_name", "")).lower())
    )
    for offset, (lexical, candidate) in enumerate(added[:_LEXICAL_MAX_ADDED]):
        records.append(
            (
                weight * lexical,
                len(entities) + offset,
                str(candidate.get("entity_name", "")).lower(),
                candidate,
            )
        )

    records.sort(key=lambda rec: (-rec[0], rec[1], rec[2]))
    return [rec[3] for rec in records]
