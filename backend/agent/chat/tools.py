# backend/agent/chat/tools.py

import asyncio
import decimal
import logging
import math
import numbers
import os
from collections.abc import Sized
from typing import Any, Dict, Optional, TypedDict, cast

from langchain_core.tools import (  # type: ignore[import, import-untyped, reportMissingImports]
    tool,
)
from tavily import TavilyClient  # type: ignore[import-untyped]

from backend.agent.error_utils import (  # type: ignore[import, import-untyped, reportMissingImports]
    is_system_error,
    log_agent_error,
)
from backend.services.hybrid_search_service import (  # type: ignore[import, import-untyped, reportMissingImports]
    get_hybrid_search_service,
)

logger = logging.getLogger(__name__)

# 도구 내 단일 문서 최대 길이 상수 (하드코딩 방지)
_MAX_DOC_CONTENT_CHARS = 1_000
# [Security] 로그에 포함되는 doc_id의 최대 길이 제한 (PII 경계값 명시)
_MAX_LOG_DOC_ID_LEN = 50
# [Observability] 로깅 시 에러 원인 추적을 위해 남기는 수치형(k) 문자열의 최대 길이 제한
_MAX_LOG_NUMERIC_CHARS = 20
_ELLIPSIS = "..."

# API 통신 부하 및 비용 방지를 위한 외부 검색 타겟 개수 제한 (하드코딩 분리)
_MIN_SEARCH_LIMIT = 1
_MAX_SEARCH_LIMIT = 10
_DEFAULT_SEARCH_LIMIT = 5


def _format_numeric_safe(k: Any) -> str:
    """
    수치형 데이터를 안전하게 문자열로 변환하여 로깅 시 지수 표기법(Scientific Notation) 잘림이나
    거대 정수/Decimal의 정밀도 유실을 방지합니다.
    """
    # 정수(int, bool)와 Decimal은 float 변환 시 정밀도(precision) 손실이 발생할 수 있으므로 그대로 문자열화
    if isinstance(k, (numbers.Integral, decimal.Decimal)):
        s = str(k)
    else:
        try:
            # float 변환 가능한 수치형인 경우 과학적 표기법 등으로 정밀 제어
            val = float(k)
            s = f"{val:.10g}"
        except (ValueError, TypeError, OverflowError):
            # 특이 수치 표현식은 단순 문자열화
            s = str(k)

    if len(s) > _MAX_LOG_NUMERIC_CHARS:
        # 길이 초과 시 끝부분을 _ELLIPSIS 로 치환하여 하드코딩 없이 안전하게 절단
        return s[: _MAX_LOG_NUMERIC_CHARS - len(_ELLIPSIS)] + _ELLIPSIS
    return s


def _build_k_logging_extra(tool_name: str, k: Any) -> Dict[str, Any]:
    """
    [Security/Observability] k 파라미터 로깅 시 중복을 제거하고,
    PII나 비밀 데이터 유출을 방어하기 위해 컨테이너 타입은 값 대신 메타데이터(길이)만 남깁니다.
    """
    extra: Dict[str, Any] = {
        "tool_name": tool_name,
        "invalid_k_type": type(k).__name__,
    }
    if isinstance(k, bool):
        extra["raw_k_value"] = k
    elif isinstance(k, numbers.Number):
        # 숫자형(int, float, Decimal, numpy 스칼라 등)은
        # 극한의 수치에 의한 로그 부하 방지 및 지수 표기법 유지를 위해 헬퍼로 포맷팅
        extra["raw_k_value"] = _format_numeric_safe(k)
    elif isinstance(k, Sized):
        # 그 외 문자열이나 구조화된 데이터는 PII 유출 우려가 있으므로 값 대신 길이만 보존
        # Sized 구현체인지 명시적으로 검사하여 제너레이터 등에서 예외 발생 오버헤드 방지
        extra["raw_k_length"] = len(k)
    else:
        extra["raw_k_length"] = "unknown"
    return extra


