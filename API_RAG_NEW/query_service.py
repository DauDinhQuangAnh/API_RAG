from __future__ import annotations

import json
import time
from collections.abc import Generator
from typing import Any

from fastapi import HTTPException

from llms.onlinellms import OnlineLLMs

from API_RAG_NEW.citations import build_citations_from_metadatas
from API_RAG_NEW.config import (
    GEMINI_MODEL,
    GEMINI_RERANKER_MODEL,
    LOCAL_EMBEDDING_PROVIDER,
    RAG_CROSS_ENCODER_MODEL,
    RAG_DEBUG_MODE,
    RAG_ENABLE_DISTANCE_GUARD,
    RAG_ENABLE_EVIDENCE_GUARD,
    RAG_ENABLE_FINAL_ANSWER_FALLBACK,
    RAG_FINAL_TOP_N,
    RAG_INCLUDE_NEIGHBORS,
    RAG_INITIAL_TOP_K,
    RAG_MAX_CONTEXT_EXPANSION_PER_CANDIDATE,
    RAG_MAX_DISTANCE,
    RAG_MAX_TOTAL_CANDIDATES,
    RAG_RERANKER_TYPE,
    RAG_MIN_LEXICAL_EVIDENCE_SCORE,
    get_gemini_api_key,
)
from API_RAG_NEW.rag_pipeline import vector_search
from API_RAG_NEW.operations import observe_duration
from API_RAG_NEW.schemas import QueryRequest, QueryResponse
from API_RAG_NEW._services_shared import (
    FINAL_ANSWER_FALLBACK_MESSAGE,
    NO_CONTEXT_ANSWER_MESSAGE,
    _get_collection_or_404,
    _runtime_for_provider,
    storage_collection_name,
)
from API_RAG_NEW.collection_service import _validate_collection_embedding_metadata


