# backend/agent/chat/nodes.py

import logging
import numbers
import re
from collections.abc import Mapping, Sequence
from itertools import islice
from typing import Any, Dict, List, Literal, Optional, TypedDict, cast

from langchain_core.messages import (  # type: ignore[import, import-untyped, reportMissingImports]
    AIMessage,
    BaseMessage,
    SystemMessage,
)

from backend.agent.chat.state import (
    AgentState,  # type: ignore[import, import-untyped, reportMissingImports]
)
from backend.agent.chat.tools import (  # type: ignore[import, import-untyped, reportMissingImports]
    deep_web_search_tool,
    search_documents_tool,
)
from backend.agent.error_utils import (  # type: ignore[import, import-untyped, reportMissingImports]
    is_system_error,
    log_agent_error,
)
from backend.api.models.shared import (
    RATING_DOWN,  # type: ignore[import, import-untyped, reportMissingImports]
)
from backend.services.chat_service import (
    get_chat_service,  # type: ignore[import, import-untyped, reportMissingImports]
)

logger = logging.getLogger(__name__)

# ─────────────────────────────────────────────────────────────────────────────
# 모듈 상수 (하드코딩 완전 배제)
# ─────────────────────────────────────────────────────────────────────────────
_SIMPLE_KOREAN_GREETINGS = ["안녕", "반가워", "누구야"]
_KOREAN_SUFFIXES = ["", "하세요", "하십니까", "해", "해요", "요", "히", "하신가요"]
_SIMPLE_LATIN_GREETINGS = ["hello", "hi"]
_MAX_GREETING_LENGTH = 15

# [Engineering Decision] 검색 결과 총합 토큰 예산 보호 (LLM 컨텍스트 윈도우 안전 범위 유지)
# 명시적 int 타입 어노테이션 적용 → Pyre2가 Literal[8000]이아닌 int로 추론하도록 일치
_MAX_SEARCH_CONTEXT_CHARS: int = 8_000
# 긴 문자열 절단(Truncation) 시 끝에 붙이는 접미사 — 모듈 레벨 상수로 공유
_TRUNCATION_SUFFIX: str = "...(truncated)"

# Fallback Routing 관련 임계치 및 윈도우 사이즈
FALLBACK_WINDOW_SIZE: int = 3
FALLBACK_THRESHOLD: int = 2

# source_documents 정규화 시 비-dict 요소 필터링 로그 임계치. 0 = 모든 skip 로깅(Safe Default); N>0 이면 N개 초과 시에만 로그를 남긴다.
_NORMALIZE_SKIP_LOG_MIN_COUNT: int = 0

# 구성 오류 방지를 위한 불변 조건(Invariant): threshold는 window size를 초과할 수 없음
if FALLBACK_THRESHOLD > FALLBACK_WINDOW_SIZE:
    raise ValueError(
        f"Invalid fallback configuration: FALLBACK_THRESHOLD ({FALLBACK_THRESHOLD}) "
        f"must be <= FALLBACK_WINDOW_SIZE ({FALLBACK_WINDOW_SIZE})"
    )

# 라우트 타겟 식별자 식별자(Route Target Identifiers) - 오타 방지 및 단일 진실 공급원
FallbackRoute = Literal["fallback_search", "standard_rag"]
ROUTE_FALLBACK_SEARCH: FallbackRoute = "fallback_search"
ROUTE_STANDARD_RAG: FallbackRoute = "standard_rag"

# 모듈 로드 시 한글 인사말 조합 생성 (O(1) 탐색, 합성어 오탐 차단)
_KOREAN_GREETING_FORMS = {
    base + suffix for base in _SIMPLE_KOREAN_GREETINGS for suffix in _KOREAN_SUFFIXES
}
_LATIN_GREETING_SET = set(_SIMPLE_LATIN_GREETINGS)

# [Engineering Decision] 에러 메시지 로깅 시 PII 보호를 위한 설정
_MAX_ERROR_MSG_CHARS: int = 200
_E164_MAX_DIGITS: int = 15  # 국제 전화번호 표준 최대 자릿수

# [Engineering Decision] 고빈도 로깅 경로의 성능 최적화를 위한 정규식 프리컴파일
_EMAIL_PATTERN = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")