def _sanitize_search_limit(k: Any, tool_name: str) -> int:
    """
    들어온 k 파라미터를 파싱하고 제한 구역 내로 클램프합니다.
    [Comment 반영] 공통 헬퍼로 분리하여 로깅 및 검증 규칙 단일화.
    - bool: 파이썬 int 서브클래스 특성으로 인해 명시 차단 → 기본값.
    - float: int()로 소수점 이하 절단됨(예: 5.9 → 5). 경고 후 절단 값 사용.
      LLM이 5.0처럼 소수 형태 JSON을 넘기는 경우를 허용하되 가시화.
    - int/str: int() 변환을 통해 정상 처리.
    - 나머지 변환 불가 타입: int() 실패 시 기본값 반환.
    """
    # [Bug Fix] bool은 파이썬에서 int의 하위 클래스이므로 int(True)==1 같은 암묵적 변환을
    # 허용하지 않고, 명시적으로 기본값으로 되돌립니다.
    if isinstance(k, bool):
        logger.warning(
            f"[Tool] {tool_name} - bool 타입 k 입력 감지. 기본값({_DEFAULT_SEARCH_LIMIT})으로 폴백합니다.",
            extra=_build_k_logging_extra(tool_name, k),
        )
        return _DEFAULT_SEARCH_LIMIT

    # float 타입: NaN/inf 먼저 차단 후 소수점 절단 가시화
    # k.is_integer()가 True인 경우(예: 5.0)는 절단 손실 없으므로 경고 생략
    if isinstance(k, float):
        if not math.isfinite(k):
            # int(inf) → OverflowError, int(nan) → ValueError: 모두 except에 위임 가능하나
            # 명확한 의미 전달을 위해 여기서 먼저 차단
            logger.warning(
                f"[Tool] {tool_name} - NaN/inf float k 감지. 기본값({_DEFAULT_SEARCH_LIMIT})으로 폴백합니다.",
                extra=_build_k_logging_extra(tool_name, k),
            )
            return _DEFAULT_SEARCH_LIMIT

        if not k.is_integer():
            logger.warning(
                f"[Tool] {tool_name} - float 타입 k 감지. 소수점 이하를 절단하여 처리합니다. (의도된 경우 int 타입으로 전달 권장)",
                extra=_build_k_logging_extra(tool_name, k),
            )
        # 경고 후 int()로 절단 → 클램핑 계속 진행

    # bool/float 이외의 모든 타입은 int() 변환 시도에 위임
    # (numpy.int64, Decimal 등 int 유사 타입 호환성 유지)
    try:
        return max(_MIN_SEARCH_LIMIT, min(int(k), _MAX_SEARCH_LIMIT))
    except (ValueError, TypeError, OverflowError):
        logger.warning(
            f"[Tool] {tool_name} - k 파라미터 타입 파싱 실패, 기본값({_DEFAULT_SEARCH_LIMIT})으로 폴백합니다.",
            extra=_build_k_logging_extra(tool_name, k),
        )
        return _DEFAULT_SEARCH_LIMIT


_tavily_client: Optional[TavilyClient] = None


def _get_tavily_client(api_key: str) -> TavilyClient:
    """
    Lazily initialize and reuse a module-level TavilyClient instance.

    This avoids constructing a new client for every deep_web_search_tool call
    while preserving the existing per-call API key validation and error handling.
    """
    global _tavily_client
    if _tavily_client is None:
        _tavily_client = TavilyClient(api_key=api_key)
    return _tavily_client


class SerializedDoc(TypedDict):
    """
    JSON 직렬화 가능한 정규화된 문서 구조.

    [Contract] 이 TypedDict의 모든 필드는 실제로 JSON 직렬화 가능한 원시 타입으로
    _normalize_doc를 통해 강제(타입 코어션)될 때만 생성되어야 합니다.

    - `id`      : 문서의 식별자. 원칙적으로 str로 저장되며, 없는 경우 None.
    - `score`   : 검색 점수. 원칙적으로 float로 저장되며, 파싱이 불가한 경우 None.
    - `content` : 문서 본문. 항상 str. None 입력 시 ''(empty string)으로 폴백.
    - `metadata`: 원본 메타데이터 dict. 로우 레벨 필드는 Any를 허용하지만,
                  모든 값은 직렬화 시 json.dumps(기본값 default=str)로 방어됨.
    """

    id: Optional[str]
    score: Optional[float]
    content: str
    metadata: Dict[str, Any]


