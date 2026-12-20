"""Related-file and derived file-graph methods mixin for LightRAGClient."""

from .filegraph import build_file_graph
from .models import (
    DocumentInfo,
    FileCyclesResponse,
    FileDependenciesResponse,
    FileStatInfo,
    FileStatsResponse,
    QueryDataResponse,
    QueryRequest,
    RelatedFileInfo,
    RelatedFilesResponse,
)


class LightRAGFilesMixin:
    """Related-files and derived file-level view methods."""

    async def get_related_files(
        self, query: str, mode: str = "mix", limit: int = 10
    ) -> RelatedFilesResponse:
        """Get files related to a query or keywords.

        Uses /query/data endpoint which returns structured results with
        entities, relationships, chunks, and references (file paths).
        """
        request_data = QueryRequest(query=query, mode=mode, only_need_context=True)
        response_data = await self._make_request(
            "POST", "/query/data", request_data.model_dump()
        )
        result = QueryDataResponse(**response_data)

        files: list[RelatedFileInfo] = []
        seen_paths: set[str] = set()

        data = result.data
        if isinstance(data, dict):
            for entity in data.get("entities", []):
                props = entity.get("properties") or {}
                fp = entity.get("file_path") or props.get("file_path")
                desc = entity.get("description") or props.get("description", "")
                if fp and fp not in seen_paths:
                    seen_paths.add(fp)
                    files.append(
                        RelatedFileInfo(
                            file_path=fp,
                            snippet=desc,
                        )
                    )
                    if len(files) >= limit:
                        break

            if len(files) < limit:
                for ref in data.get("references", []):
                    fp = ref.get("file_path")
                    if fp and fp not in seen_paths:
                        seen_paths.add(fp)
                        files.append(
                            RelatedFileInfo(
                                file_path=fp,
                                chunk_id=ref.get("chunk_id"),
                            )
                        )
                        if len(files) >= limit:
                            break

        return RelatedFilesResponse(
            related_files=[
                DocumentInfo(
                    id=f.file_path,
                    title=f.file_path.split("/")[-1].split("\\")[-1],
                    snippet=f.snippet or "",
                )
                for f in files
            ],
            query=query,
            total_found=len(files),
        )

    # --- Derived file-level views ---

    async def get_file_dependencies(self, file_path: str) -> FileDependenciesResponse:
        """Return files this file references and files that depend on it.

        Derived on demand from the knowledge graph; no file nodes are stored.
        """
        graph = await self.get_knowledge_graph(label="*")
        fg = build_file_graph(graph.nodes, graph.edges)
        resolved = fg.resolve_file(file_path)
        if resolved is None:
            return FileDependenciesResponse(file_path=file_path, not_found=True)
        return FileDependenciesResponse(
            file_path=resolved,
            references=fg.references(resolved),
            dependents=fg.dependents(resolved),
            entities=fg.entities(resolved),
            not_found=False,
        )

    async def file_dependency_cycles(self) -> FileCyclesResponse:
        """Return dependency cycles between files (Tarjan SCC)."""
        graph = await self.get_knowledge_graph(label="*")
        fg = build_file_graph(graph.nodes, graph.edges)
        cycles = fg.cycles()
        return FileCyclesResponse(cycles=cycles, count=len(cycles))

    async def get_file_stats(self) -> FileStatsResponse:
        """Return per-file stats (nodes, fan-in, fan-out)."""
        graph = await self.get_knowledge_graph(label="*")
        fg = build_file_graph(graph.nodes, graph.edges)
        files = [
            FileStatInfo(
                file_path=f["file_path"],
                nodes=f["nodes"],
                fan_in=f["fan_in"],
                fan_out=f["fan_out"],
            )
            for f in fg.stats()
        ]
        return FileStatsResponse(files=files, total_files=len(files))