# [Engineering Decision] PII 마스킹 정규식 정책 및 VERBOSE 구조화
# - 의도적 제외: 6자리 이하의 단순 숫자 시퀀스(ID, 순번 등)는 마스킹하지 않음.
# - 의도적 제외: E.164 표준(\`_E164_MAX_DIGITS\`자)을 초과하는 \`_E164_MAX_DIGITS + 1\`자리 이상의 연속 숫자는 엄격히 제외.


def _build_e164_exclusion_lookahead(max_digits: int) -> str:
    """
    데이터 ID, 타임스탬프 등 전화번호 표준(E.164)을 초과하는
    긴 숫자 시퀀스를 제외하기 위한 부정 룩어헤드 패턴을 생성합니다.

    Args:
        max_digits: 허용되는 최대 숫자 자릿수. (정수 계열 타입)

    Raises:
        TypeError: max_digits가 정수 계열(numbers.Integral)이 아니거나 불리언(bool)일 때 발생.
        ValueError: max_digits가 0 이하일 때 발생.
    """
    # [Engineering Decision] bool을 정수형에서 명시적으로 먼저 걸러내어 타입 의미론적 명확성 확보 (numbers.Integral 호환)
    if isinstance(max_digits, bool) or not isinstance(max_digits, numbers.Integral):
        raise TypeError(
            f"max_digits must be an integral type (excluding bool), but got {type(max_digits).__name__}: {max_digits}"
        )

    if max_digits <= 0:
        raise ValueError(
            f"max_digits must be a positive integer, but got: {max_digits}"
        )
    return rf"""
    (?!                                         # [Negative Lookahead]
        (?:\D?\d){{{max_digits + 1},}}            # (구분자?\d) 패턴이 상한({max_digits}+1) 이상 반복 검사
        (?!\d)                                  # 독립된 긴 시퀀스인 경우 매칭 거부
    )
    """


# [Negative Lookahead 패턴]
_E164_EXCLUSION_LOOKAHEAD = _build_e164_exclusion_lookahead(_E164_MAX_DIGITS)

_PHONE_PATTERN = re.compile(
    rf"""
    (?<!\d)                                     # 앞에 숫자가 없어야 함
    (?:{_E164_EXCLUSION_LOOKAHEAD})              # [Explicit Boundary] _E164_MAX_DIGITS 초과 시퀀스 차단 블록
    (?:\+?\d{{1,3}}[- .]?)?                     # 선택적인 국가 코드 (+82 등)
    \(?0?\d{{1,4}}\)?                           # 지역번호 또는 서비스 번호 (010, 02 등)
    [- .]?\d{{3,5}}                             # 중간 마디 (국제 규격 대응을 위해 5자리까지 허용)
    [- .]?\d{{4}}                               # 끝 마디
    (?!\d)                                      # 뒤에 숫자가 없어야 함
    """,
    re.VERBOSE,
)
_TOKEN_PATTERN = re.compile(r"\b[0-9A-Za-z]{32,}\b")


# ─────────────────────────────────────────────────────────────────────────────
# 타입 정의 및 공통 헬퍼
# ─────────────────────────────────────────────────────────────────────────────


class PlannerResult(TypedDict):
    """Planner 노드의 실행 결과를 명시하고 가독성을 높이기 위한 TypedDict"""

    search_context: str
    planner_failed: bool
    planner_error_message: str
    source_documents: list[dict]


def _ensure_str(val: Any) -> str:
    """
    런타임 타입 누수를 방지하기 위한 강제 문자열 변환 헬퍼 (IDE 정적 분석 경고 우회)
    정적 타입 체커가 이미 str로 인식하더라도, 런타임에 딕셔너리에서 예기치 않은 타입이
    조회될 가능성을 차단합니다.
    """
    return val if isinstance(val, str) else str(val)