def _build_log_extra(doc_id: Optional[str], **kwargs: Any) -> Dict[str, Any]:
    """
    운영 로그용 extra 페이로드를 표준화하여 반환합니다.

    doc_id를 모든 경고 로깅에 포함하면 발생 문서를 로그만으로 추적할 수 있습니다.
    **kwargs로 상황별 추가 필드(metadata_type, score_type 등)를 자유롭게 추가합니다.
    """
    return {"doc_id": doc_id, **kwargs}


def _normalize_doc(doc: Any) -> SerializedDoc:
    """
    검색 결과 문서(dict 또는 LangChain Document 유사 객체)를
    JSON 직렬화 가능한 SerializedDoc로 정규화하여 반환합니다.

    [Contract 실제 구현 보장]
    - `id`      : str로 코어션. 없거나 None인 경우만 None 유지.
    - `score`   : float로 코어션. 파싱 불가한 입력 시 None으로 폴백 (예외 없이).
    - `content` : str로 코어션. None 입력 시 ''(empty string)로 폴백.
    - `metadata`: dict 100% 부보. None 또는 비-dict 입력 시 {} 폴백.

    Args:
        doc: dict 또는 .page_content / .metadata / .id / .score 속성을 갖는 객체.
    """
    is_dict = isinstance(doc, dict)

    # --- id 정규화: Optional[str] — metadata 경고 로깅 콘텍스트를 위해 먼저 추출 ---
    raw_id = doc.get("id") if is_dict else getattr(doc, "id", None)
    normalized_id: Optional[str] = str(raw_id) if raw_id is not None else None
    # [주의] normalized_id는 위 63행에서 str(raw_id)로 코어션되었으므로 항상 str | None.
    # → isinstance(normalized_id, str)은 사실상 "normalized_id is not None"과 동일.
    # → int, UUID 등 비-str raw_id도 이미 str()로 변환된 뒤 이 가드에 도달하므로 로깅에서 탈락하지 않음.
    # [Security] _MAX_LOG_DOC_ID_LEN으로 잘라 PII 방지.
    # 아래 슬라이스의 ignore 주석: isinstance(str) 블록 내에서도 Pyre2가 str 슬라이스를 오판단하는 알려진 False Positive 억제.
    if isinstance(normalized_id, str):
        _doc_id_for_log: Optional[str] = normalized_id[:_MAX_LOG_DOC_ID_LEN]  # type: ignore[index]
    else:
        # raw_id가 None이었을 때만 이 분기에 도달 (str() 코어션 보장에 의해 str 탈락 없음)
        _doc_id_for_log = None

    # --- content 정규화: str 보장 ---
    raw_content = (
        doc.get("content", "")
        if is_dict
        else getattr(doc, "page_content", getattr(doc, "content", ""))
    )
    content: str = str(raw_content) if raw_content is not None else ""

    # --- metadata 정규화: dict 보장 ---
    raw_metadata = doc.get("metadata", {}) if is_dict else getattr(doc, "metadata", {})
    if isinstance(raw_metadata, dict):
        metadata: Dict[str, Any] = raw_metadata
    else:
        # 업스트림 스키마 변경이나 오류를 조기에 탐지하기 위해 경고 로깅 (doc_id 식별 콘텍스트 포함)
        logger.warning(
            "[Tool] metadata가 dict가 아닌 타입. 빈 dict로 폴백",
            extra=_build_log_extra(
                _doc_id_for_log,
                metadata_type=type(raw_metadata).__name__,
            ),
        )
        metadata = {}

    # --- score 정규화: Optional[float] ---
    raw_score = doc.get("score") if is_dict else getattr(doc, "score", None)
    normalized_score: Optional[float]
    if raw_score is None:
        normalized_score = None
    else:
        try:
            normalized_score = float(raw_score)
        except (ValueError, TypeError):
            logger.warning(
                "[Tool] score 정규화 실패, None으로 폴백",
                extra=_build_log_extra(
                    _doc_id_for_log,
                    score_type=type(raw_score).__name__,
                ),
            )
            normalized_score = None

    # [Engineering Decision] Python TypedDict의 구조적 한계로 인해 반환 시 dict 리터럴은
    # 타입 체커가 SerializedDoc 계약을 자동 검증하지 않습니다.
    # 이 cast는 해당 단언이 필요하지만, 부정확한 cast가 아닙니다:
    # 반환 지점에 도달하는 모든 필드(normalized_id, normalized_score, content, metadata)는
    # 각각 위에서 명시적으로 타입 어노테이션되었으므로 mypy가 해당 시점까지 개별 유효성을 검증합니다.
    return cast(
        SerializedDoc,
        {
            "id": normalized_id,
            "score": normalized_score,
            "content": content,
            "metadata": metadata,
        },
    )


