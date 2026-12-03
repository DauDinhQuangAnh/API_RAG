from __future__ import annotations

import hashlib
import os
import uuid
from typing import Any

from fastapi import HTTPException

from chunking import ProtonxSemanticChunker
from API_RAG_NEW.config import (
    DEFAULT_COLLECTION_DESCRIPTION,
    EmbeddingRuntime,
    INGEST_BATCH_SIZE,
    LOCAL_EMBEDDING_PROVIDER,
)
from API_RAG_NEW.rag_pipeline import (
    add_records_to_collection,
    clean_collection_name,
)
from API_RAG_NEW.schemas import IngestResponse
from API_RAG_NEW._services_shared import (
    _clean_logical_collection_name,
    _get_collection_or_404,
    _runtime_for_provider,
    logical_collection_name,
    resolve_chunking_profile,
    storage_collection_name,
    logger,
)
from API_RAG_NEW.collection_service import (
    _embedding_collection_metadata,
    _validate_collection_embedding_metadata,
)
from API_RAG_NEW.ingest_extractors import (
    _extract_non_pdf_document_text,
    _extract_pdf_pages,
    _extract_pdf_pages_with_tables,
)
from API_RAG_NEW.ingest_chunking import (
    _finalize_chunk_stats,
    _iter_document_chunk_records,
    _iter_hybrid_document_chunk_records,
    _iter_hybrid_pdf_chunk_records,
    _iter_pdf_chunk_records,
    _merge_chunk_stats,
    _new_chunk_stats,
    _update_chunk_stats,
)

def ingest_file_content(
    file_name: str,
    raw_content: bytes,
    requested_collection_name: str | None,
    provider: str = LOCAL_EMBEDDING_PROVIDER,
    chunking_profile: str | None = None,
) -> IngestResponse:
    runtime = _runtime_for_provider(provider)
    effective_chunking_profile = resolve_chunking_profile(chunking_profile)
    extension = os.path.splitext(file_name)[1].casefold()
    if extension not in {".docx", ".pdf", ".txt", ".text", ".xlsx", ".md"}:
        raise HTTPException(
            status_code=400,
            detail="Only DOCX, PDF, TXT, TEXT, XLSX, and MD files are supported.",
        )

    final_collection_name = _resolve_collection_name(file_name, requested_collection_name)
    final_storage_name = storage_collection_name(runtime.provider, final_collection_name)
    file_hash = _content_hash(raw_content)
    collection_created = False
    existing_names = {
        collection.name for collection in runtime.chroma_client.list_collections()
    }
    if final_storage_name in existing_names:
        collection = _get_collection_or_404(runtime, final_storage_name)
        _validate_collection_embedding_metadata(runtime, collection)
    else:
        collection = runtime.chroma_client.get_or_create_collection(
            name=final_storage_name,
            metadata=_embedding_collection_metadata(
                runtime,
                DEFAULT_COLLECTION_DESCRIPTION,
                logical_name=final_collection_name,
                storage_name=final_storage_name,
            ),
        )
        collection_created = True

    chunker = ProtonxSemanticChunker(model=runtime.embedding_model)
    pending_records: list[dict[str, Any]] = []
    chunk_count = 0
    warnings: list[str] = []
    requested_profile = effective_chunking_profile
    effective_profile = requested_profile
    chunk_stats = _new_chunk_stats(effective_profile)

    try:
        try:
            source_count, records, build_stats = _build_ingest_records(
                extension,
                raw_content,
                file_name,
                file_hash,
                chunker,
                requested_profile,
            )
            _merge_chunk_stats(chunk_stats, build_stats)
            if requested_profile == "hybrid":
                records = list(records)
        except Exception as exc:
            if requested_profile != "hybrid":
                raise
            warning = (
                "Hybrid chunking failed; fell back to semantic chunking: "
                f"{exc}"
            )
            warnings.append(warning)
            effective_profile = "semantic"
            chunk_stats = _new_chunk_stats(effective_profile)
            source_count, records, build_stats = _build_ingest_records(
                extension,
                raw_content,
                file_name,
                file_hash,
                chunker,
                effective_profile,
            )
            _merge_chunk_stats(chunk_stats, build_stats)

        _validate_collection_chunking_profile(collection, effective_profile)

        for record in records:
            _update_chunk_stats(chunk_stats, record)
            pending_records.append(record)
            if len(pending_records) >= INGEST_BATCH_SIZE:
                chunk_count += add_records_to_collection(
                    pending_records,
                    runtime.embedding_model,
                    collection,
                )
                pending_records.clear()

        if pending_records:
            chunk_count += add_records_to_collection(
                pending_records,
                runtime.embedding_model,
                collection,
            )

        if chunk_count == 0:
            raise HTTPException(status_code=400, detail="No valid text to chunk.")

        _set_collection_chunking_profile(collection, runtime, effective_profile)

        return IngestResponse(
            collection_name=final_collection_name,
            rows=source_count,
            chunks=chunk_count,
            warnings=warnings,
            chunking_profile=effective_profile,
            chunk_stats=_finalize_chunk_stats(chunk_stats, chunk_count),
        )
    except Exception:
        _rollback_new_empty_collection(
            runtime,
            final_storage_name,
            collection,
            collection_created=collection_created,
            chunks_added=chunk_count,
        )
        raise