def _normalize_source_docs(raw: Any) -> List[dict]:
    """
    PlannerResult의 source_documents 필드를 안전하게 정규화하는 헬퍼.

    제외 타입 (명시적 가드):
    - str: 문자 이터러블로 오인될 수 있으므로 제외.
    - bytes / bytearray: 바이너리 데이터는 문서 목록으로 취급할 수 없으므로 제외.

    허용 타입 (Sequence 하위집합 필터링):
    - list, tuple 등 일반적인 Sequence이면 dict 요소만 필터링하여 list로 반환.
    - dict가 아닌 요소는 개별 코어로 걷러내며, skipped 개수가 _NORMALIZE_SKIP_LOG_MIN_COUNT를
      완전히 안넘으면 로그를 발생하지 않아 고빈도 환경의 로그 노이즈를 억제.

    그 외 모든 타입(None 등)은 빈 리스트로 정규화하여 하위 로직의 크래시를 방지합니다.
    """
    # [Explicit Exclusion] str/bytes/bytearray는 Sequence이지만 문서 목록으로 취급할 수 없음
    if isinstance(raw, (str, bytes, bytearray)):
        logger.debug(
            "[Normalize] source_documents가 문서 컨테이너가 아니어서 빈 리스트로 정규화됩니다.",
            extra={"actual_type": type(raw).__name__},
        )
        return []

    if isinstance(raw, Sequence):
        valid_docs = [item for item in raw if isinstance(item, dict)]
        skipped = len(raw) - len(valid_docs)
        # [Engineering Decision] _NORMALIZE_SKIP_LOG_MIN_COUNT 초과 시에만 로그 남겨 고빈도 호출 환경에서의 노이즈 억제
        if skipped > _NORMALIZE_SKIP_LOG_MIN_COUNT:
            logger.debug(
                "[Normalize] source_documents 내 dict가 아닌 요소를 제거했습니다.",
                extra={"skipped_count": skipped, "total_count": len(raw)},
            )
        return valid_docs

    logger.debug(
        "[Normalize] source_documents가 Sequence 타입이 아니어서 빈 리스트로 정규화됩니다.",
        extra={"actual_type": type(raw).__name__},
    )
    return []


def _is_simple_greeting(cleaned_query: str) -> bool:
    """
    공백 기준으로 토큰화하여 단순 인사말인지 판별하는 헬퍼 함수.
    토큰 비교를 통해 경계 매칭을 완벽하게 구현하고 합성어 오탐을 방지합니다.
    """
    if len(cleaned_query) >= _MAX_GREETING_LENGTH:
        return False
    cleaned_query = cleaned_query.lower()
    if tokens := cleaned_query.split():
        return any(
            token in _KOREAN_GREETING_FORMS or token in _LATIN_GREETING_SET
            for token in tokens
        )
    return False


def _truncate_context(raw_context: str) -> str:
    """
    search_context가 LLM 토큰 예산을 초과하지 않도록 최대 길이로 잘라내는 헬퍼.
    """
    if len(raw_context) <= _MAX_SEARCH_CONTEXT_CHARS:
        return raw_context
    logger.warning(
        "[Context] search_context가 최대 길이를 초과하여 잘렸습니다.",
        extra={
            "max_chars": _MAX_SEARCH_CONTEXT_CHARS,
            "original_len": len(raw_context),
        },
    )
    # [Pyre2 Workaround] [:N] 슬라이스 대신 itertools.islice 사용.
    # Pyre2가 [:N]을 slice[int,int,int]로 고정 추론해 str/__getitem__ 시그니처와 불일치하는 버그 우회.
    # 런타임 동작은 [:_MAX_SEARCH_CONTEXT_CHARS]와 100% 동일.
    head = "".join(islice(raw_context, _MAX_SEARCH_CONTEXT_CHARS))
    return f"{head}...(검색 결과가 길어 자동 잘림)"


def _sanitize_pii_in_text(text: str) -> str:
    """
    텍스트 내의 이메일, 전화번호, 인증 토큰 등 민감 정보(PII)를 탐지하여 마스킹합니다.
    """
    # 1. 이메일 주소 마스킹
    sanitized = _EMAIL_PATTERN.sub("[REDACTED_EMAIL]", text)

    # 2. 한국/국제 전화번호 마스킹 (프리컴파일 패턴 사용)
    sanitized = _PHONE_PATTERN.sub("[REDACTED_PHONE]", sanitized)

    # 3. 토큰/해시 마스킹 (32자 이상)
    sanitized = _TOKEN_PATTERN.sub("[REDACTED_TOKEN]", sanitized)

    return sanitized


def _safe_truncate_error_msg(
    e: Exception, max_chars: int = _MAX_ERROR_MSG_CHARS
) -> str:
    """
    [KO] 하위 호환성을 위해 유지되는 내부 래퍼.
    신규 코드는 backend.agent.error_utils.sanitize_error_msg 를 직접 사용하세요.

    [EN] Internal wrapper kept for backward compatibility.
    New code should use backend.agent.error_utils.sanitize_error_msg directly.
    """
    from backend.agent.error_utils import sanitize_error_msg

    return sanitize_error_msg(e, max_chars)


