# backend/services/chat_service.py

import asyncio
import json
import logging
import re
import time
import uuid
import weakref
from functools import lru_cache
from typing import (
    TYPE_CHECKING,
    Any,
    AsyncGenerator,
    Dict,
    List,
    Optional,
    Tuple,
    TypedDict,
)

if TYPE_CHECKING:
    from langgraph.graph.state import CompiledStateGraph  # type: ignore[import, import-untyped]

from langchain_core.callbacks.manager import (  # type: ignore[import, import-untyped, reportMissingImports]
    CallbackManagerForRetrieverRun,
)
from langchain_core.documents import (  # type: ignore[import, import-untyped, reportMissingImports]
    Document,
)
from langchain_core.output_parsers import (  # type: ignore[import, import-untyped, reportMissingImports]
    StrOutputParser,
)
from langchain_core.prompts import (  # type: ignore[import, import-untyped, reportMissingImports]
    ChatPromptTemplate,
    HumanMessagePromptTemplate,
    SystemMessagePromptTemplate,
)
from langchain_core.retrievers import (  # type: ignore[import, import-untyped, reportMissingImports]
    BaseRetriever,
)

from backend.agent.chat.state import (  # type: ignore[import, import-untyped]
    FeedbackEntry,
)
from backend.agent.error_utils import is_system_error, log_agent_error
from backend.agent.streaming import (  # type: ignore[import, import-untyped, reportMissingImports]
    extract_responder_fallback_from_event,
)
from backend.api.models import (  # type: ignore[import, import-untyped, reportMissingImports]
    ChatMessage,
)
from backend.services.chat_history_service import (  # type: ignore[import, import-untyped, reportMissingImports]
    ChatHistoryService,
    get_chat_history_service,
)
from backend.services.hybrid_search_service import (  # type: ignore[import, import-untyped, reportMissingImports]
    HybridSearchService,
    get_hybrid_search_service,
)
from backend.services.onboarding_service import (  # type: ignore[import, import-untyped, reportMissingImports]
    OnboardingService,
)
from backend.utils import (  # type: ignore[import, import-untyped, reportMissingImports]
    mask_pii_id,
)

logger = logging.getLogger(__name__)

# [Engineering Decision] SSE 페이로드 크기 및 성능 최적화를 위한 상수
MAX_SOURCE_PAGE_CONTENT_LEN = 500

# [Engineering Excellence] 메타데이터 폴백을 안전하게 식별하기 위한 내부 센티널 (리뷰 반영)
_METADATA_SENTINEL = object()

# [Contract] 질의 재구성(Query Rephrasing) 시 사용할 최근 대화 히스토리 윈도우 크기.
# 이 값을 변경하면 test_rephrase_query_truncates_history 테스트가 실패합니다.
# 테스트에서 이 상수를 직접 import하여 단일 진실 공급원(SSOT)으로 유지하세요.
REPHRASE_HISTORY_WINDOW = 5


class SourceDocumentPayload(TypedDict):
    """SSE 'sources' 이벤트를 통해 클라이언트로 전송될 소스 문서의 구조"""

    id: str
    score: float
    source: str
    title: str
    page_content: str


class HybridSearchLangChainRetriever(BaseRetriever):
    """HybridSearchService를 LangChain Retriever로 래핑"""

    service: HybridSearchService
    k: int = 5
    alpha: float = 0.5

    model_config = {"arbitrary_types_allowed": True}

    def _get_relevant_documents(
        self, query: str, *, run_manager=None
    ) -> List[Document]:
        """비동기 호출(aget) 전용으로, 동기 호출은 지원하지 않습니다."""
        raise NotImplementedError(
            "This retriever only supports asynchronous execution (_aget_relevant_documents)."
        )

    async def _aget_relevant_documents(
        self, query: str, *, run_manager=None
    ) -> List[Document]:
        """비동기 하이브리드 검색 실행하여 LangChain Document 객체로 변환"""
        result = await self.service.search(query=query, k=self.k, alpha=self.alpha)
        docs = []
        for res in result.results:
            content = res.get("content", "")
            # 원본 검색 결과의 metadata 훼손을 방지하기 위해 얕은 복사 후 조작
            metadata = dict(res.get("metadata", {}))
            metadata["id"] = res.get("id", "")
            metadata["score"] = res.get("score", 0.0)
            docs.append(Document(page_content=content, metadata=metadata))
        return docs

    async def aget_relevant_documents(
        self,
        query: str,
        *,
        run_manager: Optional[CallbackManagerForRetrieverRun] = None,
        **kwargs: Any,
    ) -> List[Document]:
        """Provides backward-compatibility for traditional BaseRetriever interface."""
        if run_manager:
            # 기존 제공된 config 딕셔너리를 무조건 덮어쓰지 않고 추출(Merge)
            raw_config = kwargs.get("config") or {}
            config: Dict[str, Any] = dict(raw_config)
            # run_manager 콜백을 병합하면서, 다른 config 키(태그, 메타데이터 등)를 보존
            config["callbacks"] = run_manager.get_child()
            kwargs["config"] = config
        return await self.ainvoke(query, **kwargs)