def delete_document(
    collection_name: str,
    source: str,
    provider: str = LOCAL_EMBEDDING_PROVIDER,
) -> dict[str, object]:
    runtime = _runtime_for_provider(provider)
    storage_name = storage_collection_name(runtime.provider, collection_name)
    collection = _get_collection_or_404(runtime, storage_name)
    _validate_collection_embedding_metadata(runtime, collection)
    try:
        collection.delete(where={"source": source})
    except Exception as exc:
        raise HTTPException(
            status_code=500,
            detail=f"Failed to delete document: {exc}",
        ) from exc
    return {"detail": f"Document '{source}' deleted successfully.", "source": source}


def list_documents(
    collection_name: str,
    provider: str = LOCAL_EMBEDDING_PROVIDER,
) -> dict[str, list[dict[str, Any]]]:
    runtime = _runtime_for_provider(provider)
    storage_name = storage_collection_name(runtime.provider, collection_name)
    collection = _get_collection_or_404(runtime, storage_name)
    _validate_collection_embedding_metadata(runtime, collection)

    payload = collection.get(include=["metadatas"])
    metadatas = payload.get("metadatas") or []

    sources: dict[str, dict[str, Any]] = {}
    for meta in metadatas:
        if not isinstance(meta, dict):
            continue
        source = meta.get("source")
        if not source:
            continue
        if source not in sources:
            sources[source] = {
                "source": source,
                "source_type": meta.get("source_type"),
                "chunk_count": 0,
                "doc_id": meta.get("doc_id"),
            }
        sources[source]["chunk_count"] += 1

    return {"documents": list(sources.values())}


def _rollback_new_empty_collection(
    runtime: EmbeddingRuntime,
    storage_name: str,
    collection: Any,
    *,
    collection_created: bool,
    chunks_added: int,
) -> None:
    if not collection_created or chunks_added > 0:
        return

    try:
        current_count = int(collection.count())
    except Exception as exc:
        logger.warning(
            "Skipping ingest rollback for %s because collection count failed: %s",
            storage_name,
            exc,
        )
        return

    if current_count != 0:
        logger.info(
            "Skipping ingest rollback for %s because collection count is %s.",
            storage_name,
            current_count,
        )
        return

    try:
        logger.warning("Rolling back newly created empty collection %s.", storage_name)
        runtime.chroma_client.delete_collection(name=storage_name)
    except Exception as exc:
        logger.warning(
            "Failed to roll back newly created empty collection %s: %s",
            storage_name,
            exc,
        )


def _build_ingest_records(
    extension: str,
    raw_content: bytes,
    file_name: str,
    file_hash: str,
    chunker: ProtonxSemanticChunker,
    chunking_profile: str,
) -> tuple[int, Any, dict[str, Any]]:
    if extension == ".pdf":
        if chunking_profile == "hybrid":
            pages_with_tables = _extract_pdf_pages_with_tables(raw_content)
            cleanup_stats = {"skipped_flattened_table_chunks": 0}
            records = list(
                _iter_hybrid_pdf_chunk_records(
                    pages_with_tables,
                    file_name,
                    extension,
                    file_hash,
                    chunker,
                    cleanup_stats=cleanup_stats,
                )
            )
            return (1, records, cleanup_stats)
        pages = _extract_pdf_pages(raw_content)
        return (
            1,
            _iter_pdf_chunk_records(pages, file_name, extension, file_hash, chunker),
            {},
        )

    text = _extract_non_pdf_document_text(file_name, raw_content, extension)
    if chunking_profile == "hybrid":
        return (
            1,
            _iter_hybrid_document_chunk_records(
                text, file_name, extension, file_hash, chunker
            ),
            {},
        )
    return (
        1,
        _iter_document_chunk_records(text, file_name, extension, file_hash, chunker),
        {},
    )


def _validate_collection_chunking_profile(
    collection: Any,
    effective_chunking_profile: str,
) -> None:
    metadata = collection.metadata or {}
    existing_profile = metadata.get("chunking_profile")
    if existing_profile is None:
        return
    if str(existing_profile).strip().casefold() == effective_chunking_profile:
        return
    raise HTTPException(
        status_code=400,
        detail=(
            "Collection was created with a different chunking_profile. "
            "Please create a new collection or re-ingest documents."
        ),
    )


def _set_collection_chunking_profile(
    collection: Any,
    runtime: EmbeddingRuntime,
    final_profile: str,
) -> None:
    merged_metadata = dict(collection.metadata or {})
    merged_metadata.update(
        _embedding_collection_metadata(
            runtime,
            None,
            final_profile,
            logical_name=logical_collection_name(
                runtime.provider,
                collection.name,
                collection.metadata,
            ),
            storage_name=collection.name,
        )
    )
    collection.modify(metadata=merged_metadata)


def _resolve_collection_name(
    file_name: str, requested_collection_name: str | None
) -> str:
    if requested_collection_name:
        try:
            return _clean_logical_collection_name(requested_collection_name)
        except HTTPException as exc:
            if exc.detail == "Invalid collection name.":
                raise HTTPException(
                    status_code=400,
                    detail="Invalid collection_name.",
                ) from exc
            raise

    base_name = clean_collection_name(os.path.splitext(file_name)[0]) or "rag_collection"
    return f"rag_collection_{base_name}_{uuid.uuid4().hex[:6]}"


def _content_hash(raw_content: bytes) -> str:
    return hashlib.sha256(raw_content).hexdigest()