async def _process_single_tool_call(
    tool_call: Any,
    search_tool: Any,
    expected_tool_name: str,
    ctx_parts: List[str],
    source_documents: List[dict],
) -> None:
    """단일 도구 호출을 처리하고 결과를 컨텍스트 및 소스 문서 목록에 추가하는 헬퍼 함수."""
    if not isinstance(tool_call, Mapping):
        logger.warning(
            "[Tool Dispatch] tool_call이 Mapping 타입이 아니므로 무시합니다.",
            extra={
                "tool_call_type": type(tool_call).__name__,
                "tool_call_repr": repr(tool_call)[
                    :80
                ],  # 추적을 위한 제한적 식별자 (최대 80자)
            },
        )
        return

    tool_name = tool_call.get("name")
    raw_args = tool_call.get("args")

    if raw_args is None:
        logger.debug(
            "[Tool Dispatch] 전달된 args가 없어 빈 dict로 초기화합니다.",
            extra={"tool_name": tool_name},
        )
        tool_args = {}
    elif not isinstance(raw_args, dict):
        logger.warning(
            "[Tool Dispatch] 예상치 못한 args 타입 무시",
            extra={
                "tool_name": tool_name,
                "args_type": type(raw_args).__name__,
            },
        )
        return
    else:
        tool_args = raw_args

    if tool_name != expected_tool_name:
        logger.debug(
            "[Tool Dispatch] 미지원 도구 요청 무시",
            extra={"tool_name": tool_name},
        )
        return

    query_arg = str(tool_args.get("query", ""))
    logger.info(
        f"[Planner] -> {expected_tool_name} 호출",
        extra={"query_length": len(query_arg)},
    )

    tool_res_raw = await search_tool.ainvoke(tool_args)

    if isinstance(tool_res_raw, dict):
        tool_res = str(tool_res_raw.get("context", ""))
        docs_chunk = tool_res_raw.get("docs", [])
        if isinstance(docs_chunk, list):
            source_documents.extend(docs_chunk)
    else:
        tool_res = str(tool_res_raw)

    ctx_parts.append(f"\n[검색 결과 (쿼리 길이: {len(query_arg)}자)]\n{tool_res}\n")


async def _run_search_agent(
    plan_messages: List[BaseMessage],
    base_context: str,
    search_tool: Any,
    expected_tool_name: str,
) -> PlannerResult:
    """
    LLM에 도구 호출 권한을 부여하고, 도구를 실행하여 search_context를 반환하는 오케스트레이션 헬퍼.
    """
    ctx_parts: List[str] = [base_context] if base_context else []
    planner_failed = False
    planner_error_message = ""
    source_documents: List[dict] = []

    llm_with_tools: Any = None
    try:
        # 서비스 조회 및 LLM 초기화(_get_llm에서 API 키 누락 시 ValueError 발생 가능)는
        # 응답 파싱/검증 오류와 구분하여 설정/초기화 오류로 별도 처리합니다.
        chat_svc = get_chat_service()
        llm = chat_svc._get_llm(streaming=False)
        llm_with_tools = llm.bind_tools([search_tool])
    except (ValueError, TypeError) as e:
        log_agent_error(
            logger,
            "[Planner] LLM 설정/초기화 오류 발생",
            e,
            extra_metadata={"action": "planner_llm_setup"},
        )
        planner_failed = True
        planner_error_message = (
            "LLM 설정 오류로 인해 Planner 실행에 실패했습니다. 기본 응답을 시도합니다."
        )
    except Exception as e:
        if is_system_error(e):
            raise
        log_agent_error(
            logger,
            "[Planner] LLM 서비스 초기화 중 예상치 못한 오류 발생",
            e,
            extra_metadata={"action": "planner_llm_setup"},
        )
        planner_failed = True
        planner_error_message = "AI 서비스 초기화 오류로 인해 Planner 실행에 실패했습니다. 기본 응답을 시도합니다."

    if not planner_failed and llm_with_tools is not None:
        try:
            response = await llm_with_tools.ainvoke(plan_messages)
            typed_response = cast(AIMessage, response)

            if hasattr(typed_response, "tool_calls") and typed_response.tool_calls:
                logger.info(
                    "[Planner] LLM이 도구 호출을 결정했습니다.",
                    extra={"tool_call_count": len(typed_response.tool_calls)},
                )
                for tool_call in typed_response.tool_calls:
                    await _process_single_tool_call(
                        tool_call,
                        search_tool,
                        expected_tool_name,
                        ctx_parts,
                        source_documents,
                    )
            else:
                logger.info(
                    "[Planner] LLM이 도구 없이 자체 판단 가능으로 결론내렸습니다."
                )
        except (TimeoutError, ConnectionError) as e:
            log_agent_error(logger, "[Planner] LLM 네트워크/타임아웃 에러 발생", e)
            planner_failed = True
            planner_error_message = "네트워크/통신 오류로 인해 Planner 실행에 실패했습니다. 기본 응답을 시도합니다."
        except (ValueError, TypeError) as e:
            log_agent_error(logger, "[Planner] LLM 응답 파싱/검증 에러 발생", e)
            planner_failed = True
            planner_error_message = (
                "파싱 오류로 인해 Planner 실행에 실패했습니다. 기본 응답을 시도합니다."
            )
        except Exception as e:
            if is_system_error(e):
                raise
            # [Last-Resort] 위에서 명시적으로 설정한 예외 이외의 예상치 못한 런타임 오류 방어
            # (LangChain 프로바이더 전용 예외 등)
            # 에이전트가 크래시되지 않고 우아하게 성능 저하(Graceful Degradation)하도록 보장
            log_agent_error(
                logger,
                "[Planner] 예상치 못한 런타임 오류 발생 (Last-Resort Handler)",
                e,
                extra_metadata={"action": "planner_llm_invoke"},
            )
            planner_failed = True
            planner_error_message = "예상치 못한 오류로 인해 Planner 실행에 실패했습니다. 기본 응답을 시도합니다."

    raw_context = _truncate_context("".join(ctx_parts).strip())
    return {
        "search_context": raw_context,
        "planner_failed": planner_failed,
        "planner_error_message": planner_error_message,
        "source_documents": source_documents,
    }


