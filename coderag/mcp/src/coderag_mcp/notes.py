"""Note entity helpers: attach and list agent notes on graph nodes."""

import hashlib
import time
from typing import Any

from .client import LightRAGClient
from .models import AddNoteResponse


async def _handle_add_note(
    client: LightRAGClient, entity_name: str, note_text: str
) -> AddNoteResponse:
    exists_resp = await client.check_entity_exists(entity_name)
    if not exists_resp.exists:
        return AddNoteResponse(
            status="error",
            entity_name=entity_name,
            message=f"Entity '{entity_name}' not found in the knowledge graph",
        )

    ts_ms = int(time.time() * 1000)
    ts_hash = hashlib.sha256(f"{entity_name}:{ts_ms}:{note_text}".encode()).hexdigest()[
        :6
    ]
    iso_ts = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts_ms / 1000.0))
    note_entity_name = f"note:{ts_ms}:{ts_hash}"

    entity_data = {
        "description": f"[agent annotation @ {iso_ts}] {note_text}",
        "entity_type": "NOTE",
        "keywords": ["note", "annotation", "agent"],
        "source_id": "coderag-mcp",
    }
    create_resp = await client.create_entity(note_entity_name, entity_data)
    if create_resp.status != "success" and "success" not in create_resp.message.lower():
        return AddNoteResponse(
            status="error",
            entity_name=entity_name,
            message=f"Failed to create note entity: {create_resp.message}",
        )

    relation_data = {
        "description": f"Annotation attached at {iso_ts}",
        "keywords": "has_note,annotation",
        "weight": 1.0,
    }
    relation_resp = await client.create_relation(
        entity_name, note_entity_name, relation_data
    )

    return AddNoteResponse(
        status="success",
        entity_name=entity_name,
        note_entity_name=note_entity_name,
        note_text=note_text,
        relationship_created=relation_resp.created,
        message="Note entity created and linked via HAS_NOTE relationship",
    )


async def _list_notes_for_node(
    client: LightRAGClient, node_name: str
) -> list[dict[str, Any]]:
    """Walk the graph for HAS_NOTE edges pointing to `node_name`.

    Returns NOTE entities sorted newest-first by their sortable name prefix
    (note:{timestamp_ms}:...).
    """
    graph = await client.get_knowledge_graph(label="*")
    note_names: set[str] = set()
    for edge in graph.edges:
        src = edge.get("source") or edge.get("src_id") or ""
        tgt = edge.get("target") or edge.get("tgt_id") or ""
        kw = str(edge.get("properties", {}).get("keywords", "")).lower()
        if "has_note" not in kw:
            continue
        # attach_note_to_node creates  annotated --HAS_NOTE--> note ;
        # accept the reverse direction too so legacy/other writers still list.
        if tgt == node_name:
            note_names.add(src)
        elif src == node_name:
            note_names.add(tgt)

    notes: list[dict[str, Any]] = []
    by_name: dict[str, dict[str, Any]] = {}
    for n in graph.nodes:
        props = n.get("properties") or {}
        name = props.get("entity_name") or n.get("id") or n.get("name") or ""
        if name in note_names:
            by_name[name] = {
                "note_entity_name": name,
                "description": props.get("description", ""),
                "created_at": _extract_iso_timestamp(
                    name, props.get("description", "")
                ),
            }
    for name in sorted(note_names, reverse=True):
        if name in by_name:
            notes.append(by_name[name])
    return notes


def _extract_iso_timestamp(note_name: str, description: str) -> str:
    """Best-effort ISO timestamp from note name (preferred) or description."""
    try:
        if note_name.startswith("note:"):
            parts = note_name.split(":")
            if len(parts) >= 2:
                ts_ms = int(parts[1])
                return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts_ms / 1000.0))
    except (ValueError, IndexError):
        pass
    if "[agent annotation @ " in description:
        try:
            return description.split("[agent annotation @ ", 1)[1].split("]", 1)[0]
        except IndexError:
            pass
    return ""