class ChatService:
    def __init__(
        self,
        hybrid_search_service: HybridSearchService,
        onboarding_service: OnboardingService,
        chat_history_service: ChatHistoryService,
        llm: Optional[Any] = None,
        streaming_llm: Optional[Any] = None,
    ):
        self.hybrid_search_service = hybrid_search_service
        self.onboarding_service = onboarding_service
        self.chat_history_service = chat_history_service
        self._custom_llm = llm
        self._custom_streaming_llm = streaming_llm
        self._turn_locks: weakref.WeakValueDictionary[Tuple[str, str], asyncio.Lock] = (
            weakref.WeakValueDictionary()
        )

        import os

        # 런타임마다 읽지 않고 서비스 초기화 시점에 한 번만 읽고 검증(Fail Fast)
        raw_docs = os.getenv("RAG_MAX_DOCS", "10")
        raw_chars = os.getenv("RAG_MAX_DOC_CHARS", "2000")
        raw_total = os.getenv("RAG_MAX_TOTAL_CHARS", "16000")

        try:

            self.rag_max_docs = int(raw_docs)
            self.rag_max_doc_chars = int(raw_chars)
            self.rag_max_total_chars = int(raw_total)

            if any(
                val < 0
                for val in (
                    self.rag_max_docs,
                    self.rag_max_doc_chars,
                    self.rag_max_total_chars,
                )
            ):
                raise ValueError(
                    f"RAG bounds must be non-negative. "
                    f"Parsed values: docs={self.rag_max_docs}, chars={self.rag_max_doc_chars}, total={self.rag_max_total_chars}"
                )
        except ValueError as e:
            # 설정 무결성을 위반했으므로 구체적인 값을 로그에 담아 명확히 에러 전파(Fail-Fast)
            logger.error(
                f"Invalid RAG configuration detected. "
                f"Env values were -> RAG_MAX_DOCS='{raw_docs}', "
                f"RAG_MAX_DOC_CHARS='{raw_chars}', "
                f"RAG_MAX_TOTAL_CHARS='{raw_total}'. "
                f"Detail: {e}. Raising exception to fail fast."
            )
            raise

    def _get_streaming_llm(self):
        """스트리밍용 ChatOpenAI 객체 생성"""
        return self._get_llm(streaming=True)

    def _get_llm(self, streaming: bool = False):
        """ChatOpenAI 객체 생성 (기본값: non-streaming)"""
        # [Optimization] 주입된 커스텀 LLM이 있는 경우 우선 사용 (명시적 의존성 주입 지원)
        if streaming and self._custom_streaming_llm:
            return self._custom_streaming_llm
        if not streaming and self._custom_llm:
            return self._custom_llm

        import os

        from langchain_openai import (  # type: ignore[import, import-untyped, reportMissingImports]
            ChatOpenAI,
        )

        # 기본 OPENAI_API_KEY가 없는 환경이므로 .env의 커스텀 환경변수를 명시적으로 주입
        # GPT-4o-mini를 1순위로, GPT-4o 등 다른 모델을 fallback으로 사용
        api_key = (
            os.getenv("GPT4O_MINI_API_KEY")
            or os.getenv("GPT4O_API_KEY")
            or os.getenv("OPENAI_API_KEY")
        )
        if not api_key:
            raise ValueError(
                "OpenAI API key is missing. Please set GPT4O_MINI_API_KEY, GPT4O_API_KEY, or OPENAI_API_KEY in your environment variables."
            )

        base_url = (
            os.getenv("GPT4O_MINI_BASE_URL")
            or os.getenv("GPT4O_BASE_URL")
            or os.getenv("OPENAI_BASE_URL")
        )
        model = (
            os.getenv("GPT4O_MINI_MODEL") or os.getenv("GPT4O_MODEL") or "gpt-4o-mini"
        )

        return ChatOpenAI(
            api_key=api_key,
            base_url=base_url,
            model=model,
            streaming=streaming,
            temperature=0.3,
        )

    def _get_user_context_prompt_text(self, user_id: str) -> str:
        """온보딩 데이터를 기반으로 사용자 맞춤형 시스템 프롬프트 문구 생성"""
        try:
            status = self.onboarding_service.get_user_status(user_id)
            if status.get("status") == "success" and status.get("is_completed"):
                occupation = status.get("occupation", "알 수 없음")
                areas = ", ".join(status.get("areas", []))
                return (
                    f"You are assisting a user who works as a '{occupation}' and is interested in the following areas: {areas}. "
                    "Tailor your response to be suitable and helpful for someone with this background."
                )
        except Exception as e:
            logger.warning(
                "Failed to fetch onboarding status for user %s: %s",
                "[REDACTED]" if user_id else "None",
                e,
            )

        return "You are a helpful and expert AI assistant."

    def _mask_pii(self, text: Optional[str]) -> str:
        """
        개인정보(PII) 마스킹 가드레일 (이메일, 전화번호 등)

        [Engineering Decision]
        - 스트리밍 토큰 단위 마스킹은 문맥 단절로 리소스가 많이 들 수 있으므로,
        - 소스 문서 내용(Full Text)과 최종 저장 시점(User/Assistant)에 적용하는 것을 1순위로 합니다.
        """
        if not text:
            return ""

        # 1. 이메일: abc@def.com -> a***@def.com
        text = re.sub(
            r"([a-zA-Z0-9_.+-]+)@([a-zA-Z0-9-]+\.[a-zA-Z0-9-.]+)",
            lambda m: f"{m.group(1)[0]}***@{m.group(2)}",
            text,
        )
        # 2. 전화번호 (KR): 010-1234-5678 -> 010-****-5678
        text = re.sub(r"(\d{2,3})-(\d{3,4})-(\d{4})", r"\1-****-\3", text)

        return text

    # ------------------------------------------------------------------
    # [Refinement] 검색 결과 처리 및 성능 로깅 헬퍼
    # ------------------------------------------------------------------
    def _dedupe_and_build_sources(
        self, source_docs: List[Document]
    ) -> tuple[List[Document], List[SourceDocumentPayload]]:
        """
        소스 중복 제거 및 SSE 전송용 페이로드 생성.

        [Consistency] UI 노출 문서와 LLM 컨텍스트 문서를 100% 일치시킵니다.
        """
        seen_sources: set[str] = set()
        deduped_docs: List[Document] = []
        payload: List[SourceDocumentPayload] = []

        for doc in source_docs:
            # 1. 우선순위에 따른 메타데이터 추출 (source -> id -> sentinel 마커)
            raw_source = (
                doc.metadata.get("source")
                or doc.metadata.get("id")
                or _METADATA_SENTINEL
            )

            # 2. 타입 검증 및 문자열 변환 (리뷰 반영: 센티널 마커 사용으로 accidental suppression 방지)
            if raw_source is _METADATA_SENTINEL:
                source_path = "unknown"
            else:
                source_path = str(raw_source)
                # 명시적으로 존재하나 문자열이 아닌 경우에만 추적을 위해 경고 로깅
                if not isinstance(raw_source, str):
                    # [Security] 로그 비대화 방지 및 보안을 위해 출력 값 제한
                    safe_val = source_path[:100]  # type: ignore[index]
                    if len(source_path) > 100:
                        safe_val += "..."

                    logger.warning(
                        f"Unexpected metadata type detected for source/id: {type(raw_source)}. "
                        f"Doc ID: {doc.metadata.get('id', 'N/A')}. "
                        f"Coercing to string. Value(truncated): {safe_val}"
                    )
            if source_path in seen_sources:
                continue

            seen_sources.add(source_path)
            deduped_docs.append(doc)

            payload.append(
                {
                    "id": doc.metadata.get("id", ""),
                    "score": doc.metadata.get("score", 0.0),
                    "source": source_path,
                    "title": (
                        source_path.split("/")[-1]
                        if "/" in source_path
                        else source_path
                    ),
                    "page_content": self._mask_pii(doc.page_content)[:MAX_SOURCE_PAGE_CONTENT_LEN],  # type: ignore[index]
                }
            )

        return deduped_docs, payload

    def _log_ttft_once(
        self,
        *,
        start_time: float,
        setup_duration: float,
        user_id: str,
    ) -> float:
        """
        첫 번째 토큰 발생 시 성능 지표 기록.

        [Ops Decision] 로그 분석 레이어에서의 수치 분석(Aggregation)을 용이하게 하기 위해
        포맷팅된 문자열 대신 원시 float 값을 저장합니다. (리뷰 반영)
        """
        ttft = time.perf_counter() - start_time
        logger.info(
            f"[Performance] TTFT recorded for user {user_id}",
            extra={
                "ttft": ttft,
                "setup_duration": setup_duration,
                "user_id": user_id,
            },
        )
        return ttft

    async def _invoke_rephrase_chain(self, context_history: str, query: str) -> str:
        """
        재구성 체인(prompt | llm | StrOutputParser)을 빌드하고 실행합니다.

        [Engineering Decision - Testability]
        LangChain 체인 빌드 및 실행 로직을 별도 메서드로 추출하여 테스트 시
        LangChain 내부 경로(RunnableSequence 등)에 의존하지 않고
        `chat_service._invoke_rephrase_chain`을 직접 패치할 수 있도록 합니다.
        이는 LangChain 버전 업그레이드에 대한 취약성을 제거합니다.
        """
        rephrase_template = """Given the following conversation history and a follow-up question, rephrase the follow-up question to be a standalone question that can be understood without the conversation history.
If the follow-up question is already standalone, return it exactly as is.

Chat History:
{history}

Follow-up Question: {query}
Standalone Question:"""

        rephrase_prompt = ChatPromptTemplate.from_template(rephrase_template)
        llm = self._get_llm(streaming=False)
        chain = rephrase_prompt | llm | StrOutputParser()
        return await chain.ainvoke({"history": context_history, "query": query})

    async def _rephrase_query(self, query: str, history: List[ChatMessage]) -> str:
        """이전 대화 맥락을 기반으로 질의 재구성 (Query Rewriting)"""
        if not history:
            return query

        # [Contract] 모듈 상수 REPHRASE_HISTORY_WINDOW를 사용하여 히스토리 잘라내기.
        # 테스트(test_rephrase_query_truncates_history)가 이 상수를 import하여 동기화됩니다.
        truncated_history = history[-REPHRASE_HISTORY_WINDOW:]  # type: ignore[index]
        context_history = "\n".join(f"{m.role}: {m.content}" for m in truncated_history)

        try:
            standalone_query = await self._invoke_rephrase_chain(context_history, query)
            logger.info(
                "Rephrased query",
                extra={
                    "original": self._mask_pii(query),
                    "rephrased": self._mask_pii(standalone_query),
                },
            )
            return standalone_query.strip()
        except Exception as e:
            logger.warning(
                "[OBS] Event: Query rephrasing failed (fallback to original)",
                extra={"query_hash": mask_pii_id(query), "error": str(e)},
            )
            return query

    @staticmethod
    def _format_sse_event(event_type: str, **kwargs) -> str:
        """SSE 규격에 맞게 이벤트를 포맷팅하는 헬퍼 함수"""
        if event_type == "done":
            return "data: [DONE]\n\n"

        payload = {"type": event_type, **kwargs}
        # JSON 직렬화 불가 객체(UUID, datetime 등) 방어를 위해 default=str 파라미터 적용
        return f"data: {json.dumps(payload, ensure_ascii=False, default=str)}\n\n"

    async def build_agent_state_and_graph(
        self,
        query: str,
        user_id: str,
        session_id: Optional[str] = None,
    ) -> Tuple[Dict[str, Any], "CompiledStateGraph"]:
        """
        RAG 파이프라인(LangGraph) 실행을 위한 초기 상태와 그래프를 생성합니다.
        스트리밍과 비스트리밍 엔드포인트 간의 공통 로직을 분리하여 중복을 방지합니다.

        Returns:
            Tuple[Dict[str, Any], CompiledStateGraph]: 에이전트 초기 상태와 LangGraph 그래프 객체.
        """
        history: List[ChatMessage] = []
        feedback_history: List[FeedbackEntry] = []
        effective_query = query
        raw_session_id = session_id
        clean_session_id = session_id.strip() if isinstance(session_id, str) else ""

        if clean_session_id:
            if (
                isinstance(raw_session_id, str)
                and raw_session_id != clean_session_id
                and callable(
                    getattr(
                        type(self.chat_history_service),
                        "_migrate_legacy_padded_ids",
                        None,
                    )
                )
            ):
                migrated_ok = (
                    await self.chat_history_service._migrate_legacy_padded_ids(
                        raw_session_id, user_id
                    )
                )
                if migrated_ok is False:
                    raise ValueError("Session owner mismatch during migration.")
            history = await self.chat_history_service.get_history(clean_session_id)
            feedback_history = await self.chat_history_service.get_session_feedback(
                clean_session_id, limit=3
            )
            if history:
                effective_query = await self._rephrase_query(query, history)

        from langchain_core.messages import (  # type: ignore[import, import-untyped, reportMissingImports]
            AIMessage,
            BaseMessage,
            HumanMessage,
        )

        langchain_history: List[BaseMessage] = []
        for msg in history:
            if msg.role == "user":
                langchain_history.append(HumanMessage(content=msg.content))
            else:
                langchain_history.append(AIMessage(content=msg.content))

        langchain_history.append(HumanMessage(content=effective_query))

        initial_state = {
            "messages": langchain_history,
            "user_id": user_id,
            "session_id": clean_session_id or session_id,
            "feedback_history": feedback_history,
        }

        from backend.agent.chat.graph import (  # type: ignore[import, import-untyped, reportMissingImports]
            create_chat_workflow,
        )

        agent_graph = create_chat_workflow(checkpointer=None)

        return initial_state, agent_graph

    def _extract_sources_event(self, event: Any) -> Optional[str]:
        """Planner 노드 완료 이벤트에서 source payload를 추출합니다."""
        planner_output = event["data"].get("output", {})
        if source_docs_raw := planner_output.get("source_documents", []):
            source_docs = [
                Document(
                    page_content=doc.get("content", ""),
                    metadata={
                        **doc.get("metadata", {}),
                        "id": doc.get("id", ""),
                        "score": doc.get("score", 0.0),
                    },
                )
                for doc in source_docs_raw
            ]
            _, sources_payload = self._dedupe_and_build_sources(source_docs)
            if sources_payload:
                return self._format_sse_event("sources", data=sources_payload)
        return None

    def _get_turn_lock(self, session_id: str, lock_id: str) -> asyncio.Lock:
        """동일 세션/턴의 동시 이력 저장·복구를 직렬화하는 per-turn 락을 반환합니다."""
        clean_session_id = session_id.strip() if isinstance(session_id, str) else ""
        clean_lock_id = lock_id.strip() if isinstance(lock_id, str) else ""
        key = (clean_session_id, clean_lock_id)
        lock = self._turn_locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._turn_locks[key] = lock
        return lock

    async def _inspect_turn_commit_state(
        self,
        session_id: str,
        effective_turn_id: str,
        effective_message_id: str,
    ) -> Tuple[bool, bool]:
        """세션 멱등성 인덱스에서 해당 턴의 user/assistant 메시지 저장 여부를 O(1) 조회합니다."""
        if not session_id:
            return False, False
        try:
            return await self.chat_history_service.get_turn_commit_state(
                session_id,
                turn_id=effective_turn_id,
                message_id=effective_message_id,
            )
        except Exception as e:
            if is_system_error(e):
                raise
            # 멱등성 검사 실패 시(Redis 일시 장애 등) 저장을 차단하지 않고 경고 후 저장 진행
            logger.warning(
                "[IDEMPOTENCY] Failed to verify existing turn_id (%s), proceeding with save",
                type(e).__name__,
            )
            return False, False

    async def _save_chat_history(
        self,
        session_id: str,
        query: str,
        full_content: str,
        *,
        message_id: Optional[str] = None,
        turn_id: Optional[str] = None,
        user_id: Optional[str] = None,
    ) -> bool:
        """질의와 응답을 PII 마스킹 후 히스토리에 직렬화·멱등 저장합니다.

        - turn_id: user+assistant 메시지를 하나의 대화 턴으로 연결하는 식별자.
          동시 요청이 같은 세션에서 발생해도 Q/A 쌍이 뒤섞이지 않도록 보호합니다.
        - message_id: assistant 메시지 식별자. 피드백 대상 조회 시 정확 매칭에 사용됩니다.
        - 동시성 및 불완전 턴 복구: 동일 턴/메시지 식별자에 대한 동시 저장·재시도를
          per-turn 락으로 직렬화하고, Redis 원자적 멱등 쓰기로 중복 답변 삽입을 차단합니다.
        """
        # 공통 turn_id를 생성하여 user/assistant 메시지를 하나의 턴으로 연결
        # 제공된 값이 없으면 새 UUID를 생성합니다 (하드코딩 없음)
        raw_session_id = session_id
        clean_session_id = session_id.strip() if isinstance(session_id, str) else ""
        effective_session_id = clean_session_id or raw_session_id
        if (
            isinstance(raw_session_id, str)
            and clean_session_id
            and raw_session_id != clean_session_id
            and callable(
                getattr(
                    type(self.chat_history_service),
                    "_migrate_legacy_padded_ids",
                    None,
                )
            )
        ):
            migrated_ok = await self.chat_history_service._migrate_legacy_padded_ids(
                raw_session_id, user_id
            )
            if migrated_ok is False:
                raise ValueError("Session owner mismatch during migration.")

        clean_turn_id = turn_id.strip() if (turn_id and turn_id.strip()) else ""
        clean_message_id = (
            message_id.strip() if (message_id and message_id.strip()) else ""
        )
        # turn_id가 없고 message_id만 제공된 재시도에서는 워커 간에도 동일한 turn_id를
        # 파생시켜 user 메시지가 중복 저장되지 않도록 보호합니다.
        effective_turn_id = clean_turn_id or (
            str(
                uuid.uuid5(
                    uuid.NAMESPACE_OID,
                    f"{effective_session_id}:{clean_message_id}",
                )
            )
            if clean_message_id
            else str(uuid.uuid4())
        )
        # assistant 메시지 ID — 피드백 대상 정확 매칭용
        effective_message_id = clean_message_id or str(uuid.uuid4())

        turn_lock = self._get_turn_lock(
            effective_session_id,
            clean_turn_id or clean_message_id or effective_turn_id,
        )
        async with turn_lock:
            user_saved, assistant_saved = await self._inspect_turn_commit_state(
                effective_session_id,
                effective_turn_id,
                effective_message_id,
            )
            if assistant_saved:
                try:
                    await self.chat_history_service.clear_ephemeral_claim(
                        effective_session_id
                    )
                except Exception as cleanup_exc:
                    if is_system_error(cleanup_exc):
                        raise
                    logger.warning(
                        "[IDEMPOTENCY] Best-effort ephemeral_claim cleanup failed for session %s (%s)",
                        mask_pii_id(effective_session_id),
                        type(cleanup_exc).__name__,
                    )
                logger.info(
                    "[IDEMPOTENCY] Chat turn already committed for session %s (turn_id=%s), skipping duplicate save.",
                    mask_pii_id(effective_session_id),
                    mask_pii_id(effective_turn_id),
                )
                return False

            if user_saved:
                logger.warning(
                    "[IDEMPOTENCY] Incomplete turn detected for session %s (turn_id=%s); repairing missing assistant response.",
                    mask_pii_id(effective_session_id),
                    mask_pii_id(effective_turn_id),
                )
            else:
                masked_query = self._mask_pii(query)
                await self.chat_history_service.add_message(
                    effective_session_id,
                    "user",
                    masked_query,
                    turn_id=effective_turn_id,
                    user_id=user_id,
                )

            masked_content = self._mask_pii(full_content)
            assistant_added = await self.chat_history_service.add_message(
                effective_session_id,
                "assistant",
                masked_content,
                message_id=effective_message_id,
                turn_id=effective_turn_id,
                user_id=user_id,
            )
            if assistant_added is False:
                logger.info(
                    "[IDEMPOTENCY] Concurrent assistant write skipped by storage guard for session %s (turn_id=%s).",
                    mask_pii_id(effective_session_id),
                    mask_pii_id(effective_turn_id),
                )
                return False
            return True

    async def stream_chat(
        self,
        query: str,
        user_id: str,
        session_id: Optional[str] = None,
        k: int = 5,
        alpha: Optional[float] = None,
        request_id: Optional[str] = None,
        turn_id: Optional[str] = None,
        message_id: Optional[str] = None,
    ) -> AsyncGenerator[str, None]:
        """질의를 받아 RAG 체인을 실행하고 SSE 규격에 맞게 결과 청크를 반환하는 비동기 제너레이터"""
        start_time = time.perf_counter()
        logger.info(
            "Stream chat started for user %s",
            "[REDACTED]" if user_id else "None",
        )

        # 1. 공통 에이전트 실행 로직 재사용
        setup_start = time.perf_counter()
        initial_state, agent_graph = await self.build_agent_state_and_graph(
            query=query, user_id=user_id, session_id=session_id
        )
        setup_duration = time.perf_counter() - setup_start

        async for chunk in self._process_stream_events(
            agent_graph=agent_graph,
            initial_state=initial_state,
            start_time=start_time,
            setup_duration=setup_duration,
            user_id=user_id,
            session_id=session_id,
            query=query,
            request_id=request_id,
            turn_id=turn_id,
            message_id=message_id,
        ):
            yield chunk

    async def _process_stream_events(
        self,
        agent_graph: Any,
        initial_state: Any,
        start_time: float,
        setup_duration: float,
        user_id: str,
        session_id: Optional[str],
        query: str,
        *,
        request_id: Optional[str] = None,
        turn_id: Optional[str] = None,
        message_id: Optional[str] = None,
    ) -> AsyncGenerator[str, None]:
        is_cancelled = False
        full_content_list: List[str] = []
        ttft_recorded = False
        # [StreamIntegrity] 스트림 정상 완료 여부 추적 플래그.
        # 예외 발생 후 부분 누적 콘텐츠가 히스토리에 커밋되는 것을 방지합니다.
        # astream_events for 루프를 예외 없이 완전히 소진했을 때만 True로 설정됩니다.
        stream_completed = False

        try:
            async for event in agent_graph.astream_events(initial_state, version="v2"):
                sse_event, ttft_recorded = self._handle_stream_event(
                    event=event,
                    full_content_list=full_content_list,
                    ttft_recorded=ttft_recorded,
                    start_time=start_time,
                    setup_duration=setup_duration,
                    user_id=user_id,
                )
                if sse_event is not None:
                    yield sse_event

            # 예외 없이 for 루프를 완전히 소진한 경우에만 완료로 간주
            stream_completed = True

        except asyncio.CancelledError:
            is_cancelled = True
            logger.warning("[OBS] Chat stream locally cancelled by user disconnect.")
            raise
        except Exception as exc:
            self._log_stream_error(
                exc=exc,
                user_id=user_id,
                session_id=session_id,
                partial_token_count=len(full_content_list),
            )
            yield self._format_sse_event(
                "error",
                message="서버 내부 오류가 발생했습니다. 잠시 후 다시 시도해주세요.",
            )

        if not is_cancelled and stream_completed:
            yield await self._finalize_stream_done_event(
                full_content_list=full_content_list,
                session_id=session_id,
                query=query,
                request_id=request_id,
                turn_id=turn_id,
                message_id=message_id,
                user_id=user_id,
            )

    def _record_ttft_if_needed(
        self,
        *,
        ttft_recorded: bool,
        start_time: float,
        setup_duration: float,
        user_id: str,
    ) -> bool:
        """첫 응답 토큰 발행 시 TTFT를 1회만 기록합니다."""
        if not ttft_recorded:
            _ = self._log_ttft_once(
                start_time=start_time,
                setup_duration=setup_duration,
                user_id=user_id,
            )
            return True
        return ttft_recorded

    def _handle_stream_event(
        self,
        *,
        event: Any,
        full_content_list: List[str],
        ttft_recorded: bool,
        start_time: float,
        setup_duration: float,
        user_id: str,
    ) -> Tuple[Optional[str], bool]:
        """단일 LangGraph stream 이벤트를 처리해 SSE 문자열과 갱신된 TTFT 플래그를 반환합니다."""
        kind = event.get("event")
        name = event.get("name")

        if name == "planner" and kind == "on_chain_end":
            return self._extract_sources_event(event), ttft_recorded

        if name == "responder" and kind == "on_chain_end":
            fallback_answer, should_replace = extract_responder_fallback_from_event(
                event,
                has_streamed_tokens=bool(full_content_list),
            )
            if fallback_answer is not None:
                ttft_recorded = self._record_ttft_if_needed(
                    ttft_recorded=ttft_recorded,
                    start_time=start_time,
                    setup_duration=setup_duration,
                    user_id=user_id,
                )
                # 일부 스트리밍 청크가 먼저 발행된 후 responder가 폴백으로 전환된 경우,
                # append-only token 대신 replace 이벤트를 발행하고 히스토리도 폴백 응답으로 교체합니다.
                full_content_list[:] = [fallback_answer]
                event_type = "replace" if should_replace else "token"
                return (
                    self._format_sse_event(event_type, data=fallback_answer),
                    ttft_recorded,
                )
            return None, ttft_recorded

        if kind == "on_chat_model_stream":
            chunk = (event.get("data") or {}).get("chunk")
            if chunk and getattr(chunk, "content", None):
                ttft_recorded = self._record_ttft_if_needed(
                    ttft_recorded=ttft_recorded,
                    start_time=start_time,
                    setup_duration=setup_duration,
                    user_id=user_id,
                )
                content_chunk = str(chunk.content)
                full_content_list.append(content_chunk)
                return (
                    self._format_sse_event("token", data=content_chunk),
                    ttft_recorded,
                )

        return None, ttft_recorded

    def _log_stream_error(
        self,
        *,
        exc: Exception,
        user_id: str,
        session_id: Optional[str],
        partial_token_count: int,
    ) -> None:
        """스트림 파이프라인 오류 및 부분 응답 폐기 경고를 구조화 로깅합니다."""
        log_agent_error(
            logger,
            "[OBS] Trace 500: Error during RAG chat streaming pipeline",
            exc,
            extra_metadata={
                "user_id_hash": mask_pii_id(user_id),
                "session_id_hash": mask_pii_id(session_id),
                "error_type": type(exc).__name__,
            },
            include_traceback=True,
        )
        if partial_token_count:
            logger.warning(
                "[STREAM_INTEGRITY] Stream failed after partial content (%d tokens). "
                "Discarding partial turn to allow clean retry commit.",
                partial_token_count,
                extra={
                    "session_id_hash": mask_pii_id(session_id),
                    "partial_token_count": partial_token_count,
                },
            )

    async def _finalize_stream_done_event(
        self,
        *,
        full_content_list: List[str],
        session_id: Optional[str],
        query: str,
        request_id: Optional[str],
        turn_id: Optional[str],
        message_id: Optional[str],
        user_id: Optional[str] = None,
    ) -> str:
        """스트림 정상 완료 시 대화 이력을 멱등 저장하고 done SSE 이벤트를 반환합니다."""
        clean_session_id = session_id.strip() if isinstance(session_id, str) else ""
        if not (isinstance(session_id, str) and clean_session_id and full_content_list):
            return self._format_sse_event("done")

        full_content = "".join(full_content_list)
        stable_turn_id = (
            (turn_id and turn_id.strip())
            or (request_id and request_id.strip())
            or str(uuid.uuid4())
        )
        assistant_message_id = (message_id and message_id.strip()) or str(
            uuid.uuid5(uuid.NAMESPACE_OID, f"{clean_session_id}:{stable_turn_id}")
        )
        await self._save_chat_history(
            session_id,
            query,
            full_content,
            message_id=assistant_message_id,
            turn_id=stable_turn_id,
            user_id=user_id,
        )
        return self._format_sse_event("done", message_id=assistant_message_id)


@lru_cache(maxsize=None)
def get_chat_service() -> ChatService:
    return ChatService(
        hybrid_search_service=get_hybrid_search_service(),
        onboarding_service=OnboardingService(),
        chat_history_service=get_chat_history_service(),
    )