def _build_responder_system_message(
    user_context_msg: str,
    context: str,
) -> SystemMessage:
    """
    Responder용 시스템 프롬프트를 조립하는 헬퍼.
    """
    context_block = f"\n\nContext:\n{context}" if context else ""

    system_template = f"""{user_context_msg}

Answer the user's question clearly and accurately, summarizing the information logically.
If you are provided with context below, use ONLY the provided context to answer.
When utilizing the context, pay special attention to the graph connections and the 'relationships between notes'.
Ensure your response synthesizes these relationships to provide a comprehensive explanation rather than just listing fragmented information.
If the given context does not contain the answer, politely state that you cannot find the answer in the provided internal documents, and then answer cautiously based on your general knowledge.
Do not mention the words "context" or "provided text" explicitly to the user.
If you used any document from the context, YOU MUST use inline citations in the format [1], [2] at the end of the sentence.{context_block}
"""
    return SystemMessage(content=system_template)


# ─────────────────────────────────────────────────────────────────────────────
# 노드 & 엣지 (Thin Orchestrators)
# ─────────────────────────────────────────────────────────────────────────────


def should_fallback(state: AgentState) -> FallbackRoute:
    """
    [KO] 피드백 기반 Fallback 분기 라우터:
    엄격한 시간적 윈도우(최근 FALLBACK_WINDOW_SIZE 회 세션) 내에서
    'down'이 기준치(FALLBACK_THRESHOLD) 이상이면 fallback_search, 아니면 standard_rag 반환.

    [EN] Feedback-based Fallback Branch Router:
    Within a strict temporal window (recent FALLBACK_WINDOW_SIZE sessions),
    if 'down' feedback exceeds the FALLBACK_THRESHOLD, returns fallback_search; otherwise standard_rag.
    """
    feedback_history = state.get("feedback_history", [])

    # 윈도우 왜곡(Window Distortion) 방지 및 메모리 할당 최적화
    # 전체를 검증 후 자르는 것이 아니라, 최신 N개를 먼저 확보한 뒤 내부에서 타입 가드를 수행합니다.
    recent_feedbacks = (
        feedback_history[-FALLBACK_WINDOW_SIZE:] if feedback_history else []
    )

    negative_count = sum(
        isinstance(f, dict) and f.get("rating") == RATING_DOWN for f in recent_feedbacks
    )

    if negative_count >= FALLBACK_THRESHOLD:
        logger.warning(
            "Fallback routing triggered",
            extra={
                "obs": True,
                "reason": "negative_feedback_threshold_exceeded",
                "window_size": FALLBACK_WINDOW_SIZE,
                "threshold": FALLBACK_THRESHOLD,
                "route": ROUTE_FALLBACK_SEARCH,
                "negative_count": negative_count,
            },
        )
        return ROUTE_FALLBACK_SEARCH

    return ROUTE_STANDARD_RAG