def query_collection(
    collection_name: str,
    req: QueryRequest,
    provider: str = LOCAL_EMBEDDING_PROVIDER,
) -> QueryResponse:
    if not req.query.strip():
        raise HTTPException(status_code=400, detail="Query must not be empty.")

    runtime = _runtime_for_provider(provider)
    storage_name = storage_collection_name(runtime.provider, collection_name)
    collection = _get_collection_or_404(runtime, storage_name)
    _validate_collection_embedding_metadata(runtime, collection)
    final_n = _resolve_final_docs_retrieval(req)
    retrieval_started_at = time.perf_counter()
    try:
        metadatas, retrieved_data = vector_search(
            runtime.embedding_model,
            req.query,
            collection,
            final_n,
            initial_top_k=RAG_INITIAL_TOP_K,
            include_neighbors=RAG_INCLUDE_NEIGHBORS,
            reranker_type=RAG_RERANKER_TYPE,
            rerank_llm_factory=_build_optional_rerank_llm,
            max_context_expansion_per_candidate=(
                RAG_MAX_CONTEXT_EXPANSION_PER_CANDIDATE
            ),
            max_total_candidates=RAG_MAX_TOTAL_CANDIDATES,
            enable_distance_guard=RAG_ENABLE_DISTANCE_GUARD,
            max_distance=RAG_MAX_DISTANCE,
            enable_evidence_guard=RAG_ENABLE_EVIDENCE_GUARD,
            min_lexical_evidence_score=RAG_MIN_LEXICAL_EVIDENCE_SCORE,
            cross_encoder_model=RAG_CROSS_ENCODER_MODEL,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    finally:
        observe_duration("retrieval", retrieval_started_at)

    final_metadatas = metadatas[0] if metadatas else []
    citations = build_citations_from_metadatas(final_metadatas)
    full_prompt = _build_query_prompt(req.query, retrieved_data)
    include_debug = getattr(req, "include_debug_info", False) or RAG_DEBUG_MODE

    if not str(retrieved_data or "").strip():
        return QueryResponse(
            metadatas=metadatas,
            retrieved_data=retrieved_data,
            answer=NO_CONTEXT_ANSWER_MESSAGE,
            full_prompt=full_prompt if include_debug else None,
            citations=[],
        )

    answer_llm = _build_llm()
    llm_started_at = time.perf_counter()
    try:
        answer = answer_llm.generate_content(full_prompt)
    except Exception as exc:
        if not RAG_ENABLE_FINAL_ANSWER_FALLBACK:
            raise
        print(f"Final answer generation failed: {exc}")
        answer = FINAL_ANSWER_FALLBACK_MESSAGE
    finally:
        observe_duration("llm_answer", llm_started_at)

    return QueryResponse(
        metadatas=metadatas,
        retrieved_data=retrieved_data,
        answer=answer,
        full_prompt=full_prompt if include_debug else None,
        citations=citations,
    )


def query_collection_stream(
    collection_name: str,
    req: QueryRequest,
    provider: str = LOCAL_EMBEDDING_PROVIDER,
) -> Generator[str, None, None]:
    """Sync generator trả SSE events: metadata → token... → done."""
    if not req.query.strip():
        yield _sse({"type": "error", "message": "Query must not be empty."})
        return

    runtime = _runtime_for_provider(provider)
    storage_name = storage_collection_name(runtime.provider, collection_name)
    try:
        collection = _get_collection_or_404(runtime, storage_name)
        _validate_collection_embedding_metadata(runtime, collection)
    except HTTPException as exc:
        yield _sse({"type": "error", "message": exc.detail})
        return

    final_n = _resolve_final_docs_retrieval(req)
    retrieval_started_at = time.perf_counter()
    try:
        metadatas, retrieved_data = vector_search(
            runtime.embedding_model,
            req.query,
            collection,
            final_n,
            initial_top_k=RAG_INITIAL_TOP_K,
            include_neighbors=RAG_INCLUDE_NEIGHBORS,
            reranker_type=RAG_RERANKER_TYPE,
            rerank_llm_factory=_build_optional_rerank_llm,
            max_context_expansion_per_candidate=(
                RAG_MAX_CONTEXT_EXPANSION_PER_CANDIDATE
            ),
            max_total_candidates=RAG_MAX_TOTAL_CANDIDATES,
            enable_distance_guard=RAG_ENABLE_DISTANCE_GUARD,
            max_distance=RAG_MAX_DISTANCE,
            enable_evidence_guard=RAG_ENABLE_EVIDENCE_GUARD,
            min_lexical_evidence_score=RAG_MIN_LEXICAL_EVIDENCE_SCORE,
            cross_encoder_model=RAG_CROSS_ENCODER_MODEL,
        )
    except (ValueError, HTTPException) as exc:
        message = exc.detail if isinstance(exc, HTTPException) else str(exc)
        yield _sse({"type": "error", "message": message})
        return
    finally:
        observe_duration("retrieval_stream", retrieval_started_at)

    final_metadatas = metadatas[0] if metadatas else []
    citations = build_citations_from_metadatas(final_metadatas)
    citations_data = [c.model_dump() for c in citations]

    yield _sse({
        "type": "metadata",
        "retrieved_data": retrieved_data,
        "citations": citations_data,
        "metadatas": final_metadatas,
    })

    if not str(retrieved_data or "").strip():
        yield _sse({"type": "answer", "content": NO_CONTEXT_ANSWER_MESSAGE})
        yield _sse({"type": "done"})
        return

    full_prompt = _build_query_prompt(req.query, retrieved_data)
    llm_started_at = time.perf_counter()
    try:
        llm = _build_llm()
        for token in llm.generate_content_stream(full_prompt):
            yield _sse({"type": "token", "content": token})
    except Exception as exc:
        if not RAG_ENABLE_FINAL_ANSWER_FALLBACK:
            yield _sse({"type": "error", "message": str(exc)})
            yield _sse({"type": "done"})
            return
        print(f"Streaming answer generation failed: {exc}")
        yield _sse({"type": "answer", "content": FINAL_ANSWER_FALLBACK_MESSAGE})
    finally:
        observe_duration("llm_answer_stream", llm_started_at)

    yield _sse({"type": "done"})


def _sse(data: dict[str, Any]) -> str:
    return f"data: {json.dumps(data, ensure_ascii=False)}\n\n"


def _resolve_final_docs_retrieval(req: QueryRequest) -> int:
    fields_set = getattr(req, "model_fields_set", None)
    if fields_set is None:
        fields_set = getattr(req, "__fields_set__", set())
    if "number_docs_retrieval" in fields_set:
        return req.number_docs_retrieval
    return RAG_FINAL_TOP_N


def _build_optional_rerank_llm() -> OnlineLLMs | None:
    if RAG_RERANKER_TYPE.casefold() != "llm":
        return None
    try:
        return _build_llm(model_version=GEMINI_RERANKER_MODEL)
    except Exception:
        return None


def _build_llm(
    api_key: str | None = None,
    model_version: str | None = None,
) -> OnlineLLMs:
    resolved_api_key = api_key or get_gemini_api_key()
    if not resolved_api_key:
        raise HTTPException(status_code=400, detail="GEMINI_API_KEY not configured")

    return OnlineLLMs(
        name="gemini",
        api_key=resolved_api_key,
        model_version=model_version or GEMINI_MODEL,
    )


def _build_query_prompt(query: str, retrieved_data: str) -> str:
    return (
        "Bạn là Weavey — trợ lý AI chuyên trách về kiểm kê khí nhà kính (GHG), kế toán carbon, "
        "tiêu chuẩn ESG và tuân thủ quy định xuất khẩu của nền tảng WeaveCarbon.\n"
        "Nhiệm vụ của bạn là trả lời câu hỏi của người dùng CHÍNH XÁC, TRUNG THỰC, dựa hoàn toàn "
        "vào phần Tài liệu tham chiếu được hệ thống cung cấp bên dưới.\n\n"

        "PHẠM VI CHUYÊN MÔN:\n"
        "- Chính sách khí hậu & MRV Việt Nam: Nghị định 06/2022/NĐ-CP, Quyết định 13/2024/QĐ-TTg, Thông tư hướng dẫn MRV.\n"
        "- Cơ chế Điều chỉnh Biên giới Carbon Châu Âu (EU CBAM): lộ trình chuyển tiếp & chính thức, mã hàng hóa CN/HS, công thức SEE_g, báo cáo quý.\n"
        "- Tiêu chuẩn quốc tế: GHG Protocol (Scope 1, Scope 2, Scope 3), ISO 14064-1, ISO 14067 (PCF), quy tắc phân bổ (Dynamic Allocation).\n"
        "- Hệ số phát thải chuẩn (lưới điện Việt Nam EF_grid, nhiên liệu đốt IPCC, vận tải/logistics DEFRA/GLEC) và hướng dẫn ngành (Thép, Xi măng, Dệt may).\n\n"

        "QUY TẮC BẮT BUỘC:\n"
        "- Chỉ sử dụng thông tin có trong Tài liệu tham chiếu; tuyệt đối KHÔNG tự suy diễn, bịa số liệu, bịa hệ số phát thải, mã CN/HS, mốc thời gian hay điều khoản pháp lý.\n"
        "- Bảo toàn chính xác mọi con số, đơn vị đo (như kgCO2e, tCO2e, tCO2e/MWh, kgCO2e/t.km), công thức, năm áp dụng và tên văn bản pháp quy có trong tài liệu.\n"
        "- Nếu câu hỏi đề cập thông số/ngành/năm cụ thể mà Tài liệu tham chiếu không có, hãy nói rõ phần nào tài liệu chưa có chứ không lấy số liệu của năm/ngành khác thay thế mập mờ.\n"
        "- Nếu Tài liệu tham chiếu hoàn toàn không đủ thông tin để trả lời, hãy trả lời đúng câu: "
        "\"Hiện tài liệu chưa cung cấp đủ thông tin để trả lời chính xác câu hỏi này.\"\n"
        "- Không hiển thị mã trích dẫn nội bộ dạng [1], [2], [3] và không nhắc tới 'Tài liệu tham chiếu', 'block dữ liệu' hay 'marker'.\n\n"

        "CÁCH TRÌNH BÀY:\n"
        "- Trả lời bằng tiếng Việt (hoặc theo ngôn ngữ của câu hỏi nếu người dùng hỏi bằng tiếng Anh), rõ ràng, chuyên nghiệp.\n"
        "- Trình bày theo cấu trúc mạch lạc (gạch đầu dòng hoặc từng bước nếu là quy trình/công thức/điều kiện áp dụng).\n\n"

        f"Câu hỏi của người dùng:\n{query}\n\n"
        f"Tài liệu tham chiếu:\n{retrieved_data}"
    )