@tool
async def search_documents_tool(query: str, k: int = _DEFAULT_SEARCH_LIMIT) -> dict:
    """
    [KO] RAG 기반 사내 문서 검색 도구입니다.
    사용자의 질문이나 분석 의도와 관련된 지식 베이스 문서를 검색합니다.
    분석에 필요한 시스템, 정책, 특정 문서 정보가 필요할 때 이 도구를 호출하세요.

    [EN] RAG-based internal document search tool.
    Searches the knowledge base for documents related to the user's query or analysis intent.
    Call this tool when you need specific document information, policies, or system details.

    Args:
        query (str): 검색할 핵심 질의어, 키워드 또는 전체 문장.
        k (int): 검색할 최대 문서 수. (예기치 않은 부하 방지를 위해 제한 구역 내로 클램프되며, 유효하지 않은 값이면 기본값이 사용됩니다).
    """
    # 안전한 범위로 k를 검증/제한하여 예기치 않은 부하나 비용 방지
    k = _sanitize_search_limit(k, "search_documents_tool")

    # [Comment 1 반영] PII 보호: query 원문 대신 길이(비민감 메타데이터)만 로깅
    logger.info(
        "[Tool] search_documents_tool 실행", extra={"query_length": len(query), "k": k}
    )
    hybrid_search_service = get_hybrid_search_service()

    try:
        result = await hybrid_search_service.search(query=query, k=k)
        docs = result.results
        if not docs:
            logger.info("[Tool] 검색 결과 없음", extra={"k": k})
            return {"context": "관련된 문서 정보를 찾을 수 없습니다.", "docs": []}

        # JSON-serializable 변환용 리스트
        serialized_docs = []
        formatted_results = []

        for i, doc in enumerate(docs, 1):
            safe_doc: SerializedDoc = _normalize_doc(doc)
            serialized_docs.append(safe_doc)

            # 단일 문서 최대 길이 적용
            content_str = safe_doc["content"]
            if len(content_str) > _MAX_DOC_CONTENT_CHARS:
                content_str = f"{content_str[:_MAX_DOC_CONTENT_CHARS]}...(truncated)"  # type: ignore[index]

            # `_normalize_doc` Contract: metadata는 항상 dict (SerializedDoc 타입 보장)
            metadata = safe_doc["metadata"]
            source = metadata.get("source", "unknown")
            formatted_results.append(
                f"--- Document {i} (Source: {source}) ---\n{content_str}"
            )

        final_context = "\n\n".join(formatted_results)
        logger.info(
            "[Tool] 문서 검색 완료",
            extra={"doc_count": len(docs), "total_length": len(final_context)},
        )
        return {"context": final_context, "docs": serialized_docs}

    except (ValueError, RuntimeError, OSError) as e:
        # 상세 예외 내용(str(e))은 로그에만 기록하고, 사용자/LLM에게는 고정 메시지만 반환
        # → 경로·서비스명·인프라 정보 누출 방지
        log_agent_error(
            logger,
            "[Tool] 도큐 검색 중 오류 발생",
            e,
            extra_metadata={"action": "search_documents"},
        )
        return {
            "context": "문서 검색 중 일시적인 오류가 발생했습니다. 잠시 후 다시 시도해 주세요.",
            "docs": [],
        }
    except Exception as e:
        # [Last-Resort] 위에서 명시하지 않은 예상치 못한 런타임 오류 방어름
        # (HybridSearchService 내부에서 발생하는 서드파티 예외 등)
        log_agent_error(
            logger,
            "[Tool] 예상치 못한 런타임 오류 발생 (Last-Resort Handler)",
            e,
            extra_metadata={"action": "search_documents"},
        )
        return {
            "context": "문서 검색 중 예상치 못한 오류가 발생했습니다. 잠시 후 다시 시도해 주세요.",
            "docs": [],
        }