def router_edge(
    state: AgentState,
) -> Literal["standard_rag", "fallback_search", "responder"]:
    """
    [KO] 조건부 엣지(Conditional Edge):
    가장 마지막 Human 메시지의 의도를 파악하여
    단순 인사말인 경우 responder로 직행하고, 그렇지 않은 경우
    과거 피드백 기록에 따라 standard_rag 또는 fallback_search를 결정합니다.

    [EN] Conditional Edge:
    Analyzes the intent of the latest Human message.
    If it's a simple greeting, routes directly to responder. Otherwise,
    determines whether to route to standard_rag or fallback_search based on past feedback.
    """
    messages = state.get("messages", [])
    if not messages:
        logger.debug("[Router] 메시지가 없어 responder로 라우팅")
        return "responder"

    user_query = next(
        (
            str(msg.content)
            for msg in reversed(messages)
            if getattr(msg, "type", None) == "human" and hasattr(msg, "content")
        ),
        "",
    )

    if not user_query:
        logger.debug("[Router] 사용자 메시지를 찾을 수 없어 responder로 라우팅")
        return "responder"

    user_query_str = user_query.strip().lower()
    cleaned_query = re.sub(r"[^\w가-힣\s]", " ", user_query_str)
    cleaned_query = re.sub(r"\s+", " ", cleaned_query).strip()
    is_simple_greeting = _is_simple_greeting(cleaned_query)

    router_log_extra: Dict[str, Any] = {
        "cleaned_query_length": len(cleaned_query),
        "max_greeting_length": _MAX_GREETING_LENGTH,
    }

    if is_simple_greeting:
        router_log_extra["target"] = "responder"
        logger.info("[Router] 단순 대화 감지 -> responder", extra=router_log_extra)
        return "responder"

    route = should_fallback(state)
    router_log_extra["target"] = route
    logger.info(
        f"[Router] 검색/추론 도구 필요 판단 -> {route} 분기로 전달",
        extra=router_log_extra,
    )
    return route


_USE_STATE_CONTEXT = object()


def _resolve_base_context(state: AgentState, override: Any) -> str:
    """
    base_context_override 파라미터의 센티널 확인, None 폴백 및 타입 검증을 수행하는 헬퍼 함수입니다.
    """
    if override is _USE_STATE_CONTEXT:
        return _ensure_str(state.get("search_context", "") or "")

    if override is None:
        return ""

    # [Security/Performance] 복잡한 타입이나 거대한 객체가 그대로 문자열화되어
    # 컨텍스트를 과도하게 차지(Bloat)하거나 PII가 유출되는 것을 제한.
    context_str = str(override)
    if len(context_str) > _MAX_SEARCH_CONTEXT_CHARS:
        # max(0, ...) 로 safe_slice_len이 음수가 되는 엣지케이스 방지
        safe_slice_len = max(0, _MAX_SEARCH_CONTEXT_CHARS - len(_TRUNCATION_SUFFIX))
        truncated_length = safe_slice_len + len(_TRUNCATION_SUFFIX)
        logger.warning(
            "[Router] _resolve_base_context: 강제 변환된 문자열이 너무 길어 잘림 처리됩니다.",
            extra={
                "original_length": len(context_str),
                "limit": _MAX_SEARCH_CONTEXT_CHARS,
                "truncated_length": truncated_length,
            },
        )
        context_str = context_str[:safe_slice_len] + _TRUNCATION_SUFFIX

    return context_str


def _orchestrate_search_flow(
    state: AgentState,
    system_prompt: str,
    base_context_override: Any = _USE_STATE_CONTEXT,
) -> tuple[List[BaseMessage], str]:
    """
    공통 검색 오케스트레이션 헬퍼:
    - 메시지를 추출하고,
    - base_context 를 계산한 뒤,
    - 시스템 프롬프트를 선행 메시지로 추가합니다.

    Args:
        state: AgentState 객체.
        system_prompt: 주입할 시스템 프롬프트.
        base_context_override: 명시적으로 값을 주입할 경우 이 값을 사용하며,
                               기본값(_USE_STATE_CONTEXT 센티널 객체)인 경우 state 내부의
                               'search_context'를 로드합니다.
                               None은 "컨텍스트 없음"을 의미하며 빈 문자열("")로 취급됩니다.

    Returns:
        tuple[List[BaseMessage], str]: 시스템 메시지가 주입된 최종 메시지 리스트와 검색 컨텍스트 문자열.
    """
    messages = state.get("messages", [])
    base_context = _resolve_base_context(state, base_context_override)

    system_message = SystemMessage(content=system_prompt)
    orchestrated_messages: List[BaseMessage] = [system_message, *messages]

    return orchestrated_messages, base_context


