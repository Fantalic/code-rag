"""Entity exploration mixin for LightRAGClient."""

import hashlib
import re
from typing import Optional

from .client_errors import LightRAGAPIError, LightRAGValidationError
from .client_helpers import (
    _find_entity_node,
    _find_entity_node_key,
    _module_qualified_match,
    _node_display_name,
    _safe_entity_data,
)
from .filegraph import edge_endpoints
from .models import (
    EntityDetailsResponse,
    EntityInfo,
    EntityNeighborsResponse,
    GetEntitiesInFileResponse,
    GetNodesResponse,
    InterfaceMethodInfo,
    InterfaceMethodsResponse,
    ListEntitiesResponse,
    RelatedFilesResponse,
    RelationDetailResponse,
    RelationInfo,
    SearchEntitiesResponse,
)


class LightRAGExploreMixin:
    """Graph exploration helpers: neighbors, details, nodes and entities."""

    async def get_entity_neighbors(
        self, entity_name: str, limit: int = 50
    ) -> EntityNeighborsResponse:
        """Get entities directly connected to an entity (1-hop), capped by `limit`.

        Hub nodes (e.g. a base class every game references) previously returned
        their entire neighborhood unbounded; totals always reflect the true
        counts and `truncated` signals when the cap engaged.
        """
        graph = await self.get_knowledge_graph(label="*")
        node = _find_entity_node(graph, entity_name)
        if node is None:
            raise LightRAGAPIError(f"Entity '{entity_name}' not found")

        # Edges may reference either the raw node id or its display name.
        endpoint_names = {
            n for n in {node.get("id") or "", _node_display_name(node)} if n
        }

        nodes_by_id: dict[str, dict] = {}
        for n in graph.nodes:
            for key in {n.get("id") or "", _node_display_name(n)}:
                if key:
                    nodes_by_id[key] = n

        neighbors: list[EntityInfo] = []
        seen_neighbor_keys: set[str] = set()
        incoming: list[RelationInfo] = []
        outgoing: list[RelationInfo] = []
        total_incoming = 0
        total_outgoing = 0

        def _build_neighbor(target_key: str) -> None:
            """Append the neighbor node for an edge endpoint, deduped."""
            neighbor = nodes_by_id.get(target_key)
            if neighbor is None:
                return
            key = _find_entity_node_key(neighbor)
            if key in seen_neighbor_keys:
                return
            seen_neighbor_keys.add(key)
            fallback = f"neighbor_{target_key}" if target_key else "neighbor_unknown"
            data = _safe_entity_data(neighbor, fallback)
            try:
                neighbors.append(EntityInfo(**data))
            except Exception:
                data["name"] = fallback
                neighbors.append(EntityInfo(**data))

        for edge in graph.edges:
            src, tgt = edge_endpoints(edge)
            is_source = src in endpoint_names
            is_target = tgt in endpoint_names
            if not (is_source or is_target):
                continue

            rel_data = {
                "id": edge.get("id", f"{src}-{tgt}"),
                "source_entity": src,
                "target_entity": tgt,
                "type": edge.get("type", ""),
                "properties": edge.get("properties", {}),
                "weight": edge.get("weight"),
            }
            rel = RelationInfo(**rel_data)

            if is_source:
                total_outgoing += 1
                if len(outgoing) < limit:
                    outgoing.append(rel)
                    _build_neighbor(tgt)
            if is_target:
                total_incoming += 1
                if len(incoming) < limit:
                    incoming.append(rel)
                    _build_neighbor(src)

        truncated = (
            total_incoming > len(incoming) or total_outgoing > len(outgoing) or False
        )
        return EntityNeighborsResponse(
            entity_name=_node_display_name(node) or entity_name,
            neighbors=neighbors,
            incoming_relations=incoming,
            outgoing_relations=outgoing,
            total_neighbors=len(seen_neighbor_keys),
            total_incoming=total_incoming,
            total_outgoing=total_outgoing,
            truncated=truncated,
            limit=limit,
        )

    async def get_entity_details(
        self, entity_name: str, depth: int = 3
    ) -> EntityDetailsResponse:
        """Get full details of an entity including its relations.

        Args:
            entity_name: Name of the entity
            depth: Detail level — 1=entity only, 2=structural, 3=full (default)
        """
        graph = await self.get_knowledge_graph(label="*")
        node = _find_entity_node(graph, entity_name)
        if node is None:
            raise LightRAGAPIError(f"Entity '{entity_name}' not found")

        entity_data = _safe_entity_data(node, entity_name)
        try:
            entity_info = EntityInfo(**entity_data)
        except Exception:
            entity_data["name"] = entity_name
            entity_info = EntityInfo(**entity_data)

        # Edges may reference either the raw node id or its display name.
        resolved_name = _node_display_name(node) or entity_name
        endpoint_names = {n for n in {node.get("id") or "", resolved_name} if n}

        incoming: list[RelationInfo] = []
        outgoing: list[RelationInfo] = []
        all_relations: list[RelationInfo] = []

        for edge in graph.edges:
            src, tgt = edge_endpoints(edge)
            is_source = src in endpoint_names
            is_target = tgt in endpoint_names
            if not (is_source or is_target):
                continue

            rel_data = {
                "id": edge.get("id", f"{src}-{tgt}"),
                "source_entity": src,
                "target_entity": tgt,
                "type": edge.get("type", ""),
                "properties": edge.get("properties", {}),
                "weight": edge.get("weight"),
            }
            rel = RelationInfo(**rel_data)

            all_relations.append(rel)
            if is_target:
                incoming.append(rel)
            if is_source:
                outgoing.append(rel)

        # Filter by depth
        if depth < 3:
            structural_kw = {
                "calls",
                "contains",
                "defines",
                "has",
                "nested",
                "method",
                "property",
            }
            all_relations = [
                r
                for r in all_relations
                if structural_kw
                & set(
                    kw.strip()
                    for kw in r.properties.get("keywords", "").split(",")
                    if kw.strip()
                )
            ]
            # Compare against the resolved endpoint names, not the raw
            # caller-provided string: module-qualified lookups (e.g.
            # "puppet.walkPose") resolve to the node's real id/display name.
            incoming = [r for r in all_relations if r.target_entity in endpoint_names]
            outgoing = [r for r in all_relations if r.source_entity in endpoint_names]

        if depth == 1:
            all_relations = []
            incoming = []
            outgoing = []

        return EntityDetailsResponse(
            entity=entity_info,
            relations=all_relations,
            incoming_relations=incoming,
            outgoing_relations=outgoing,
        )

    async def list_entities_by_type(
        self,
        entity_type: str,
        node: Optional[str] = None,
        limit: int = 100,
        offset: int = 0,
    ) -> ListEntitiesResponse:
        """List entities of a specific type with pagination and optional node filter."""
        graph = await self.get_knowledge_graph(label="*")

        connected_names: Optional[set[str]] = None
        if node:
            connected_names = set()
            for edge in graph.edges:
                src, tgt = edge_endpoints(edge)
                if src == node:
                    connected_names.add(tgt)
                elif tgt == node:
                    connected_names.add(src)

        entities: list[EntityInfo] = []
        for n in graph.nodes:
            node_type = n.get("properties", {}).get("entity_type", "")
            if node_type.lower() != entity_type.lower():
                continue
            if connected_names is not None:
                node_id = n.get("id") or n.get("name") or ""
                props = n.get("properties") or {}
                candidate_names = {
                    node_id,
                    props.get("entity_name", ""),
                    props.get("name", ""),
                }
                if not (candidate_names & connected_names):
                    continue
            node_id = n.get("id") or n.get("name") or ""
            fallback_name = (
                f"{entity_type.lower()}_{node_id}"
                if node_id
                else f"entity_{hashlib.md5(str(n).encode()).hexdigest()[:8]}"
            )
            entity_data = _safe_entity_data(n, fallback_name)
            try:
                entities.append(EntityInfo(**entity_data))
            except Exception:
                entity_data["name"] = fallback_name
                entities.append(EntityInfo(**entity_data))

        total = len(entities)
        paginated = entities[offset : offset + limit]

        return ListEntitiesResponse(
            entity_type=entity_type,
            node=node,
            entities=paginated,
            total=total,
            returned=len(paginated),
        )

    async def get_nodes(
        self,
        entity_type: str = "",
        name: str = "",
        file_path: str = "",
        connected_to: str = "",
        file_match: str = "auto",
        limit: int = 100,
        offset: int = 0,
    ) -> GetNodesResponse:
        """Filter entities by any combination of: entity_type, name (substring
        or module-qualified name like 'puppet.walkPose'), file_path,
        connected_to (graph connection). Empty/omitted filters are no-ops.
        All filters AND-combine. Paginated via offset/limit.

        `file_match` controls how `file_path` compares (case- and
        separator-insensitive): "auto" (default — exact path or path-boundary
        suffix, so "main.zig" matches "src/main.zig" but never
        "src/bake_main.zig"), "contains" (substring) or "exact" (normalized
        full-path equality — avoids Snake matching Snake1/Snake2-style false
        positives).
        """
        try:
            graph = await self.get_knowledge_graph(label="*")
        except Exception as e:
            self.logger.error(f"Error fetching graph for get_nodes: {e}")
            return GetNodesResponse(
                entities=[],
                total=0,
                returned=0,
                filters={
                    k: v
                    for k, v in {
                        "entity_type": entity_type,
                        "name": name,
                        "file_path": file_path,
                        "file_match": (file_match or "auto") if file_path else "",
                        "connected_to": connected_to,
                    }.items()
                    if v
                },
            )

        etype_lower = entity_type.strip().lower()
        name_lower = name.strip().lower()
        fpath_lower = file_path.strip().lower().replace("\\", "/")
        match_mode = (file_match or "auto").strip().lower()
        if match_mode not in ("auto", "contains", "exact"):
            raise LightRAGValidationError(
                f"Invalid file_match '{file_match}'. Must be 'auto', 'contains' or 'exact'"
            )
        conn = connected_to.strip()

        connected_names: Optional[set[str]] = None
        if conn:
            connected_names = set()
            for edge in graph.edges:
                src, tgt = edge_endpoints(edge)
                if src == conn:
                    connected_names.add(tgt)
                elif tgt == conn:
                    connected_names.add(src)

        entities: list[EntityInfo] = []
        for n in graph.nodes:
            props = n.get("properties") or {}
            node_id = n.get("id") or n.get("name") or ""
            entity_name = props.get("entity_name") or n.get("name") or node_id or ""
            node_type = props.get("entity_type", "")
            node_fp = n.get("file_path") or props.get("file_path", "")
            node_fp_clean = node_fp.lower().replace("\\", "/") if node_fp else ""

            if etype_lower and node_type.lower() != etype_lower:
                continue
            if (
                name_lower
                and name_lower not in entity_name.lower()
                and not _module_qualified_match(n, name)
            ):
                continue
            if fpath_lower:
                if match_mode == "exact":
                    if node_fp_clean != fpath_lower:
                        continue
                elif match_mode == "contains":
                    if fpath_lower not in node_fp_clean:
                        continue
                else:  # auto: exact path or path-boundary suffix
                    node_norm = node_fp_clean
                    while node_norm.startswith("./"):
                        node_norm = node_norm[2:]
                    query_norm = fpath_lower
                    while query_norm.startswith("./"):
                        query_norm = query_norm[2:]
                    if not (
                        node_norm == query_norm
                        or node_norm.endswith("/" + query_norm)
                    ):
                        continue
            if connected_names is not None:
                candidates = {node_id, entity_name, props.get("name", "")}
                if not (candidates & connected_names):
                    continue

            fallback_name = (
                entity_name
                or f"entity_{node_id or hashlib.md5(str(n).encode()).hexdigest()[:8]}"
            )
            entity_data = _safe_entity_data(n, fallback_name)
            try:
                entities.append(EntityInfo(**entity_data))
            except Exception:
                entity_data["name"] = fallback_name
                entities.append(EntityInfo(**entity_data))

        total = len(entities)
        paginated = entities[offset : offset + limit]
        return GetNodesResponse(
            entities=paginated,
            total=total,
            returned=len(paginated),
            filters={
                k: v
                for k, v in {
                    "entity_type": entity_type,
                    "name": name,
                    "file_path": file_path,
                    "file_match": match_mode if file_path else "",
                    "connected_to": connected_to,
                }.items()
                if v
            },
        )

    async def get_entities_in_file(self, file_path: str) -> GetEntitiesInFileResponse:
        """Get all entities from a specific file path."""
        entities: list[EntityInfo] = []
        fp_lower = file_path.lower().replace("\\", "/")

        try:
            graph = await self.get_knowledge_graph(label="*")
        except Exception as e:
            self.logger.error(f"Error fetching graph for file entities: {e}")
            return GetEntitiesInFileResponse(
                file_path=file_path,
                entities=[],
                total=0,
            )

        for node in graph.nodes:
            props = node.get("properties") or {}
            node_fp = node.get("file_path") or props.get("file_path", "")
            if node_fp:
                node_fp_clean = node_fp.lower().replace("\\", "/")
                if node_fp_clean == fp_lower:
                    node_id = node.get("id") or node.get("name") or ""
                    fallback_name = (
                        f"entity_{node_id}"
                        if node_id
                        else f"file_entity_{hashlib.md5(str(node).encode()).hexdigest()[:8]}"
                    )
                    entity_data = _safe_entity_data(node, fallback_name)
                    try:
                        entities.append(EntityInfo(**entity_data))
                    except Exception:
                        entity_data["name"] = fallback_name
                        entities.append(EntityInfo(**entity_data))

        return GetEntitiesInFileResponse(
            file_path=file_path,
            entities=entities,
            total=len(entities),
        )

    async def search_entities(
        self, pattern: str, entity_type: Optional[str] = None, limit: int = 50
    ) -> SearchEntitiesResponse:
        """Search entities by regex pattern on names and descriptions."""
        try:
            compiled = re.compile(pattern, re.IGNORECASE)
        except re.error:
            raise LightRAGValidationError(f"Invalid regex pattern: {pattern}")

        try:
            graph = await self.get_knowledge_graph(label="*")
        except Exception as e:
            self.logger.error(f"Error fetching graph for search: {e}")
            return SearchEntitiesResponse(
                pattern=pattern,
                matches=[],
                total=0,
            )

        matches: list[EntityInfo] = []
        for node in graph.nodes:
            node_id = node.get("id") or node.get("name") or ""
            node_name = (
                node.get("properties", {}).get("entity_name")
                or node.get("name")
                or node_id
            )
            desc = node.get("properties", {}).get("description", "")

            if compiled.search(node_name) or compiled.search(desc):
                if entity_type:
                    node_type = node.get("properties", {}).get("entity_type", "")
                    if node_type.lower() != entity_type.lower():
                        continue
                fallback_name = (
                    node_name
                    if node_name
                    else f"search_{hashlib.md5(str(node).encode()).hexdigest()[:8]}"
                )
                entity_data = _safe_entity_data(node, fallback_name)
                try:
                    matches.append(EntityInfo(**entity_data))
                except Exception:
                    entity_data["name"] = fallback_name
                    matches.append(EntityInfo(**entity_data))
                if len(matches) >= limit:
                    break

        return SearchEntitiesResponse(
            pattern=pattern,
            matches=matches,
            total=len(matches),
        )

    async def get_relation_detail(
        self, entity_name: str, relation_type: str = ""
    ) -> RelationDetailResponse:
        """Get relations for an entity. If relation_type is omitted, all relations are returned."""
        try:
            graph = await self.get_knowledge_graph(label="*")
        except Exception as e:
            self.logger.error(f"Error fetching graph for relation detail: {e}")
            return RelationDetailResponse(
                entity_name=entity_name,
                relation_type=relation_type or "*",
                relations=[],
                total=0,
            )

        relations: list[RelationInfo] = []
        for edge in graph.edges:
            src, tgt = edge_endpoints(edge)
            kw = edge.get("properties", {}).get("keywords", "")
            if src != entity_name and tgt != entity_name:
                continue
            if relation_type and relation_type.lower() not in kw.lower():
                continue
            rel_data = {
                "id": edge.get("id", f"{src}-{tgt}"),
                "source_entity": src,
                "target_entity": tgt,
                "type": kw,
                "properties": edge.get("properties", {}),
                "weight": edge.get("weight"),
            }
            try:
                relations.append(RelationInfo(**rel_data))
            except Exception:
                pass

        return RelationDetailResponse(
            entity_name=entity_name,
            relation_type=relation_type,
            relations=relations,
            total=len(relations),
        )

    async def get_node_details(
        self,
        entity_name: str,
        view: str = "details",
        relation_type: str = "",
        depth: int = 2,
        limit: int = 50,
    ):
        """Unified node lookup. `view` selects the response shape:
        - "details"   : entity + incoming + outgoing relations (depth-filtered)
        - "relations" : relations involving the node (optionally filtered)
        - "neighbors" : 1-hop neighbor entities + connecting relations
                        (capped by `limit`; totals stay true, truncated flag set)
        """
        view_norm = (view or "details").lower()
        if view_norm == "relations":
            return await self.get_relation_detail(
                entity_name=entity_name, relation_type=relation_type
            )
        if view_norm == "neighbors":
            return await self.get_entity_neighbors(entity_name=entity_name, limit=limit)
        return await self.get_entity_details(entity_name=entity_name, depth=depth)

    async def find_related_files(self, entity_or_file: str) -> RelatedFilesResponse:
        """Find all files related to an entity or file path."""
        try:
            graph = await self.get_knowledge_graph(label="*")
        except Exception as e:
            self.logger.error(f"Error fetching graph for related files: {e}")
            return RelatedFilesResponse(
                query=entity_or_file, files=[], entities_per_file={}, total_files=0
            )

        related_files: dict[str, set[str]] = {}
        query_lower = entity_or_file.lower().replace("\\", "/")

        for node in graph.nodes:
            props = node.get("properties") or {}
            file_path = props.get("file_path", "")
            if not file_path:
                continue
            file_lower = file_path.lower().replace("\\", "/")

            match = False
            # Match by exact file path
            if file_lower == query_lower:
                match = True
            # Match by entity name
            node_name = props.get("entity_name") or node.get("id") or ""
            if query_lower in node_name.lower() or node_name.lower() == query_lower:
                match = True

            if match:
                related_files.setdefault(file_path, set()).add(node_name)

        # Also check edges: find entities connected to the query entity/file
        for edge in graph.edges:
            src, tgt = edge_endpoints(edge)
            props = edge.get("properties") or {}
            src_fp = props.get("file_path", "")
            tgt_fp = props.get("file_path", "")

            for candidate in [src, tgt, src_fp, tgt_fp]:
                cand_lower = candidate.lower().replace("\\", "/")
                if query_lower in cand_lower or cand_lower == query_lower:
                    for node in graph.nodes:
                        n_props = node.get("properties") or {}
                        n_fp = n_props.get("file_path", "")
                        if n_fp:
                            n_fp_lower = n_fp.lower().replace("\\", "/")
                            if n_fp_lower not in {
                                f.lower().replace("\\", "/") for f in related_files
                            }:
                                n_name = (
                                    n_props.get("entity_name") or node.get("id") or ""
                                )
                                related_files.setdefault(n_fp, set()).add(n_name)

        files_list = sorted(related_files.keys())
        entities_per_file = {
            f: sorted(list(entities)) for f, entities in related_files.items()
        }

        return RelatedFilesResponse(
            query=entity_or_file,
            files=files_list,
            entities_per_file=entities_per_file,
            total_files=len(files_list),
        )

    async def get_interface_methods(
        self, interface_name: str
    ) -> InterfaceMethodsResponse:
        """Get methods declared by an interface and classes that implement it."""
        try:
            graph = await self.get_knowledge_graph(label="*")
        except Exception as e:
            self.logger.error(f"Error fetching graph for interface methods: {e}")
            return InterfaceMethodsResponse(
                interface_name=interface_name,
                methods=[],
                implementing_classes=[],
            )

        methods: list[InterfaceMethodInfo] = []
        implementing_classes: list[str] = []

        for edge in graph.edges:
            src, tgt = edge_endpoints(edge)
            kw = edge.get("properties", {}).get("keywords", "")

            # Interface declares method: interface -> method (via defines)
            if src == interface_name and kw == "defines,method":
                methods.append(
                    InterfaceMethodInfo(
                        method_name=tgt,
                        description=edge.get("properties", {}).get("description", ""),
                    )
                )

            # Class implements interface: class --implements--> interface
            if tgt == interface_name and kw == "implements":
                implementing_classes.append(src)

        return InterfaceMethodsResponse(
            interface_name=interface_name,
            methods=methods,
            implementing_classes=implementing_classes,
        )