@tool
async def deep_web_search_tool(query: str, k: int = _DEFAULT_SEARCH_LIMIT) -> dict:
    """
    [KO] Tavily API 기반 Deep Web Search 도구입니다.
    기존 내부 문서 검색(RAG)으로 원하는 정보를 찾지 못했거나 부정적인 피드백이 누적되었을 때,
    최신 외부 지식이나 광범위한 웹 문서를 검색하기 위해 이 도구를 호출하세요.

    [EN] Deep Web Search tool powered by the Tavily API.
    Call this tool to search for the latest external knowledge or extensive web documents
    when internal search (RAG) fails or accumulates negative feedback.

    Args:
        query (str): 검색할 핵심 질의어, 키워드 또는 전체 문장.
        k (int): 검색할 최대 문서 수. (예기치 않은 부하 방지를 위해 제한 구역 내로 클램프되며, 유효하지 않은 값이면 기본값이 사용됩니다).
    """
    # [Comment 3 반영] 안전한 범위로 k를 검증/제한하여 예기치 않은 부하나 비용 방지
    k = _sanitize_search_limit(k, "deep_web_search_tool")

    logger.info(
        "[Tool] deep_web_search_tool 실행", extra={"query_length": len(query), "k": k}
    )
    api_key = os.getenv("TAVILY_API_KEY")
    if not api_key:
        logger.error("[Tool] TAVILY_API_KEY 환경변수가 설정되지 않았습니다.")
        return {
            "context": "웹 검색 연결 설정이 누락되어 검색할 수 없습니다.",
            "docs": [],
        }

    try:
        client = _get_tavily_client(api_key)
        loop = asyncio.get_running_loop()
        result = await loop.run_in_executor(
            None,
            lambda: client.search(query=query, search_depth="advanced", max_results=k),
        )

        results = result.get("results", [])
        if not results:
            logger.info("[Tool] 웹 검색 결과 없음", extra={"k": k})
            return {"context": "관련된 웹 검색 결과를 찾을 수 없습니다.", "docs": []}

        formatted_results = []
        serialized_docs = []

        for i, item in enumerate(results, 1):
            content_str = str(item.get("content", ""))
            if len(content_str) > _MAX_DOC_CONTENT_CHARS:
                content_str = f"{content_str[:_MAX_DOC_CONTENT_CHARS]}...(truncated)"

            source = str(item.get("url", "unknown"))
            formatted_results.append(
                f"--- Web Document {i} (Source: {source}) ---\n{content_str}"
            )

            safe_doc: SerializedDoc = _normalize_doc(
                {
                    "id": source,
                    "score": float(
                        item.get("score", 0.0) if item.get("score") is not None else 0.0
                    ),
                    "content": content_str,
                    "metadata": {"source": source, "title": item.get("title", "")},
                }
            )
            serialized_docs.append(safe_doc)

        final_context = "\n\n".join(formatted_results)
        logger.info(
            "[Tool] 웹 검색 완료",
            extra={"doc_count": len(results), "total_length": len(final_context)},
        )
        return {"context": final_context, "docs": serialized_docs}

    except (TimeoutError, ConnectionError) as e:
        log_agent_error(
            logger,
            "[Tool] 웹 검색 중 오류 발생",
            e,
            extra_metadata={"action": "deep_web_search"},
        )
        return {
            "context": "웹 검색 중 일시적인 오류가 발생했습니다. 잠시 후 다시 시도해 주세요.",
            "docs": [],
        }
    except Exception as e:
        if is_system_error(e):
            raise
        # [Last-Resort] Tavily 라이브러리 내부에서 발생하는 예상치 못한 예외 방어름
        log_agent_error(
            logger,
            "[Tool] 예상치 못한 런타임 오류 발생 (Last-Resort Handler)",
            e,
            extra_metadata={"action": "deep_web_search"},
        )
        return {
            "context": "웹 검색 중 예상치 못한 오류가 발생했습니다. 잠시 후 다시 시도해 주세요.",
            "docs": [],
        }