async def standard_rag_node(state: AgentState) -> PlannerResult:
    """
    [KO] 기존 RAG (Standard RAG) 노드 — Thin Orchestrator:
    - 상태를 수집하고 헬퍼를 호출하여 도구 실행 및 컨텍스트를 구성한 후 반환합니다.

    [EN] Standard RAG Node — Thin Orchestrator:
    - Collects state, invokes helpers to execute tools, constructs the context, and returns it.
    """
    logger.info("[Standard RAG Node] 실행 중... (도구 호출 및 검색 활용 계획)")

    if not state.get("messages", []):
        return {
            "search_context": "",
            "planner_failed": False,
            "planner_error_message": "",
            "source_documents": [],
        }

    system_prompt = (
        "당신은 사용자의 질문을 분석하고 외부 지식이 필요한 경우 적절한 도구를 실행하여 정보를 수집하는 Planner입니다.\n"
        "질문에 답하기 위해 프로젝트 내부 문서, 규정, 특정 지식 확인이 필요하다면 즉시 'search_documents_tool'을 호출하세요.\n"
        "단순 안부 이외의 대부분의 사실 확인은 이 도구를 통해 컨텍스트를 얻는 것이 안전합니다."
    )

    plan_messages, base_context = _orchestrate_search_flow(
        state=state,
        system_prompt=system_prompt,
    )

    result = await _run_search_agent(
        plan_messages, base_context, search_documents_tool, "search_documents_tool"
    )
    return {
        "search_context": result["search_context"],
        "planner_failed": result["planner_failed"],
        "planner_error_message": result["planner_error_message"],
        "source_documents": _normalize_source_docs(result.get("source_documents")),
    }


async def fallback_search_node(state: AgentState) -> PlannerResult:
    """
    [KO] 딥웹 검출(Fallback Search) 노드 — Thin Orchestrator:
    지속적인 부정적 피드백으로 감지되었을 때 호출되는 타빌리 검색 기반의 보완 노드입니다.

    [EN] Fallback Search Node — Thin Orchestrator:
    A supplementary node powered by Tavily search, invoked when persistent negative feedback is detected.
    """
    logger.info("[Fallback Search Node] 실행 중... (Tavily 연동 웹 검색 진행)")

    if not state.get("messages", []):
        return {
            "search_context": "",
            "planner_failed": False,
            "planner_error_message": "",
            "source_documents": [],
        }

    system_prompt = (
        "당신은 사용자의 질문을 분석하고 웹 상의 최신 지식이 필요한 경우 적절한 도구를 실행하여 정보를 수집하는 Planner입니다.\n"
        "일반적인 내부 문서(RAG) 검색으로는 사용자를 만족시키기 어렵다고 판단되어 현재 Fallback 외부 검색(웹 검색) 라우팅을 탔습니다.\n"
        "질문에 답하기 위해 최신 뉴스, 외부 트렌드, 정보가 필요하다면 즉시 'deep_web_search_tool'을 호출하세요."
    )

    # Fallback 플로우에서는 기존 RAG의 search_context가 오염되지 않도록 base_context를 빈 값으로 덮어씌움
    plan_messages, base_context = _orchestrate_search_flow(
        state=state, system_prompt=system_prompt, base_context_override=""
    )

    result = await _run_search_agent(
        plan_messages, base_context, deep_web_search_tool, "deep_web_search_tool"
    )
    return {
        "search_context": result["search_context"],
        "planner_failed": result["planner_failed"],
        "planner_error_message": result["planner_error_message"],
        "source_documents": _normalize_source_docs(result.get("source_documents")),
    }


async def responder_node(state: AgentState) -> Dict[str, Any]:
    """
    [KO] 응답 생성자(Responder) 노드 — Thin Orchestrator:
    - Planner가 수집한 context와 대화 이력을 융합하여 최종 응답을 생성합니다.

    [Engineering Decision - Coupling]
    현재 ChatService._get_user_context_prompt_text를 통해 사용자 맥락을 획득합니다.
    Phase 3 Integration 단계에서 퍼블릭 메서드 노출 또는 DI로 분리할 예정입니다.

    [EN] Responder Node — Thin Orchestrator:
    - Synthesizes the final response by merging the conversation history with the context collected by Planner.
    """
    logger.info("[Responder Node] 실행 중... (최종 응답 조립 및 생성)")

    context: str = _ensure_str(state.get("search_context", "") or "")
    planner_failed: bool = bool(state.get("planner_failed", False))
    planner_error_msg: str = _ensure_str(state.get("planner_error_message", "") or "")

    if context:
        logger.info(
            "[Responder Node] 문맥(Context) 정보 확보 완료",
            extra={"context_length": len(context)},
        )
    if planner_failed:
        logger.warning(
            "[Responder Node] Planner 실패 감지. 검색 없이 일반 답변 시도.",
            extra={"reason": planner_error_msg},
        )

    messages = state.get("messages") or []
    user_id: str = _ensure_str(state.get("user_id", "default_user") or "default_user")

    llm: Any = None
    final_messages: Optional[List[BaseMessage]] = None
    final_answer = ""
    responder_failed = False

    try:
        # 서비스 조회 및 LLM 초기화(_get_llm에서 API 키 누락 시 ValueError 발생 가능)는
        # 응답 파싱/검증 오류와 구분하여 설정/초기화 오류로 별도 처리합니다.
        chat_svc = get_chat_service()
        user_context_msg = chat_svc._get_user_context_prompt_text(user_id)
        sys_msg = _build_responder_system_message(user_context_msg, context)

        llm = chat_svc._get_llm(streaming=True)
        final_messages = [sys_msg] + list(messages)
    except (ValueError, TypeError) as e:
        log_agent_error(
            logger,
            "[Responder Node] LLM 설정/초기화 오류 발생",
            e,
            extra_metadata={"action": "responder_llm_setup"},
        )
        responder_failed = True
        final_answer = (
            "죄송합니다, AI 서비스 설정 오류로 인해 답변을 생성할 수 없습니다. "
            "관리자에게 문의하거나 잠시 후 다시 시도해 주시기 바랍니다."
        )
    except Exception as e:
        if is_system_error(e):
            raise
        log_agent_error(
            logger,
            "[Responder Node] LLM 서비스 초기화 중 예상치 못한 오류 발생",
            e,
            extra_metadata={"action": "responder_llm_setup"},
        )
        responder_failed = True
        final_answer = (
            "죄송합니다, AI 서비스를 초기화하는 중 일시적인 오류가 발생했습니다. "
            "잠시 후 다시 시도해 주시기 바랍니다."
        )

    if llm is not None and final_messages is not None:
        try:
            response = await llm.ainvoke(final_messages)
            typed_response = cast(AIMessage, response)
            final_answer = (
                str(typed_response.content)
                if hasattr(response, "content")
                else str(response)
            )
        except (TimeoutError, ConnectionError) as e:
            log_agent_error(
                logger, "[Responder Node] LLM 네트워크/타임아웃 에러 발생", e
            )
            responder_failed = True
            final_answer = (
                "죄송합니다, 현재 트래픽이 많거나 서버와의 통신 중 지연이 발생했습니다. "
                "잠시 후 다시 시도해 주시기 바랍니다."
            )
        except (ValueError, TypeError) as e:
            log_agent_error(logger, "[Responder Node] LLM 응답 파싱/검증 에러 발생", e)
            responder_failed = True
            final_answer = (
                "죄송합니다, AI 모델의 응답을 처리하는 중 오류가 발생했습니다. "
                "잠시 후 다시 시도해 주시기 바랍니다."
            )
        except Exception as e:
            if is_system_error(e):
                raise
            # [Last-Resort] 에이전트가 완전히 크래시되는 대신 폴백 메시지를 반환하여 Graceful Degradation 보장
            log_agent_error(
                logger,
                "[Responder Node] 예상치 못한 런타임 오류 발생 (Last-Resort Handler)",
                e,
                extra_metadata={"action": "responder_llm_invoke"},
            )
            responder_failed = True
            final_answer = (
                "죄송합니다, 예상치 못한 내부 오류가 발생했습니다. "
                "잠시 후 다시 시도해 주시기 바랍니다."
            )

    return {
        "messages": [AIMessage(content=final_answer)],
        "final_answer": final_answer,
        "responder_failed": responder_failed,
    }
