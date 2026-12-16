import asyncio
import copy
import json
import re
import shutil
import socket
import subprocess
import tempfile
import unittest
from datetime import datetime, timezone
from itertools import islice
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple
from unittest.mock import AsyncMock, MagicMock, patch

import redis.asyncio as aioredis
import redis.exceptions
from langchain_core.messages import (  # type: ignore[import, import-untyped, reportMissingImports]
    AIMessage,
    HumanMessage,
    SystemMessage,
)

from backend.agent.chat.nodes import (  # type: ignore[import, import-untyped, reportMissingImports]
    FALLBACK_THRESHOLD,
    PlannerResult,
    fallback_search_node,
    responder_node,
    router_edge,
    standard_rag_node,
)
from backend.agent.chat.state import (  # type: ignore[import, import-untyped, reportMissingImports]
    AgentState,
    FeedbackEntry,
)
from backend.api.models.shared import (  # type: ignore[import, import-untyped, reportMissingImports]
    RATING_DOWN,
)

# -------------------------------------------------------------------------
# 시스템 규약 (Contracts): 노드 출력 포맷, 독립 라우팅 계약 및 테스트 상수
# -------------------------------------------------------------------------
# [검색 결과 (쿼리 길이: \d+자)] 패턴 (하드코딩 방지 및 재사용성 확보)
PLANNER_HEADER_PATTERN = re.compile(r"\[검색 결과 \(쿼리 길이: \d+자\)\]")

# graph.py 조건부 엣지 키 계약과 일치하는 독립 기대값 상수
# (프로덕션 상수 ROUTE_*를 그대로 비교하면 상수 스왑 버그를 놓치므로 독립 선언)
_EXPECTED_ROUTE_RESPONDER = "responder"
_EXPECTED_ROUTE_STANDARD_RAG = "standard_rag"
_EXPECTED_ROUTE_FALLBACK_SEARCH = "fallback_search"

_TOOL_SEARCH_DOCUMENTS = "search_documents_tool"
_TOOL_DEEP_WEB_SEARCH = "deep_web_search_tool"

_TEST_USER_ID = "anonymized_user_001"
_TEST_SESSION_ID = "anonymized_session_001"
_TEST_CALL_ID = "call_test_001"
_TEST_FEEDBACK_TS = "2026-01-01T00:00:00Z"

_PLANNER_FAIL_SUBSTRING = "Planner 실행에 실패했습니다"
_PLANNER_CONFIG_FAIL_SUBSTRING = "설정 오류"
_PLANNER_PARSE_FAIL_SUBSTRING = "파싱 오류"
_RESPONDER_FAIL_SUBSTRING = "오류가 발생했습니다"
_RESPONDER_CONFIG_FAIL_SUBSTRING = "서비스 설정 오류"
_RESPONDER_PARSE_FAIL_SUBSTRING = "응답을 처리하는 중"
_RAW_EXC_SENTINEL = "internal_config_detail_must_not_leak"


class TestChatAgent(unittest.IsolatedAsyncioTestCase):
    """
    채팅 에이전트의 노드 실행(standard_rag_node, fallback_search_node, responder_node) 및
    라우팅(router_edge) 로직을 검증하는 단위 테스트 클래스.
    모든 테스트는 독립성을 보장하기 위해 AgentState를 deepcopy하여 사용하며,
    노드 호출 전후 입력 상태 불변성과 서비스/LLM 설정 장애 시 폴백까지 함께 검증합니다.
    """

    def setUp(self) -> None:
        self.user_id = _TEST_USER_ID
        self.session_id = _TEST_SESSION_ID
        self.base_state: AgentState = {
            "messages": [],
            "user_id": self.user_id,
            "session_id": self.session_id,
            "search_context": "",
            "planner_failed": False,
            "planner_error_message": "",
            "source_documents": [],
            "feedback_history": [],
        }

    # -------------------------------------------------------------------------
    # 0. Test Helpers & Assert Encapsulation
    # -------------------------------------------------------------------------
    def _build_state(
        self,
        query: Optional[str] = None,
        search_context: str = "",
        feedback_history: Optional[List[FeedbackEntry]] = None,
    ) -> AgentState:
        """독립적인 AgentState 복사본을 생성하는 팩토리 헬퍼."""
        state = copy.deepcopy(self.base_state)
        if query is not None:
            state["messages"] = [HumanMessage(content=query)]
        if search_context:
            state["search_context"] = search_context
        if feedback_history is not None:
            state["feedback_history"] = copy.deepcopy(feedback_history)
        return state

    @staticmethod
    def _build_negative_feedback_history(count: int) -> List[FeedbackEntry]:
        """부정 피드백 이력을 생성하는 헬퍼 (PII 미포함 합성 데이터)."""
        return [
            {
                "message_id": f"msg_{idx}",
                "rating": RATING_DOWN,
                "text": None,
                "timestamp": _TEST_FEEDBACK_TS,
            }
            for idx in range(count)
        ]

    @staticmethod
    def _configure_llm_service_mock(
        mock_get_svc: MagicMock,
        *,
        tool_calls: Optional[List[Dict[str, Any]]] = None,
        side_effect: Optional[Exception] = None,
        get_llm_side_effect: Optional[Exception] = None,
        get_service_side_effect: Optional[Exception] = None,
        response_content: str = "",
    ) -> tuple[MagicMock, MagicMock]:
        """ChatService 및 LLM 모킹 설정을 캡슐화한 헬퍼."""
        if get_service_side_effect is not None:
            mock_get_svc.side_effect = get_service_side_effect

        mock_svc = MagicMock()
        mock_llm = MagicMock()
        mock_get_svc.return_value = mock_svc
        mock_svc._get_user_context_prompt_text.return_value = "User context summary."

        if get_llm_side_effect is not None:
            mock_svc._get_llm.side_effect = get_llm_side_effect
        else:
            mock_svc._get_llm.return_value = mock_llm

        llm_with_tools = MagicMock()
        if side_effect is not None:
            mock_llm.ainvoke = AsyncMock(side_effect=side_effect)
            llm_with_tools.ainvoke = AsyncMock(side_effect=side_effect)
        else:
            mock_llm.ainvoke = AsyncMock(
                return_value=AIMessage(content=response_content)
            )
            mock_llm_response = MagicMock(spec=AIMessage)
            mock_llm_response.content = response_content
            mock_llm_response.tool_calls = tool_calls or []
            llm_with_tools.ainvoke = AsyncMock(return_value=mock_llm_response)

        mock_llm.bind_tools.return_value = llm_with_tools
        return mock_svc, mock_llm

    def _summarize_messages(self, messages: List[Any], limit: int = 5) -> str:
        """대규모 메시지 리스트를 디버깅용으로 요약하여 반환 (가독성 증대 및 로그 오염 방지)."""
        if not messages:
            return "[]"
        summary = []
        for msg in messages[-limit:]:
            m_type = type(msg).__name__
            # [Pyre2 Workaround] Pyre2의 str 슬라이싱 버그 우회를 위해 islice 사용
            content_str = str(getattr(msg, "content", ""))
            content_preview = "".join(islice(content_str, 20)).replace("\n", " ")
            summary.append(f"{m_type}('{content_preview}...')")  # type: ignore[arg-type]

        prefix = f"(showing last {limit}) " if len(messages) > limit else ""
        return prefix + " -> ".join(summary)

    def _assert_search_context_structure(
        self, context: str, query_keyword: str, expected_content_keyword: str
    ) -> None:
        """검색 노드의 검색 결과 포맷이 시스템 규칙(정규식 패턴 및 쿼리 길이)을 따르는지 검증."""
        self.assertIsNotNone(
            PLANNER_HEADER_PATTERN.search(context),
            f"검색 결과 헤더 포맷이 올바르지 않습니다. got={context!r}",
        )
        self.assertIn(f"[검색 결과 (쿼리 길이: {len(query_keyword)}자)]", context)
        self.assertIn(
            expected_content_keyword,
            context,
            "검색 결과 내에 핵심 키워드가 포함되어 있지 않습니다.",
        )

    def _assert_responder_wiring(
        self, result: Dict[str, Any], expected_llm_output: str
    ) -> None:
        """responder_node가 LLM 출력을 정확한 위치(마지막 메시지)에 적재했는지 검증."""
        final_answer = result.get("final_answer", "")
        self.assertTrue(len(final_answer) > 0, "최종 답변이 비어있습니다.")
        self.assertIn(
            expected_llm_output,
            final_answer,
            "LLM 응답 내용이 최종 답변 필드에 전달되지 않았습니다.",
        )

        ans_messages = result.get("messages", [])
        self.assertEqual(
            len(ans_messages), 1, "응답 메시지 리스트 길이가 1이 아닙니다."
        )

        # [Strict Check] any() 대신 '마지막' 메시지를 타겟팅하여 오탐 방지 (Future-proofing)
        last_msg = ans_messages[-1]
        msg_summary = self._summarize_messages(ans_messages)

        self.assertIsInstance(
            last_msg,
            AIMessage,
            f"마지막 메시지가 AIMessage가 아닙니다. (요약: {msg_summary})",
        )
        self.assertIn(
            expected_llm_output,
            str(getattr(last_msg, "content", "")),
            f"최신 AIMessage 내에 예상된 답변이 포함되어 있지 않습니다. (요약: {msg_summary})",
        )

    async def _run_and_verify_search_node_success(
        self,
        node_fn: Callable[[AgentState], Awaitable[PlannerResult]],
        mock_tool: MagicMock,
        mock_get_svc: MagicMock,
        *,
        tool_name: str,
        query_keyword: str,
        tool_context: str,
        existing_search_context: str,
        expect_existing_context_retained: bool,
    ) -> None:
        """standard_rag_node / fallback_search_node 성공 경로의 공통 검증 헬퍼."""
        tool_call = {
            "name": tool_name,
            "args": {"query": query_keyword},
            "id": _TEST_CALL_ID,
        }
        mock_svc, mock_llm = self._configure_llm_service_mock(
            mock_get_svc, tool_calls=[tool_call]
        )
        mock_tool.ainvoke = AsyncMock(
            return_value={
                "context": tool_context,
                "docs": [
                    {"id": "doc1", "content": tool_context},
                    "invalid_non_dict_entry",
                ],
            }
        )

        state = self._build_state(
            query="보고서 관련 내용을 알려줘",
            search_context=existing_search_context,
        )
        state_snapshot = copy.deepcopy(state)
        result = await node_fn(state)

        self.assertEqual(state, state_snapshot)
        mock_svc._get_llm.assert_called_once_with(streaming=False)
        mock_llm.bind_tools.assert_called_once_with([mock_tool])

        search_context = result.get("search_context", "")
        self._assert_search_context_structure(
            search_context, query_keyword, tool_context
        )
        if expect_existing_context_retained:
            self.assertIn(existing_search_context, search_context)
        else:
            self.assertNotIn(existing_search_context, search_context)

        # 비-dict 요소가 _normalize_source_docs에 의해 제거되었는지 확인
        self.assertEqual(len(result.get("source_documents", [])), 1)
        self.assertIn("planner_failed", result)
        self.assertIs(result["planner_failed"], False)
        mock_tool.ainvoke.assert_called_once_with({"query": query_keyword})

    async def _run_and_verify_search_node_failure(
        self,
        node_fn: Callable[[AgentState], Awaitable[PlannerResult]],
        mock_get_svc: MagicMock,
        *,
        side_effect: Optional[Exception] = None,
        get_llm_side_effect: Optional[Exception] = None,
        get_service_side_effect: Optional[Exception] = None,
        expected_context: str = "",
        initial_context: str = "",
        expected_error_substring: str = _PLANNER_FAIL_SUBSTRING,
        forbidden_error_substring: Optional[str] = None,
    ) -> None:
        """검색 노드 예외 발생 시 Fail-safe, 비오염 및 입력 상태 불변성을 검증하는 헬퍼."""
        self._configure_llm_service_mock(
            mock_get_svc,
            side_effect=side_effect,
            get_llm_side_effect=get_llm_side_effect,
            get_service_side_effect=get_service_side_effect,
        )
        state = self._build_state(
            query="실패 복원력 테스트 질의",
            search_context=initial_context,
        )
        state_snapshot = copy.deepcopy(state)

        result = await node_fn(state)

        self.assertEqual(state, state_snapshot)
        self.assertIn("planner_failed", result)
        self.assertIs(result["planner_failed"], True)
        # pyrefly: ignore[unnecessary-type-conversion]
        error_message = str(result.get("planner_error_message", ""))
        self.assertIn(_PLANNER_FAIL_SUBSTRING, error_message)
        self.assertIn(expected_error_substring, error_message)
        if forbidden_error_substring:
            self.assertNotIn(forbidden_error_substring, error_message)
        self.assertNotIn(_RAW_EXC_SENTINEL, error_message)
        self.assertEqual(result.get("search_context"), expected_context)
        self.assertEqual(result.get("source_documents"), [])

    async def _run_and_verify_responder_failure(
        self,
        mock_get_svc: MagicMock,
        *,
        side_effect: Optional[Exception] = None,
        get_llm_side_effect: Optional[Exception] = None,
        expected_error_substring: str = _RESPONDER_FAIL_SUBSTRING,
        forbidden_error_substring: Optional[str] = None,
    ) -> None:
        """responder_node 실패 시 폴백 응답, 원문 예외 비노출 및 입력 상태 불변성을 검증하는 헬퍼."""
        self._configure_llm_service_mock(
            mock_get_svc,
            side_effect=side_effect,
            get_llm_side_effect=get_llm_side_effect,
        )
        state = self._build_state(query="답변 생성 오류 테스트")
        state_snapshot = copy.deepcopy(state)

        result = await responder_node(state)

        self.assertEqual(state, state_snapshot)
        self.assertIn("responder_failed", result)
        self.assertIs(result["responder_failed"], True)
        self._assert_responder_wiring(result, expected_error_substring)
        final_answer = str(result.get("final_answer", ""))
        if forbidden_error_substring:
            self.assertNotIn(forbidden_error_substring, final_answer)
        self.assertNotIn(_RAW_EXC_SENTINEL, final_answer)

    def _build_test_chat_service(
        self,
        *,
        existing_history: Optional[List[Any]] = None,
    ) -> tuple[Any, MagicMock]:
        """스트리밍 및 히스토리 테스트용 ChatService와 Mock ChatHistoryService를 생성합니다."""
        from backend.services.chat_service import (  # type: ignore[import, import-untyped, reportMissingImports]
            ChatService,
        )

        mock_history_service = MagicMock()
        mock_history_service.add_message = AsyncMock(return_value=True)
        mock_history_service.clear_ephemeral_claim = AsyncMock()
        history_items = list(existing_history or [])
        mock_history_service.get_history = AsyncMock(return_value=history_items)

        async def _get_turn_commit_state(
            session_id: str,
            turn_id: Optional[str] = None,
            message_id: Optional[str] = None,
        ) -> tuple[bool, bool]:
            user_saved = any(
                getattr(m, "role", None) == "user"
                and turn_id
                and getattr(m, "turn_id", None) == turn_id
                for m in history_items
            )
            assistant_saved = any(
                (
                    getattr(m, "role", None) == "assistant"
                    and turn_id
                    and getattr(m, "turn_id", None) == turn_id
                )
                or (message_id and getattr(m, "message_id", None) == message_id)
                for m in history_items
            )
            return user_saved, assistant_saved

        mock_history_service.get_turn_commit_state = AsyncMock(
            side_effect=_get_turn_commit_state
        )
        chat_svc = ChatService(
            hybrid_search_service=MagicMock(),
            onboarding_service=MagicMock(),
            chat_history_service=mock_history_service,
        )
        return chat_svc, mock_history_service

    def _parse_sse_payload(self, sse_event: str) -> Dict[str, Any]:
        """SSE 문자열(`data: {...}\\n\\n`)에서 JSON 페이로드를 파싱해 정확 일치 검증에 사용합니다."""
        self.assertTrue(sse_event.startswith("data: "))
        raw_json = sse_event[len("data: ") :].strip()
        parsed = json.loads(raw_json)
        self.assertIsInstance(parsed, dict)
        return parsed

    # -------------------------------------------------------------------------
    # 1. Router Edge Tests (Independent Route Contract Verification)
    # -------------------------------------------------------------------------
    def test_router_greeting_scenario(self) -> None:
        """일상 대화(인사) 시 responder로 라우팅되는지 확인."""
        state = self._build_state(query="안녕! 반가워.")
        self.assertEqual(router_edge(state), _EXPECTED_ROUTE_RESPONDER)

    def test_router_empty_messages_scenario(self) -> None:
        """메시지가 비어 있을 때 responder로 안전하게 라우팅되는지 확인."""
        state = self._build_state(query=None)
        self.assertEqual(router_edge(state), _EXPECTED_ROUTE_RESPONDER)

    def test_router_query_scenario(self) -> None:
        """지식 검색이 필요한 질문 시 독립 기대값 standard_rag로 라우팅되는지 확인."""
        state = self._build_state(query="오늘의 업무 보고서 내용을 알려줘.")
        self.assertEqual(router_edge(state), _EXPECTED_ROUTE_STANDARD_RAG)

    def test_router_complex_reasoning_scenario(self) -> None:
        """복잡한 추론이 필요한 질문 시 standard_rag로 라우팅되는지 확인."""
        state = self._build_state(
            query="지난주 판매 데이터를 분석해서 이번주 전략을 세워줘."
        )
        self.assertEqual(router_edge(state), _EXPECTED_ROUTE_STANDARD_RAG)

    def test_router_negative_feedback_below_threshold_scenario(self) -> None:
        """부정 피드백이 임계치 미만일 때는 standard_rag를 유지하는지 확인."""
        state = self._build_state(
            query="프로젝트 A 최신 일정을 알려줘.",
            feedback_history=self._build_negative_feedback_history(
                FALLBACK_THRESHOLD - 1
            ),
        )
        self.assertEqual(router_edge(state), _EXPECTED_ROUTE_STANDARD_RAG)

    def test_router_negative_feedback_fallback_scenario(self) -> None:
        """최근 부정 피드백이 임계치 이상 누적되면 독립 기대값 fallback_search로 라우팅되는지 확인."""
        state = self._build_state(
            query="프로젝트 A 최신 일정을 알려줘.",
            feedback_history=self._build_negative_feedback_history(FALLBACK_THRESHOLD),
        )
        self.assertEqual(router_edge(state), _EXPECTED_ROUTE_FALLBACK_SEARCH)

    # -------------------------------------------------------------------------
    # 2. Node Execution & State Transition Tests (Mock LLM)
    # -------------------------------------------------------------------------
    @patch("backend.agent.chat.nodes.get_chat_service")
    @patch("backend.agent.chat.nodes.search_documents_tool")
    async def test_standard_rag_node_success_with_tool(
        self, mock_tool: MagicMock, mock_get_svc: MagicMock
    ) -> None:
        """standard_rag_node가 내부 검색 도구를 호출하고 기존 문맥과 함께 컨텍스트를 구성하는지 검증."""
        await self._run_and_verify_search_node_success(
            standard_rag_node,
            mock_tool,
            mock_get_svc,
            tool_name=_TOOL_SEARCH_DOCUMENTS,
            query_keyword="업무 보고서",
            tool_context="3/18 업무 보고서: 프로젝트 A 진행 중.",
            existing_search_context="기존 대화 요약 문맥",
            expect_existing_context_retained=True,
        )

    @patch("backend.agent.chat.nodes.get_chat_service")
    @patch("backend.agent.chat.nodes.deep_web_search_tool")
    async def test_fallback_search_node_success_with_tool(
        self, mock_tool: MagicMock, mock_get_svc: MagicMock
    ) -> None:
        """fallback_search_node가 웹 검색 도구를 호출하고 기존 RAG 문맥 오염 없이 결과를 구성하는지 검증."""
        await self._run_and_verify_search_node_success(
            fallback_search_node,
            mock_tool,
            mock_get_svc,
            tool_name=_TOOL_DEEP_WEB_SEARCH,
            query_keyword="최신 AI 트렌드",
            tool_context="외부 검색 요약: 최신 AI 동향 리포트.",
            existing_search_context="이전 실패한 RAG 문맥",
            expect_existing_context_retained=False,
        )

    @patch("backend.agent.chat.nodes.get_chat_service")
    async def test_search_nodes_empty_messages_early_return(
        self, mock_get_svc: MagicMock
    ) -> None:
        """메시지가 비어 있을 때 LLM 호출 없이 초기 상태를 반환하고 입력 상태를 변경하지 않는지 검증."""
        empty_state = self._build_state(query=None)
        state_snapshot = copy.deepcopy(empty_state)
        for node_fn in (standard_rag_node, fallback_search_node):
            result = await node_fn(empty_state)
            self.assertEqual(empty_state, state_snapshot)
            self.assertEqual(result.get("search_context"), "")
            self.assertIn("planner_failed", result)
            self.assertIs(result["planner_failed"], False)
            self.assertEqual(result.get("source_documents"), [])
        mock_get_svc.assert_not_called()

    @patch("backend.agent.chat.nodes.get_chat_service")
    async def test_standard_rag_node_failure_handling(
        self, mock_get_svc: MagicMock
    ) -> None:
        """standard_rag_node 호출 장애 시 Fail-safe가 작동하며 기존 문맥이 보존되는지 검증."""
        await self._run_and_verify_search_node_failure(
            standard_rag_node,
            mock_get_svc,
            side_effect=RuntimeError("API Connection Error"),
            expected_context="보존될 기존 문맥",
            initial_context="보존될 기존 문맥",
        )

    @patch("backend.agent.chat.nodes.get_chat_service")
    async def test_standard_rag_node_llm_setup_failure_handling(
        self, mock_get_svc: MagicMock
    ) -> None:
        """API 키 누락 등으로 _get_llm()이 ValueError를 발생시켜도 파싱 오류로 오인하지 않고 설정 오류 폴백을 반환하는지 검증."""
        await self._run_and_verify_search_node_failure(
            standard_rag_node,
            mock_get_svc,
            get_llm_side_effect=ValueError(
                f"OpenAI API key missing ({_RAW_EXC_SENTINEL})"
            ),
            expected_context="보존될 기존 문맥",
            initial_context="보존될 기존 문맥",
            expected_error_substring=_PLANNER_CONFIG_FAIL_SUBSTRING,
            forbidden_error_substring=_PLANNER_PARSE_FAIL_SUBSTRING,
        )

    @patch("backend.agent.chat.nodes.get_chat_service")
    async def test_standard_rag_node_response_parsing_failure_handling(
        self, mock_get_svc: MagicMock
    ) -> None:
        """LLM 호출 중 ValueError 발생 시 응답 파싱 오류 메시지로 분리 처리되는지 검증."""
        await self._run_and_verify_search_node_failure(
            standard_rag_node,
            mock_get_svc,
            side_effect=ValueError(f"Malformed output ({_RAW_EXC_SENTINEL})"),
            expected_context="보존될 기존 문맥",
            initial_context="보존될 기존 문맥",
            expected_error_substring=_PLANNER_PARSE_FAIL_SUBSTRING,
            forbidden_error_substring=_PLANNER_CONFIG_FAIL_SUBSTRING,
        )

    @patch("backend.agent.chat.nodes.get_chat_service")
    async def test_fallback_search_node_failure_handling(
        self, mock_get_svc: MagicMock
    ) -> None:
        """fallback_search_node 네트워크 장애 시 Fail-safe가 작동하며 오염 없이 빈 문맥을 반환하는지 검증."""
        await self._run_and_verify_search_node_failure(
            fallback_search_node,
            mock_get_svc,
            side_effect=TimeoutError("Request timed out"),
            expected_context="",
            initial_context="격리되어야 할 이전 RAG 문맥",
        )

    @patch("backend.agent.chat.nodes.get_chat_service")
    async def test_fallback_search_node_service_setup_failure_handling(
        self, mock_get_svc: MagicMock
    ) -> None:
        """get_chat_service() 초기화 실패 시에도 fallback_search_node가 폴백을 반환하는지 검증."""
        await self._run_and_verify_search_node_failure(
            fallback_search_node,
            mock_get_svc,
            get_service_side_effect=RuntimeError(
                f"Service init failed ({_RAW_EXC_SENTINEL})"
            ),
            expected_context="",
            initial_context="격리되어야 할 이전 RAG 문맥",
        )

    @patch("backend.agent.chat.nodes.get_chat_service")
    async def test_responder_node_state_transition(
        self, mock_get_svc: MagicMock
    ) -> None:
        """responder_node의 배선, 시스템 프롬프트 컨텍스트 전달 및 입력 상태 불변성 검증."""
        llm_output = "보고서에 따르면 프로젝트 A가 진행 중입니다."
        mock_svc, mock_llm = self._configure_llm_service_mock(
            mock_get_svc, response_content=llm_output
        )

        state = self._build_state(
            query="보고서 알려줘", search_context="프로젝트 A 진행 중."
        )
        state_snapshot = copy.deepcopy(state)
        result = await responder_node(state)

        self.assertEqual(state, state_snapshot)
        mock_svc._get_llm.assert_called_once_with(streaming=True)
        passed_messages = mock_llm.ainvoke.call_args.args[0]
        self.assertIsInstance(passed_messages[0], SystemMessage)
        self.assertIn("프로젝트 A 진행 중.", passed_messages[0].content)
        self.assertIn("responder_failed", result)
        self.assertIs(result["responder_failed"], False)
        self._assert_responder_wiring(result, llm_output)

    @patch("backend.agent.chat.nodes.get_chat_service")
    async def test_responder_node_failure_fallback(
        self, mock_get_svc: MagicMock
    ) -> None:
        """responder_node에서 LLM 호출 예외 발생 시 폴백 문구를 반환하는지 검증."""
        await self._run_and_verify_responder_failure(
            mock_get_svc,
            side_effect=RuntimeError(f"Unexpected model error ({_RAW_EXC_SENTINEL})"),
        )

    @patch("backend.agent.chat.nodes.get_chat_service")
    async def test_responder_node_llm_setup_failure_fallback(
        self, mock_get_svc: MagicMock
    ) -> None:
        """responder_node에서 _get_llm()이 ValueError를 발생시켜도 파싱 오류가 아닌 설정 오류 폴백을 반환하는지 검증."""
        await self._run_and_verify_responder_failure(
            mock_get_svc,
            get_llm_side_effect=ValueError(
                f"OpenAI API key missing ({_RAW_EXC_SENTINEL})"
            ),
            expected_error_substring=_RESPONDER_CONFIG_FAIL_SUBSTRING,
            forbidden_error_substring=_RESPONDER_PARSE_FAIL_SUBSTRING,
        )

    @patch("backend.agent.chat.nodes.get_chat_service")
    async def test_responder_node_response_parsing_failure_fallback(
        self, mock_get_svc: MagicMock
    ) -> None:
        """responder_node에서 LLM 응답 처리 중 ValueError 발생 시 응답 처리 오류 폴백을 반환하는지 검증."""
        await self._run_and_verify_responder_failure(
            mock_get_svc,
            side_effect=ValueError(f"Invalid model output ({_RAW_EXC_SENTINEL})"),
            expected_error_substring=_RESPONDER_PARSE_FAIL_SUBSTRING,
            forbidden_error_substring=_RESPONDER_CONFIG_FAIL_SUBSTRING,
        )

    async def test_stream_events_emits_responder_fallback_before_done(self) -> None:
        """스트리밍 중 responder_node 실패 시 폴백 token, TTFT 기록, 히스토리 저장 및 [DONE] 순서를 검증."""
        chat_svc, mock_history_service = self._build_test_chat_service()
        fallback_text = (
            "죄송합니다, AI 서비스 설정 오류로 인해 답변을 생성할 수 없습니다."
        )

        async def _fallback_only_stream():
            yield {
                "event": "on_chain_end",
                "name": "responder",
                "data": {
                    "output": {
                        "final_answer": fallback_text,
                        "responder_failed": True,
                    }
                },
            }

        mock_agent_graph = MagicMock()
        mock_agent_graph.astream_events = MagicMock(
            return_value=_fallback_only_stream()
        )

        events: List[str] = []
        with patch.object(chat_svc, "_log_ttft_once") as mock_ttft:
            async for sse in chat_svc._process_stream_events(
                agent_graph=mock_agent_graph,
                initial_state={},
                start_time=0.0,
                setup_duration=0.0,
                user_id=_TEST_USER_ID,
                session_id=_TEST_SESSION_ID,
                query="테스트 질의",
            ):
                events.append(sse)

        mock_ttft.assert_called_once()
        token_events = [e for e in events if '"type": "token"' in e]
        done_events = [e for e in events if "[DONE]" in e]
        self.assertEqual(len(token_events), 1)
        self.assertEqual(
            self._parse_sse_payload(token_events[0]),
            {"type": "token", "data": fallback_text},
        )
        self.assertEqual(len(done_events), 1)
        self.assertLess(events.index(token_events[0]), events.index(done_events[0]))

        self.assertEqual(mock_history_service.add_message.call_count, 2)
        user_call, assistant_call = mock_history_service.add_message.call_args_list
        self.assertEqual(user_call.args, (_TEST_SESSION_ID, "user", "테스트 질의"))
        self.assertEqual(
            assistant_call.args, (_TEST_SESSION_ID, "assistant", fallback_text)
        )

    async def test_stream_events_does_not_duplicate_streamed_responder_output(
        self,
    ) -> None:
        """정상 스트리밍 시 청크가 on_chain_end 이전에 발행되고 on_chain_end에서 중복 발행되지 않음을 검증."""
        chat_svc, mock_history_service = self._build_test_chat_service()
        chain_end_yielded = False

        async def _normal_stream():
            nonlocal chain_end_yielded
            chunk = MagicMock()
            chunk.content = "스트리밍 청크 토큰"
            yield {
                "event": "on_chat_model_stream",
                "name": None,
                "data": {"chunk": chunk},
            }
            chain_end_yielded = True
            yield {
                "event": "on_chain_end",
                "name": "responder",
                "data": {
                    "output": {
                        "final_answer": "체인 종료 최종 문자열",
                        "responder_failed": False,
                    }
                },
            }

        mock_agent_graph = MagicMock()
        mock_agent_graph.astream_events = MagicMock(return_value=_normal_stream())

        events_with_phase: List[tuple[str, bool]] = []
        async for sse in chat_svc._process_stream_events(
            agent_graph=mock_agent_graph,
            initial_state={},
            start_time=0.0,
            setup_duration=0.0,
            user_id=_TEST_USER_ID,
            session_id=_TEST_SESSION_ID,
            query="테스트 질의",
        ):
            events_with_phase.append((sse, chain_end_yielded))

        token_entries = [
            (sse, after_chain_end)
            for sse, after_chain_end in events_with_phase
            if '"type": "token"' in sse
        ]
        self.assertEqual(len(token_entries), 1)
        token_sse, emitted_after_chain_end = token_entries[0]
        self.assertFalse(emitted_after_chain_end)
        self.assertEqual(
            self._parse_sse_payload(token_sse),
            {"type": "token", "data": "스트리밍 청크 토큰"},
        )
        assistant_call = mock_history_service.add_message.call_args_list[1]
        self.assertEqual(
            assistant_call.args, (_TEST_SESSION_ID, "assistant", "스트리밍 청크 토큰")
        )

    async def test_stream_events_replaces_partial_chunks_on_responder_fallback(
        self,
    ) -> None:
        """일부 토큰 스트리밍 후 responder가 실패해 폴백을 반환하면 폴백을 발행·저장하고 부분 청크를 완결 답으로 저장하지 않음을 검증."""
        chat_svc, mock_history_service = self._build_test_chat_service()
        fallback_text = "죄송합니다, 예상치 못한 내부 오류가 발생했습니다."

        async def _partial_then_fallback():
            chunk = MagicMock()
            chunk.content = "부분 청크"
            yield {
                "event": "on_chat_model_stream",
                "name": None,
                "data": {"chunk": chunk},
            }
            yield {
                "event": "on_chain_end",
                "name": "responder",
                "data": {
                    "output": {
                        "final_answer": fallback_text,
                        "responder_failed": True,
                    }
                },
            }

        mock_agent_graph = MagicMock()
        mock_agent_graph.astream_events = MagicMock(
            return_value=_partial_then_fallback()
        )

        events: List[str] = []
        async for sse in chat_svc._process_stream_events(
            agent_graph=mock_agent_graph,
            initial_state={},
            start_time=0.0,
            setup_duration=0.0,
            user_id=_TEST_USER_ID,
            session_id=_TEST_SESSION_ID,
            query="테스트 질의",
        ):
            events.append(sse)

        token_events = [e for e in events if '"type": "token"' in e]
        replace_events = [e for e in events if '"type": "replace"' in e]
        self.assertEqual(len(token_events), 1)
        self.assertEqual(len(replace_events), 1)
        self.assertEqual(
            self._parse_sse_payload(token_events[0]),
            {"type": "token", "data": "부분 청크"},
        )
        self.assertEqual(
            self._parse_sse_payload(replace_events[0]),
            {"type": "replace", "data": fallback_text},
        )
        self.assertLess(events.index(token_events[0]), events.index(replace_events[0]))
        assistant_call = mock_history_service.add_message.call_args_list[1]
        self.assertEqual(
            assistant_call.args, (_TEST_SESSION_ID, "assistant", fallback_text)
        )

    async def test_stream_agent_response_emits_responder_fallback(self) -> None:
        """활성 /stream 어댑터(stream_agent_response)가 responder 폴백을 상황에 맞게 TokenChunk/ReplaceChunk로 발행하고 정상 스트림은 중복 발행하지 않는지 검증."""
        from langchain_core.runnables import RunnableConfig  # type: ignore[import]

        from backend.agent.streaming import (  # type: ignore[import, import-untyped, reportMissingImports]
            stream_agent_response,
        )
        from backend.schemas.streaming import (  # type: ignore[import, import-untyped, reportMissingImports]
            DoneChunk,
            ReplaceChunk,
            TokenChunk,
        )

        fallback_text = (
            "죄송합니다, AI 서비스 설정 오류로 인해 답변을 생성할 수 없습니다."
        )
        config = RunnableConfig(configurable={"thread_id": _TEST_SESSION_ID})

        async def _fallback_graph(*_args: Any, **_kwargs: Any):
            yield {
                "event": "on_chain_end",
                "name": "responder",
                "data": {
                    "output": {
                        "final_answer": fallback_text,
                        "responder_failed": True,
                    }
                },
            }

        mock_graph = MagicMock()
        mock_graph.astream_events = MagicMock(side_effect=_fallback_graph)

        chunks = [c async for c in stream_agent_response(mock_graph, {}, config)]
        self.assertEqual(len(chunks), 2)
        first_chunk = chunks[0]
        assert isinstance(first_chunk, TokenChunk)
        self.assertEqual(first_chunk.data, fallback_text)
        self.assertIsInstance(chunks[1], DoneChunk)

        async def _normal_graph(*_args: Any, **_kwargs: Any):
            chunk = MagicMock()
            chunk.content = "정상 청크"
            yield {
                "event": "on_chat_model_stream",
                "name": None,
                "data": {"chunk": chunk},
            }
            yield {
                "event": "on_chain_end",
                "name": "responder",
                "data": {
                    "output": {
                        "final_answer": "정상 청크",
                        "responder_failed": False,
                    }
                },
            }

        mock_graph.astream_events = MagicMock(side_effect=_normal_graph)
        normal_chunks = [c async for c in stream_agent_response(mock_graph, {}, config)]
        self.assertEqual(len(normal_chunks), 2)
        first_normal = normal_chunks[0]
        assert isinstance(first_normal, TokenChunk)
        self.assertEqual(first_normal.data, "정상 청크")
        self.assertIsInstance(normal_chunks[1], DoneChunk)

        async def _partial_then_fallback_graph(*_args: Any, **_kwargs: Any):
            chunk = MagicMock()
            chunk.content = "부분 청크"
            yield {
                "event": "on_chat_model_stream",
                "name": None,
                "data": {"chunk": chunk},
            }
            yield {
                "event": "on_chain_end",
                "name": "responder",
                "data": {
                    "output": {
                        "final_answer": fallback_text,
                        "responder_failed": True,
                    }
                },
            }

        mock_graph.astream_events = MagicMock(side_effect=_partial_then_fallback_graph)
        partial_fallback_chunks = [
            c async for c in stream_agent_response(mock_graph, {}, config)
        ]
        self.assertEqual(len(partial_fallback_chunks), 3)
        first_partial_chunk = partial_fallback_chunks[0]
        assert isinstance(first_partial_chunk, TokenChunk)
        self.assertEqual(first_partial_chunk.data, "부분 청크")
        second_chunk = partial_fallback_chunks[1]
        assert isinstance(second_chunk, ReplaceChunk)
        self.assertEqual(second_chunk.data, fallback_text)
        self.assertIsInstance(partial_fallback_chunks[2], DoneChunk)

    async def test_save_chat_history_repairs_orphaned_user_turn_on_retry(self) -> None:
        """O(1) 턴 상태 조회로 고아 턴을 식별해 전체 히스토리 스캔 없이 누락된 assistant 메시지만 복구 저장하는지 검증."""
        from backend.api.models import (  # type: ignore[import, import-untyped, reportMissingImports]
            ChatMessage,
        )

        orphaned_user_msg = ChatMessage(
            role="user",
            content="테스트 질의",
            timestamp=_TEST_FEEDBACK_TS,
            message_id=None,
            turn_id="turn-orphan-001",
        )
        chat_svc, mock_history_service = self._build_test_chat_service(
            existing_history=[orphaned_user_msg]
        )

        repaired = await chat_svc._save_chat_history(
            session_id=_TEST_SESSION_ID,
            query="테스트 질의",
            full_content="복구된 어시스턴트 응답",
            message_id="msg-orphan-001",
            turn_id="turn-orphan-001",
        )

        self.assertIs(repaired, True)
        mock_history_service.get_turn_commit_state.assert_awaited_once_with(
            _TEST_SESSION_ID,
            turn_id="turn-orphan-001",
            message_id="msg-orphan-001",
        )
        mock_history_service.get_history.assert_not_awaited()
        mock_history_service.add_message.assert_called_once_with(
            _TEST_SESSION_ID,
            "assistant",
            "복구된 어시스턴트 응답",
            message_id="msg-orphan-001",
            turn_id="turn-orphan-001",
            user_id=None,
        )

    async def test_save_chat_history_serializes_concurrent_orphaned_turn_repairs(
        self,
    ) -> None:
        """동일 고아 턴에 대한 동시 재시도가 락으로 직렬화되어 assistant 응답이 1회만 저장되는지 검증."""
        from backend.api.models import (  # type: ignore[import, import-untyped, reportMissingImports]
            ChatMessage,
        )

        stored_messages: List[ChatMessage] = [
            ChatMessage(
                role="user",
                content="동시 재시도 질의",
                timestamp=_TEST_FEEDBACK_TS,
                message_id=None,
                turn_id="turn-concurrent-001",
            )
        ]
        chat_svc, mock_history_service = self._build_test_chat_service()

        async def _get_turn_commit_state(
            session_id: str,
            turn_id: Optional[str] = None,
            message_id: Optional[str] = None,
        ) -> tuple[bool, bool]:
            await asyncio.sleep(0)
            user_saved = any(
                m.role == "user" and turn_id and m.turn_id == turn_id
                for m in stored_messages
            )
            assistant_saved = any(
                (m.role == "assistant" and turn_id and m.turn_id == turn_id)
                or (message_id and m.message_id == message_id)
                for m in stored_messages
            )
            return user_saved, assistant_saved

        async def _add_message(
            session_id: str,
            role: str,
            content: str,
            *,
            message_id: Optional[str] = None,
            turn_id: Optional[str] = None,
            user_id: Optional[str] = None,
        ) -> bool:
            await asyncio.sleep(0)
            stored_messages.append(
                ChatMessage(
                    role=role,
                    content=content,
                    timestamp=_TEST_FEEDBACK_TS,
                    message_id=message_id,
                    turn_id=turn_id,
                )
            )
            return True

        mock_history_service.get_turn_commit_state = AsyncMock(
            side_effect=_get_turn_commit_state
        )
        mock_history_service.add_message = AsyncMock(side_effect=_add_message)

        results = await asyncio.gather(
            chat_svc._save_chat_history(
                session_id=_TEST_SESSION_ID,
                query="동시 재시도 질의",
                full_content="동시 복구 답변",
                message_id="msg-concurrent-001",
                turn_id="turn-concurrent-001",
            ),
            chat_svc._save_chat_history(
                session_id=_TEST_SESSION_ID,
                query="동시 재시도 질의",
                full_content="동시 복구 답변",
                message_id="msg-concurrent-001",
                turn_id="turn-concurrent-001",
            ),
        )

        self.assertEqual(sorted(results), [False, True])
        self.assertEqual(len(stored_messages), 2)
        self.assertEqual(mock_history_service.add_message.await_count, 1)

    async def test_save_chat_history_derives_deterministic_turn_id_from_message_id(
        self,
    ) -> None:
        """turn_id 없이 message_id만 전달된 멀티 워커 동시 재시도에서도 결정론적 turn_id로 user 중복 저장을 차단하는지 검증."""
        from backend.api.models import (  # type: ignore[import, import-untyped, reportMissingImports]
            ChatMessage,
        )

        stored_messages: List[ChatMessage] = []
        dedup_tokens: set[str] = set()
        lookup_barrier = asyncio.Barrier(2)

        async def _get_turn_commit_state(
            session_id: str,
            turn_id: Optional[str] = None,
            message_id: Optional[str] = None,
        ) -> tuple[bool, bool]:
            # 두 워커가 모두 초기 상태 조회를 마친 뒤 동시에 쓰기로 진입하도록 동기화
            await lookup_barrier.wait()
            user_saved = bool(turn_id and f"turn:user:{turn_id}" in dedup_tokens)
            assistant_saved = bool(
                (turn_id and f"turn:assistant:{turn_id}" in dedup_tokens)
                or (message_id and f"msg:{message_id}" in dedup_tokens)
            )
            return user_saved, assistant_saved

        async def _add_message(
            session_id: str,
            role: str,
            content: str,
            *,
            message_id: Optional[str] = None,
            turn_id: Optional[str] = None,
            user_id: Optional[str] = None,
        ) -> bool:
            if message_id and f"msg:{message_id}" in dedup_tokens:
                return False
            if turn_id and f"turn:{role}:{turn_id}" in dedup_tokens:
                return False
            if message_id:
                dedup_tokens.add(f"msg:{message_id}")
            if turn_id:
                dedup_tokens.add(f"turn:{role}:{turn_id}")
            stored_messages.append(
                ChatMessage(
                    role=role,
                    content=content,
                    timestamp=_TEST_FEEDBACK_TS,
                    message_id=message_id,
                    turn_id=turn_id,
                )
            )
            return True

        # 서로 다른 두 워커(별도 ChatService 인스턴스) 시뮬레이션
        svc_worker_1, hist_1 = self._build_test_chat_service()
        svc_worker_2, hist_2 = self._build_test_chat_service()
        for hist in (hist_1, hist_2):
            hist.get_turn_commit_state = AsyncMock(side_effect=_get_turn_commit_state)
            hist.add_message = AsyncMock(side_effect=_add_message)

        r1, r2 = await asyncio.gather(
            svc_worker_1._save_chat_history(
                session_id=_TEST_SESSION_ID,
                query="공유 메시지 질의",
                full_content="공유 메시지 응답",
                message_id="msg-shared-001",
                turn_id=None,
                user_id="test-user",
            ),
            svc_worker_2._save_chat_history(
                session_id=_TEST_SESSION_ID,
                query="공유 메시지 질의",
                full_content="공유 메시지 응답",
                message_id="msg-shared-001",
                turn_id=None,
                user_id="test-user",
            ),
        )

        self.assertEqual(sorted([r1, r2]), [False, True])
        self.assertEqual(len(stored_messages), 2)
        self.assertEqual([m.role for m in stored_messages], ["user", "assistant"])
        import uuid

        expected_turn_id = str(
            uuid.uuid5(uuid.NAMESPACE_OID, f"{_TEST_SESSION_ID}:msg-shared-001")
        )
        other_turn_id = str(
            uuid.uuid5(uuid.NAMESPACE_OID, f"{_TEST_SESSION_ID}:msg-other-002")
        )
        self.assertEqual(stored_messages[0].turn_id, expected_turn_id)
        self.assertEqual(stored_messages[1].turn_id, expected_turn_id)
        self.assertNotEqual(expected_turn_id, other_turn_id)

    async def test_save_chat_history_whitespace_aliases_share_lock_and_turn_id(
        self,
    ) -> None:
        """공백이 포함된 session_id 별칭과 정규 ID가 동일한 턴 락 및 파생 turn_id를 공유하는지 검증."""
        import uuid

        chat_svc, mock_history_service = self._build_test_chat_service()
        stored: List[str] = []

        async def _get_turn_commit_state(
            session_id: str,
            turn_id: Optional[str] = None,
            message_id: Optional[str] = None,
        ):
            self.assertEqual(session_id, _TEST_SESSION_ID)
            return (len(stored) >= 1, len(stored) >= 2)

        async def _add_message(
            session_id: str,
            role: str,
            content: str,
            *,
            message_id: Optional[str] = None,
            turn_id: Optional[str] = None,
            user_id: Optional[str] = None,
        ) -> bool:
            self.assertEqual(session_id, _TEST_SESSION_ID)
            await asyncio.sleep(0.01)
            stored.append(f"{role}:{turn_id}")
            return True

        mock_history_service.get_turn_commit_state = AsyncMock(
            side_effect=_get_turn_commit_state
        )
        mock_history_service.add_message = AsyncMock(side_effect=_add_message)

        lock_raw = chat_svc._get_turn_lock(f"  {_TEST_SESSION_ID}  ", "msg-alias-1")
        lock_clean = chat_svc._get_turn_lock(_TEST_SESSION_ID, "msg-alias-1")
        self.assertIs(lock_raw, lock_clean)

        r1, r2 = await asyncio.gather(
            chat_svc._save_chat_history(
                session_id=f"  {_TEST_SESSION_ID}  ",
                query="별칭 질의",
                full_content="별칭 응답",
                message_id="msg-alias-1",
                turn_id=None,
                user_id="user-1",
            ),
            chat_svc._save_chat_history(
                session_id=_TEST_SESSION_ID,
                query="별칭 질의",
                full_content="별칭 응답",
                message_id="msg-alias-1",
                turn_id=None,
                user_id="user-1",
            ),
        )
        self.assertEqual(sorted([r1, r2]), [False, True])
        expected_turn = str(
            uuid.uuid5(uuid.NAMESPACE_OID, f"{_TEST_SESSION_ID}:msg-alias-1")
        )
        self.assertEqual(
            stored, [f"user:{expected_turn}", f"assistant:{expected_turn}"]
        )

    async def test_chat_history_service_full_history_and_atomic_dedup(self) -> None:
        """ChatHistoryService의 limit 검증, limit=None 전체 조회, 백필 중복방지, ZSET 복구 및 원자적 소유권/삭제를 검증."""
        import hashlib

        from backend.services.chat_history_service import (  # type: ignore[import, import-untyped, reportMissingImports]
            _ATOMIC_ADD_MESSAGE_LUA,
            _ATOMIC_CLAIM_SESSION_OWNER_LUA,
            _ATOMIC_CLEANUP_EMPTY_SESSION_LUA,
            _ATOMIC_CLEAR_HISTORY_LUA,
            _ATOMIC_COMMIT_MIGRATED_FEEDBACK_LUA,
            _ATOMIC_COMMIT_MIGRATED_HISTORY_LUA,
            _ATOMIC_COMMIT_USER_ZSET_BATCH_LUA,
            _ATOMIC_FINALIZE_LEGACY_META_LUA,
            _ATOMIC_MIGRATE_EMPTY_HIST_DEDUP_LUA,
            _ATOMIC_MIGRATE_META_CHECK_LUA,
            _ATOMIC_NORMALIZE_META_OWNER_LUA,
            _ATOMIC_STAGE_HASH_CHUNK_LUA,
            _ATOMIC_STAGE_LIST_CHUNK_LUA,
            _ATOMIC_TOUCH_SESSION_LUA,
            _ATOMIC_UPDATE_SESSION_META_LUA,
            _ATOMIC_ZSET_PROMOTE_MAX_LUA,
            _MAX_EPOCH_TS,
            _MIN_EPOCH_TS,
            ChatHistoryService,
        )

        history_svc = ChatHistoryService()
        redis_lists: Dict[str, List[str]] = {}
        redis_sets: Dict[str, set[str]] = {}
        redis_kv: Dict[str, str] = {}
        redis_ttls: Dict[str, Optional[int]] = {}
        redis_zsets: Dict[str, Dict[str, float]] = {}
        redis_hashes: Dict[str, Dict[str, str]] = {}

        def _key_type(key: str) -> str:
            if key in redis_lists:
                return "list"
            if key in redis_sets:
                return "set"
            if key in redis_kv:
                return "string"
            if key in redis_zsets:
                return "zset"
            if key in redis_hashes:
                return "hash"
            return "none"

        def _epoch_to_iso_py(ts: float) -> Optional[str]:
            if ts < _MIN_EPOCH_TS or ts > _MAX_EPOCH_TS:
                return None
            return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()

        async def _llen(key: str) -> int:
            return len(redis_lists.get(key, []))

        async def _lrange(key: str, start: int, end: int) -> List[str]:
            items = redis_lists.get(key, [])
            if not items:
                return []
            if start == 0 and end == -1:
                return list(items)
            if start < 0:
                return list(items[start:])
            return list(items[start : end + 1 if end >= 0 else None])

        async def _exists(key: str) -> int:
            return int(
                key in redis_lists
                or key in redis_sets
                or key in redis_kv
                or key in redis_zsets
                or key in redis_hashes
            )

        async def _sismember(key: str, member: str) -> int:
            return 1 if member in redis_sets.get(key, set()) else 0

        async def _rpush(key: str, *values: str) -> int:
            lst = redis_lists.setdefault(key, [])
            lst.extend(values)
            return len(lst)

        async def _delete(*keys: str) -> int:
            removed = 0
            for k in keys:
                for store in (
                    redis_lists,
                    redis_sets,
                    redis_kv,
                    redis_ttls,
                    redis_zsets,
                    redis_hashes,
                ):
                    if k in store:
                        store.pop(k, None)
                        removed += 1
            return removed

        async def _get(key: str) -> Optional[str]:
            return redis_kv.get(key)

        async def _set(key: str, value: str) -> bool:
            redis_kv[key] = value
            return True

        async def _zscore(key: str, member: str) -> Optional[float]:
            return redis_zsets.get(key, {}).get(member)

        async def _zadd(key: str, mapping: Dict[str, float]) -> int:
            z = redis_zsets.setdefault(key, {})
            z.update(mapping)
            return len(mapping)

        async def _eval(script: str, numkeys: int, *args: Any) -> Any:
            if script == _ATOMIC_ADD_MESSAGE_LUA:
                self.assertEqual(numkeys, 4)
                hist_key, dedup_key, meta_key, zset_key = args[:4]
                (
                    payload_json,
                    ttl_str,
                    role,
                    turn_id,
                    message_id,
                    tail_limit_str,
                    expected_user_id,
                    now_iso,
                    score_str,
                    sid,
                ) = args[4:14]
                if _key_type(hist_key) not in ("none", "list"):
                    return -4
                if _key_type(dedup_key) not in ("none", "set"):
                    return -4
                if _key_type(meta_key) not in ("none", "string"):
                    return -4
                if not expected_user_id:
                    return -3
                if expected_user_id and _key_type(zset_key) not in ("none", "zset"):
                    return -4
                has_zscore = bool(sid and sid in redis_zsets.get(zset_key, {}))
                history_exists = hist_key in redis_lists
                existing_meta_raw = redis_kv.get(meta_key)
                meta_obj: Optional[Dict[str, Any]] = None
                existing_meta_score = 0.0
                if existing_meta_raw:
                    try:
                        decoded_meta = json.loads(existing_meta_raw)
                    except ValueError:
                        return -2
                    if not isinstance(decoded_meta, dict):
                        return -2
                    meta_obj = decoded_meta
                    if "user_id" in meta_obj and meta_obj["user_id"] is not None:
                        raw_uid = meta_obj["user_id"]
                        if not isinstance(raw_uid, str) or not raw_uid.strip():
                            return -2
                        stored_owner = raw_uid.strip()
                        if stored_owner != expected_user_id:
                            return -3
                        meta_obj["user_id"] = stored_owner
                    elif "user_id" in meta_obj and meta_obj["user_id"] is None:
                        return -2
                    elif not has_zscore:
                        return -3
                    ts_val_m = 0.0
                    iso_val_m = 0.0
                    if (
                        "last_active_ts" in meta_obj
                        and meta_obj["last_active_ts"] is not None
                    ):
                        raw_ts = meta_obj["last_active_ts"]
                        if isinstance(raw_ts, bool) or not isinstance(
                            raw_ts, (int, float)
                        ):
                            return -5
                        ts_val_m = float(raw_ts)
                    if (
                        "last_active_at" in meta_obj
                        and meta_obj["last_active_at"] is not None
                    ):
                        raw_at = meta_obj["last_active_at"]
                        if not isinstance(raw_at, str) or not raw_at.strip():
                            return -5
                        try:
                            iso_val_m = datetime.fromisoformat(
                                raw_at.strip()
                            ).timestamp()
                        except ValueError:
                            return -5
                    existing_meta_score = max(ts_val_m, iso_val_m)
                elif history_exists and not has_zscore:
                    return -3
                tail_limit = int(tail_limit_str)
                dedup_exists = dedup_key in redis_sets
                dedup_set = redis_sets.get(dedup_key, set())
                if message_id and f"msg:{message_id}" in dedup_set:
                    return 0
                if turn_id and f"turn:{role}:{turn_id}" in dedup_set:
                    return 0
                if turn_id or message_id:
                    scan_items = (
                        redis_lists.get(hist_key, [])[-tail_limit:]
                        if dedup_exists
                        else redis_lists.get(hist_key, [])
                    )
                    dup_found = False
                    for raw in scan_items:
                        msg = json.loads(raw)
                        if not dedup_exists:
                            dedup_set = redis_sets.setdefault(dedup_key, set())
                            if msg.get("message_id"):
                                dedup_set.add(f"msg:{msg['message_id']}")
                            if msg.get("turn_id") and msg.get("role"):
                                dedup_set.add(f"turn:{msg['role']}:{msg['turn_id']}")
                        if (message_id and msg.get("message_id") == message_id) or (
                            turn_id
                            and msg.get("role") == role
                            and msg.get("turn_id") == turn_id
                        ):
                            dup_found = True
                    if dup_found:
                        dedup_set = redis_sets.setdefault(dedup_key, set())
                        if message_id:
                            dedup_set.add(f"msg:{message_id}")
                        if turn_id:
                            dedup_set.add(f"turn:{role}:{turn_id}")
                        return 0
                if (
                    (not meta_obj or meta_obj.get("user_id") is None)
                    and expected_user_id
                    and sid
                ):
                    score_val = float(score_str)
                    existing_zscore = float(redis_zsets.get(zset_key, {}).get(sid, 0.0))
                    claim_score = max(existing_zscore, existing_meta_score, score_val)
                    claim_meta: Dict[str, Any] = (
                        dict(meta_obj)
                        if meta_obj is not None
                        else {
                            "session_id": sid,
                            "created_at": now_iso,
                            "ephemeral_claim": True,
                        }
                    )
                    claim_meta.setdefault("session_id", sid)
                    claim_meta.setdefault("created_at", now_iso)
                    claim_meta["user_id"] = expected_user_id
                    claim_meta["last_active_ts"] = claim_score
                    claim_meta["last_active_at"] = (
                        now_iso
                        if claim_score == score_val and now_iso
                        else _epoch_to_iso_py(claim_score)
                    )
                    redis_kv[meta_key] = json.dumps(claim_meta, ensure_ascii=False)
                    redis_ttls[meta_key] = int(ttl_str)
                    redis_zsets.setdefault(zset_key, {})[sid] = claim_score
                redis_lists.setdefault(hist_key, []).append(payload_json)
                if message_id:
                    redis_sets.setdefault(dedup_key, set()).add(f"msg:{message_id}")
                if turn_id:
                    redis_sets.setdefault(dedup_key, set()).add(
                        f"turn:{role}:{turn_id}"
                    )
                return 1
            if script == _ATOMIC_TOUCH_SESSION_LUA:
                self.assertEqual(numkeys, 3)
                hist_key, meta_key, zset_key = args[:3]
                (
                    req_hist,
                    sid,
                    uid,
                    now_iso,
                    preview_str,
                    has_preview,
                    ttl_str,
                    score_str,
                    force_name,
                    has_force_name,
                    expected_zset_owner,
                    preserve_existing_fields,
                ) = args[3:15]
                if _key_type(hist_key) not in ("none", "list"):
                    return -4
                if _key_type(meta_key) not in ("none", "string"):
                    return -4
                if expected_zset_owner and _key_type(zset_key) not in ("none", "zset"):
                    return -4
                if req_hist == "1" and hist_key not in redis_lists:
                    return 0
                meta: Dict[str, Any] = {}
                is_new_meta = True
                existing_raw = redis_kv.get(meta_key)
                if existing_raw:
                    try:
                        decoded = json.loads(existing_raw)
                    except ValueError:
                        return -2
                    if not isinstance(decoded, dict):
                        return -2
                    meta = decoded
                    is_new_meta = False
                if "user_id" in meta:
                    raw_owner = meta["user_id"]
                    if not isinstance(raw_owner, str) or not raw_owner.strip():
                        return -2
                    current_owner = raw_owner.strip()
                else:
                    current_owner = ""
                if not uid:
                    return -3
                if current_owner and current_owner != uid:
                    return -3
                eff_uid = current_owner or uid
                if eff_uid != expected_zset_owner:
                    return -1
                has_zscore = bool(eff_uid and sid in redis_zsets.get(zset_key, {}))
                existing_zscore = (
                    float(redis_zsets.get(zset_key, {}).get(sid, 0.0))
                    if has_zscore
                    else 0.0
                )
                if (
                    not current_owner
                    and (not is_new_meta or hist_key in redis_lists)
                    and not has_zscore
                ):
                    return -3
                ts_val_m = 0.0
                iso_val_m = 0.0
                if "last_active_ts" in meta and meta["last_active_ts"] is not None:
                    raw_ts = meta["last_active_ts"]
                    if isinstance(raw_ts, bool) or not isinstance(raw_ts, (int, float)):
                        return -5
                    ts_val_m = float(raw_ts)
                if "last_active_at" in meta and meta["last_active_at"] is not None:
                    raw_at = meta["last_active_at"]
                    if not isinstance(raw_at, str) or not raw_at.strip():
                        return -5
                    try:
                        iso_val_m = datetime.fromisoformat(raw_at.strip()).timestamp()
                    except ValueError:
                        return -5
                meta_score = max(ts_val_m, iso_val_m)
                was_ephemeral_claim = meta.get("ephemeral_claim") is True
                meta.pop("ephemeral_claim", None)
                meta.setdefault("session_id", sid)
                meta.setdefault("created_at", now_iso)
                baseline_score = max(meta_score, existing_zscore)
                score_val = float(score_str)
                is_newer = (
                    is_new_meta and not has_zscore
                ) or score_val > baseline_score
                max_score = max(baseline_score, score_val)
                meta["last_active_ts"] = max_score
                meta["last_active_at"] = (
                    now_iso
                    if max_score == score_val and now_iso
                    else _epoch_to_iso_py(max_score)
                )
                is_preview_missing = not meta.get("preview")
                if has_preview == "1":
                    if preserve_existing_fields == "1":
                        if is_preview_missing:
                            meta["preview"] = preview_str
                    elif (
                        is_newer
                        or (was_ephemeral_claim and is_preview_missing)
                        or is_preview_missing
                    ):
                        meta["preview"] = preview_str
                if has_force_name == "1":
                    if preserve_existing_fields == "1":
                        if not meta.get("name"):
                            meta["name"] = force_name
                    else:
                        meta["name"] = force_name
                if eff_uid:
                    meta["user_id"] = eff_uid
                redis_kv[meta_key] = json.dumps(meta, ensure_ascii=False)
                redis_ttls[meta_key] = int(ttl_str)
                if eff_uid:
                    redis_zsets.setdefault(zset_key, {})[sid] = max_score
                return 1
            if script == _ATOMIC_CLEAR_HISTORY_LUA:
                self.assertEqual(numkeys, 7)
                (
                    hist_key,
                    dedup_key,
                    meta_key,
                    explicit_zset_key,
                    meta_zset_key,
                    gen_key,
                    compat_key,
                ) = args[:7]
                sid, explicit_uid, expected_meta_uid = args[7:10]
                meta_raw = redis_kv.get(meta_key)
                if meta_raw:
                    meta = json.loads(meta_raw)
                    if isinstance(meta, dict) and isinstance(meta.get("user_id"), str):
                        latest_owner = meta["user_id"].strip()
                        if latest_owner and latest_owner not in (
                            expected_meta_uid,
                            explicit_uid,
                        ):
                            return 0
                        if latest_owner and latest_owner == expected_meta_uid:
                            redis_zsets.get(meta_zset_key, {}).pop(sid, None)
                if explicit_uid:
                    redis_zsets.get(explicit_zset_key, {}).pop(sid, None)
                current_generation = redis_kv.get(gen_key, "0")
                try:
                    redis_kv[gen_key] = str(int(current_generation) + 1)
                except ValueError:
                    redis_kv[compat_key] = f"{current_generation}|1"
                    redis_kv[gen_key] = "2"
                redis_ttls[gen_key] = None
                redis_ttls[compat_key] = None
                redis_lists.pop(hist_key, None)
                redis_sets.pop(dedup_key, None)
                redis_kv.pop(meta_key, None)
                return 1
            if script == _ATOMIC_CLEANUP_EMPTY_SESSION_LUA:
                self.assertEqual(numkeys, 3)
                self.assertIn("cjson.null", script)
                self.assertIn('meta["ephemeral_claim"] ~= true', script)
                hist_key, meta_key, zset_key = args[:3]
                sid, caller_uid = args[3:5]
                if hist_key in redis_lists:
                    return 0
                meta_raw = redis_kv.get(meta_key)
                if not meta_raw:
                    return 0
                cjson_null = object()
                meta = json.loads(
                    meta_raw,
                    parse_constant=None,
                )
                # JSON "preview": null을 Python None이 아닌 cjson.null 센티널로 구분
                has_preview_key = "preview" in meta
                preview_val = (
                    cjson_null
                    if (has_preview_key and meta["preview"] is None)
                    else meta.get("preview")
                )
                raw_meta_uid = meta.get("user_id")
                stored_uid = (
                    raw_meta_uid.strip() if isinstance(raw_meta_uid, str) else ""
                )
                if (
                    not stored_uid
                    or stored_uid != caller_uid
                    or meta.get("ephemeral_claim") is not True
                    or (preview_val is not None and preview_val is not cjson_null)
                ):
                    return 0
                redis_kv.pop(meta_key, None)
                redis_zsets.get(zset_key, {}).pop(sid, None)
                return 1
            if script == _ATOMIC_UPDATE_SESSION_META_LUA:
                self.assertEqual(numkeys, 1)
                self.assertIn("KEEPTTL", script)
                self.assertIn('string.match(raw, "^%s*{")', script)
                meta_key = args[0]
                new_name, clear_ephemeral, preserve_ttl, ttl_str = args[1:5]
                meta_raw_val = redis_kv.get(meta_key)
                if not meta_raw_val:
                    return 0
                meta = json.loads(meta_raw_val)
                if not isinstance(meta, dict):
                    return 0
                if new_name:
                    meta["name"] = new_name
                if clear_ephemeral == "1":
                    meta.pop("ephemeral_claim", None)
                redis_kv[meta_key] = json.dumps(meta, ensure_ascii=False)
                existing_ttl = redis_ttls.get(meta_key)
                if (
                    preserve_ttl == "1"
                    and existing_ttl is not None
                    and existing_ttl >= 0
                ):
                    redis_ttls[meta_key] = existing_ttl
                else:
                    redis_ttls[meta_key] = int(ttl_str)
                return 1
            if script == _ATOMIC_CLAIM_SESSION_OWNER_LUA:
                self.assertEqual(numkeys, 3)
                meta_key, zset_key, hist_key = args[0], args[1], args[2]
                caller_uid, meta_json, ttl_str, sid, score_str, now_iso = args[3:9]
                if not caller_uid:
                    return 0
                if (
                    _key_type(meta_key) not in ("none", "string")
                    or _key_type(zset_key) not in ("none", "zset")
                    or _key_type(hist_key) not in ("none", "list")
                ):
                    return -4
                score_val = float(score_str)
                has_z = sid in redis_zsets.get(zset_key, {})
                existing_z = float(redis_zsets.get(zset_key, {}).get(sid, 0.0))
                existing_raw = redis_kv.get(meta_key)
                if not existing_raw:
                    if hist_key in redis_lists and not has_z:
                        return 0
                    claim_score = max(existing_z, score_val)
                    iso_val = _epoch_to_iso_py(claim_score)
                    if not iso_val:
                        return -5
                    init_meta = json.loads(meta_json)
                    init_meta["last_active_ts"] = claim_score
                    init_meta["last_active_at"] = (
                        now_iso if claim_score == score_val and now_iso else iso_val
                    )
                    redis_kv[meta_key] = json.dumps(init_meta, ensure_ascii=False)
                    redis_ttls[meta_key] = int(ttl_str)
                    redis_zsets.setdefault(zset_key, {})[sid] = claim_score
                    return 1
                try:
                    meta = json.loads(existing_raw)
                except ValueError:
                    return 0
                if not isinstance(meta, dict):
                    return 0
                if "user_id" not in meta:
                    if not has_z:
                        return 0
                    claim_score = max(existing_z, score_val)
                    iso_val = _epoch_to_iso_py(claim_score)
                    if not iso_val:
                        return -5
                    meta["user_id"] = caller_uid
                    meta.setdefault("session_id", sid)
                    meta.setdefault("created_at", now_iso)
                    meta["last_active_ts"] = claim_score
                    meta["last_active_at"] = (
                        now_iso if claim_score == score_val and now_iso else iso_val
                    )
                    redis_kv[meta_key] = json.dumps(meta, ensure_ascii=False)
                    redis_ttls[meta_key] = int(ttl_str)
                    redis_zsets.setdefault(zset_key, {})[sid] = claim_score
                    return 1
                if not isinstance(meta.get("user_id"), str):
                    return 0
                stored_uid = meta["user_id"].strip()
                return 1 if stored_uid and stored_uid == caller_uid else 0

            def _list_digest_py(list_key: str) -> str:
                items = redis_lists.get(list_key, [])
                if not items:
                    return "0:"
                acc = str(len(items))
                for v in items:
                    acc = hashlib.sha1(f"{acc}\x00{v}".encode("utf-8")).hexdigest()
                return acc

            def _hash_digest_py(hash_key: str) -> str:
                h = redis_hashes.get(hash_key, {})
                if not h:
                    return "0:"
                acc = str(len(h))
                for k, v in sorted(h.items()):
                    acc = hashlib.sha1(
                        f"{acc}\x00{k}\x00{v}".encode("utf-8")
                    ).hexdigest()
                return acc

            def _verify_mig_owner_py(
                raw_meta_k: str,
                clean_meta_k: str,
                raw_z_k: str,
                clean_z_k: str,
                exp_own: str,
                r_sid: str,
                c_sid: str,
                allow_missing_zset_proof: bool = False,
            ) -> int:
                owners: List[str] = []
                for mk in (raw_meta_k, clean_meta_k):
                    mv = redis_kv.get(mk)
                    if not mv:
                        owners.append("")
                        continue
                    try:
                        mo = json.loads(mv)
                    except ValueError:
                        return -2
                    if not isinstance(mo, dict):
                        return -2
                    if "user_id" in mo:
                        if (
                            not isinstance(mo["user_id"], str)
                            or not mo["user_id"].strip()
                        ):
                            return -2
                        owners.append(mo["user_id"].strip())
                    else:
                        owners.append("")
                r_own, c_own = owners
                if not exp_own:
                    return -7
                if (
                    (c_own and r_own and c_own != r_own)
                    or (r_own and r_own != exp_own)
                    or (c_own and c_own != exp_own)
                ):
                    return -7
                if not r_own:
                    has_zp = any(
                        sk
                        and (
                            sk in redis_zsets.get(raw_z_k, {})
                            or sk in redis_zsets.get(clean_z_k, {})
                        )
                        for sk in (r_sid, c_sid)
                    )
                    if not has_zp and not allow_missing_zset_proof:
                        return -7
                return 1

            if script == _ATOMIC_STAGE_LIST_CHUNK_LUA:
                self.assertEqual(numkeys, 1)
                temp_k = args[0]
                ttl_s = int(args[1])
                lst = redis_lists.setdefault(temp_k, [])
                lst.extend(args[2:])
                if lst:
                    redis_ttls[temp_k] = ttl_s
                return 1
            if script == _ATOMIC_STAGE_HASH_CHUNK_LUA:
                self.assertEqual(numkeys, 1)
                temp_k = args[0]
                ttl_s = int(args[1])
                h = redis_hashes.setdefault(temp_k, {})
                for idx in range(2, len(args), 2):
                    h[args[idx]] = args[idx + 1]
                if h:
                    redis_ttls[temp_k] = ttl_s
                return 1

            def _detect_clear_conflict_py(
                gen_k: str,
                compat_k: str,
                exp_tok: str,
                had_meta_f: str,
                had_hist_f: str,
                had_zset_f: str,
                clean_meta_k: str,
                clean_hist_k: str,
                clean_zset_k: str,
                clean_sid_v: str,
                exp_own: str,
                synth_tok: str,
                ttl_val: int,
            ) -> bool:
                cur_tok = redis_kv.get(gen_k) or ""
                if cur_tok != exp_tok:
                    if redis_kv.get(compat_k) != f"{exp_tok}|{cur_tok}":
                        return True
                older_cleared = (
                    (had_meta_f == "1" and clean_meta_k not in redis_kv)
                    or (had_hist_f == "1" and clean_hist_k not in redis_lists)
                    or (
                        had_zset_f == "1"
                        and bool(exp_own)
                        and clean_sid_v not in redis_zsets.get(clean_zset_k, {})
                    )
                )
                if older_cleared:
                    if not cur_tok and synth_tok:
                        redis_kv[gen_k] = "1"
                        redis_ttls[gen_k] = None
                    return True
                return False

            if script == _ATOMIC_MIGRATE_META_CHECK_LUA:
                self.assertEqual(numkeys, 11)
                (
                    raw_hist,
                    clean_hist,
                    raw_dedup,
                    _,
                    raw_meta,
                    clean_meta,
                    raw_fb,
                    _,
                    raw_zset,
                    clean_zset,
                    gen_key,
                ) = args[:11]
                expected_owner = args[11] if len(args) > 11 else ""
                raw_sid_arg = args[12] if len(args) > 12 else ""
                clean_sid_arg = args[13] if len(args) > 13 else ""
                raw_val = redis_kv.get(raw_meta)
                if raw_val:
                    try:
                        ro = json.loads(raw_val)
                    except ValueError:
                        return -2
                    if not isinstance(ro, dict) or (
                        "user_id" in ro
                        and (
                            not isinstance(ro["user_id"], str)
                            or not ro["user_id"].strip()
                        )
                    ):
                        return -2
                has_raw_data = bool(
                    raw_val
                    or (raw_hist in redis_lists)
                    or (raw_fb in redis_hashes)
                    or (raw_dedup in redis_sets)
                )
                if not has_raw_data:
                    return 0
                vc = _verify_mig_owner_py(
                    raw_meta,
                    clean_meta,
                    raw_zset,
                    clean_zset,
                    expected_owner,
                    raw_sid_arg,
                    clean_sid_arg,
                )
                if vc != 1:
                    return vc
                return [
                    1,
                    redis_kv.get(gen_key) or "",
                    "1" if clean_meta in redis_kv else "0",
                    "1" if clean_hist in redis_lists else "0",
                    (
                        "1"
                        if expected_owner
                        and clean_sid_arg in redis_zsets.get(clean_zset, {})
                        else "0"
                    ),
                    -1 if clean_meta in redis_kv else 0,
                    -1 if clean_hist in redis_lists else 0,
                    -1 if clean_zset in redis_zsets else 0,
                ]
            if script == _ATOMIC_MIGRATE_EMPTY_HIST_DEDUP_LUA:
                self.assertEqual(numkeys, 10)
                (
                    raw_hist,
                    clean_hist,
                    raw_dedup,
                    clean_dedup,
                    raw_meta,
                    clean_meta,
                    raw_zset,
                    clean_zset,
                    gen_key,
                    compat_key,
                ) = args[:10]
                ttl_d = int(args[10])
                expected_owner, expected_tok, hm, hh, hz, synth_tok, r_sid, c_sid = (
                    args[11:19]
                )
                batch_size = int(args[19])
                if redis_lists.get(raw_hist):
                    return -8
                vc = _verify_mig_owner_py(
                    raw_meta,
                    clean_meta,
                    raw_zset,
                    clean_zset,
                    expected_owner,
                    r_sid,
                    c_sid,
                )
                if vc != 1:
                    return vc
                if _detect_clear_conflict_py(
                    gen_key,
                    compat_key,
                    expected_tok,
                    hm,
                    hh,
                    hz,
                    clean_meta,
                    clean_hist,
                    clean_zset,
                    c_sid,
                    expected_owner,
                    synth_tok,
                    ttl_d,
                ):
                    redis_sets.pop(raw_dedup, None)
                    return -9
                members = redis_sets.get(raw_dedup, set())
                batch = set(list(members)[:batch_size])
                members.difference_update(batch)
                if not members:
                    redis_sets.pop(raw_dedup, None)
                if batch:
                    redis_sets.setdefault(clean_dedup, set()).update(batch)
                return 1 if raw_dedup in redis_sets else 2
            if script == _ATOMIC_COMMIT_MIGRATED_HISTORY_LUA:
                self.assertEqual(numkeys, 11)
                (
                    raw_hist,
                    clean_hist,
                    temp_hist,
                    raw_dedup,
                    clean_dedup,
                    raw_meta,
                    clean_meta,
                    raw_zset,
                    clean_zset,
                    gen_key,
                    compat_key,
                ) = args[:11]
                exp_raw_dig, exp_clean_dig, ttl_h_s, expected_owner = args[11:15]
                exp_tok, r_sid, c_sid, exp_temp, hm, hh, hz, synth_tok = args[15:23]
                vc = _verify_mig_owner_py(
                    raw_meta,
                    clean_meta,
                    raw_zset,
                    clean_zset,
                    expected_owner,
                    r_sid,
                    c_sid,
                    allow_missing_zset_proof=True,
                )
                if vc != 1:
                    redis_lists.pop(temp_hist, None)
                    return vc
                if _detect_clear_conflict_py(
                    gen_key,
                    compat_key,
                    exp_tok,
                    hm,
                    hh,
                    hz,
                    clean_meta,
                    clean_hist,
                    clean_zset,
                    c_sid,
                    expected_owner,
                    synth_tok,
                    int(ttl_h_s),
                ):
                    redis_lists.pop(temp_hist, None)
                    redis_lists.pop(raw_hist, None)
                    redis_sets.pop(raw_dedup, None)
                    return -9
                vc = _verify_mig_owner_py(
                    raw_meta,
                    clean_meta,
                    raw_zset,
                    clean_zset,
                    expected_owner,
                    r_sid,
                    c_sid,
                )
                if vc != 1:
                    redis_lists.pop(temp_hist, None)
                    return vc
                if (
                    _list_digest_py(raw_hist) != exp_raw_dig
                    or _list_digest_py(clean_hist) != exp_clean_dig
                ):
                    redis_lists.pop(temp_hist, None)
                    return -8
                if exp_temp == "1" and temp_hist not in redis_lists:
                    return -8
                if temp_hist in redis_lists:
                    redis_lists[clean_hist] = redis_lists.pop(temp_hist)
                redis_lists.pop(raw_hist, None)
                redis_sets.pop(raw_dedup, None)
                redis_sets.pop(clean_dedup, None)
                return 1
            if script == _ATOMIC_COMMIT_MIGRATED_FEEDBACK_LUA:
                self.assertEqual(numkeys, 7)
                (
                    raw_fb,
                    clean_fb,
                    temp_fb,
                    raw_meta,
                    clean_meta,
                    raw_zset,
                    clean_zset,
                ) = args[:7]
                exp_raw_dig, exp_clean_dig, _ttl_f, expected_owner = args[7:11]
                r_sid, c_sid, exp_temp = args[11:14]
                vc = (
                    1
                    if len(args) > 14 and args[14] == "1"
                    else _verify_mig_owner_py(
                        raw_meta,
                        clean_meta,
                        raw_zset,
                        clean_zset,
                        expected_owner,
                        r_sid,
                        c_sid,
                    )
                )
                if vc != 1:
                    redis_hashes.pop(temp_fb, None)
                    return vc
                if (
                    _hash_digest_py(raw_fb) != exp_raw_dig
                    or _hash_digest_py(clean_fb) != exp_clean_dig
                ):
                    redis_hashes.pop(temp_fb, None)
                    return -8
                if exp_temp == "1" and temp_fb not in redis_hashes:
                    return -8
                if temp_fb in redis_hashes:
                    redis_hashes[clean_fb] = redis_hashes.pop(temp_fb)
                redis_hashes.pop(raw_fb, None)
                return 1
            if script == _ATOMIC_FINALIZE_LEGACY_META_LUA:
                self.assertEqual(numkeys, 9)
                (
                    raw_meta,
                    clean_meta,
                    raw_zset,
                    clean_zset,
                    gen_key,
                    raw_hist,
                    raw_dedup,
                    clean_hist,
                    compat_key,
                ) = args[:9]
                clean_sid, ttl_m_s, expected_owner = args[9:12]
                exp_tok, raw_sid_a, hm, hh, hz, synth_tok, force_clr = args[12:19]
                raw_val = redis_kv.get(raw_meta)
                clean_val = redis_kv.get(clean_meta)
                vc = _verify_mig_owner_py(
                    raw_meta,
                    clean_meta,
                    raw_zset,
                    clean_zset,
                    expected_owner,
                    raw_sid_a,
                    clean_sid,
                )
                if vc != 1:
                    return vc
                if force_clr == "1" or _detect_clear_conflict_py(
                    gen_key,
                    compat_key,
                    exp_tok,
                    hm,
                    hh,
                    hz,
                    clean_meta,
                    clean_hist,
                    clean_zset,
                    clean_sid,
                    expected_owner,
                    synth_tok,
                    int(ttl_m_s),
                ):
                    redis_kv.pop(raw_meta, None)
                    redis_lists.pop(raw_hist, None)
                    redis_sets.pop(raw_dedup, None)
                    return -9
                if not raw_val:
                    return 1
                r_obj = json.loads(redis_kv.pop(raw_meta))
                r_own = (
                    r_obj["user_id"].strip()
                    if isinstance(r_obj.get("user_id"), str)
                    else ""
                )
                if not clean_val:
                    r_obj["session_id"] = clean_sid
                    r_obj["user_id"] = r_own or expected_owner
                    redis_kv[clean_meta] = json.dumps(r_obj, ensure_ascii=False)
                else:
                    c_obj = json.loads(clean_val)
                    c_own = (
                        c_obj["user_id"].strip()
                        if isinstance(c_obj.get("user_id"), str)
                        else ""
                    )
                    c_obj["user_id"] = c_own or r_own or expected_owner
                    if not c_obj.get("name") and r_obj.get("name"):
                        c_obj["name"] = r_obj["name"]
                    redis_kv[clean_meta] = json.dumps(c_obj, ensure_ascii=False)
                return 1
            if script == _ATOMIC_NORMALIZE_META_OWNER_LUA:
                self.assertEqual(numkeys, 1)
                meta_key = args[0]
                expected_owner = args[1]
                norm_raw = redis_kv.get(meta_key)
                if not norm_raw:
                    return 0
                try:
                    m = json.loads(norm_raw)
                except ValueError:
                    return -2
                if not isinstance(m, dict) or not isinstance(m.get("user_id"), str):
                    return -2
                tr = m["user_id"].strip()
                if not tr:
                    return -2
                if tr != expected_owner:
                    return -7
                if m["user_id"] != tr:
                    m["user_id"] = tr
                    redis_kv[meta_key] = json.dumps(m, ensure_ascii=False)
                return 1
            if script == _ATOMIC_COMMIT_USER_ZSET_BATCH_LUA:
                raw_z, clean_z = args[0], args[1]
                pair_count = numkeys - 2
                meta_ks = args[2:numkeys]
                tail = args[numkeys:]
                expected_owner = tail[1]
                src = redis_zsets.get(raw_z, {})
                dst = redis_zsets.setdefault(clean_z, {})
                for idx in range(pair_count):
                    rm = tail[2 + idx * 2]
                    cm = tail[2 + idx * 2 + 1]
                    mk = meta_ks[idx]
                    mraw = redis_kv.get(mk)
                    m_own = ""
                    if mraw:
                        mdec = json.loads(mraw)
                        if isinstance(mdec, dict) and isinstance(
                            mdec.get("user_id"), str
                        ):
                            m_own = mdec["user_id"].strip()
                    if rm in src and m_own == expected_owner:
                        cur_raw = float(src[rm])
                        if cm:
                            dst[cm] = max(dst.get(cm, 0.0), cur_raw)
                        if raw_z != clean_z or rm != cm:
                            src.pop(rm, None)
                if not src:
                    redis_zsets.pop(raw_z, None)
                return 1
            if script == _ATOMIC_ZSET_PROMOTE_MAX_LUA:
                self.assertEqual(numkeys, 2)
                zset_key, meta_key = args[0], args[1]
                rm, cm, _ttl_p, exp_own = args[2:6]
                z = redis_zsets.get(zset_key, {})
                if rm in z:
                    mraw = redis_kv.get(meta_key)
                    m_own = ""
                    if mraw:
                        mdec = json.loads(mraw)
                        if isinstance(mdec, dict) and isinstance(
                            mdec.get("user_id"), str
                        ):
                            m_own = mdec["user_id"].strip()
                    if m_own != exp_own or not exp_own:
                        return 0
                    z[cm] = max(z.get(cm, 0.0), z[rm])
                    if rm != cm:
                        z.pop(rm, None)
                return 1
            raise AssertionError(f"Unexpected Lua script passed to eval: {script}")

        async def _sadd(key: str, *members: str) -> int:
            s = redis_sets.setdefault(key, set())
            before = len(s)
            s.update(members)
            return len(s) - before

        async def _zrevrange(key: str, start: int, end: int) -> List[str]:
            items = sorted(
                redis_zsets.get(key, {}).items(),
                key=lambda kv: kv[1],
                reverse=True,
            )
            slice_end = None if end == -1 else end + 1
            return [k for k, _ in items[start:slice_end]]

        async def _mget(*keys: str) -> List[Optional[str]]:
            return [redis_kv.get(k) for k in keys]

        async def _zrem(key: str, *members: str) -> int:
            z = redis_zsets.get(key, {})
            removed = 0
            for m in members:
                if m in z:
                    z.pop(m, None)
                    removed += 1
            return removed

        async def _hset(key: str, field: str, value: str) -> int:
            h = redis_hashes.setdefault(key, {})
            is_new = field not in h
            h[field] = value
            return int(is_new)

        async def _hgetall(key: str) -> Dict[str, str]:
            return dict(redis_hashes.get(key, {}))

        async def _scan(
            cursor: int = 0, match: str = "*", count: int = 100
        ) -> Tuple[int, List[str]]:
            import fnmatch

            all_keys = (
                list(redis_lists.keys())
                + list(redis_sets.keys())
                + list(redis_kv.keys())
                + list(redis_zsets.keys())
                + list(redis_hashes.keys())
            )
            matched = [k for k in dict.fromkeys(all_keys) if fnmatch.fnmatch(k, match)]
            return 0, matched

        async def _hscan(
            key: str, cursor: int = 0, match: str = "*", count: int = 100
        ) -> Tuple[int, Dict[str, str]]:
            return 0, dict(redis_hashes.get(key, {}))

        async def _zscan(
            key: str, cursor: int = 0, match: str = "*", count: int = 100
        ) -> Tuple[int, List[Tuple[str, float]]]:
            return 0, list(redis_zsets.get(key, {}).items())

        mock_redis = MagicMock()
        mock_redis.llen = AsyncMock(side_effect=_llen)
        mock_redis.lrange = AsyncMock(side_effect=_lrange)
        mock_redis.exists = AsyncMock(side_effect=_exists)
        mock_redis.sismember = AsyncMock(side_effect=_sismember)
        mock_redis.sadd = AsyncMock(side_effect=_sadd)
        mock_redis.rpush = AsyncMock(side_effect=_rpush)
        mock_redis.delete = AsyncMock(side_effect=_delete)
        mock_redis.get = AsyncMock(side_effect=_get)
        mock_redis.set = AsyncMock(side_effect=_set)
        mock_redis.zscore = AsyncMock(side_effect=_zscore)
        mock_redis.zadd = AsyncMock(side_effect=_zadd)
        mock_redis.zrem = AsyncMock(side_effect=_zrem)
        mock_redis.zrevrange = AsyncMock(side_effect=_zrevrange)
        mock_redis.mget = AsyncMock(side_effect=_mget)
        mock_redis.hset = AsyncMock(side_effect=_hset)
        mock_redis.hgetall = AsyncMock(side_effect=_hgetall)
        mock_redis.scan = AsyncMock(side_effect=_scan)
        mock_redis.hscan = AsyncMock(side_effect=_hscan)
        mock_redis.zscan = AsyncMock(side_effect=_zscan)
        mock_redis.expire = AsyncMock(return_value=1)
        mock_redis.eval = AsyncMock(side_effect=_eval)

        with patch(
            "backend.services.chat_history_service.redis_client"
        ) as mock_redis_client:
            mock_redis_client.is_connected.return_value = True
            mock_redis_client.redis = mock_redis

            # 1) 음수/0 limit 차단 검증
            with self.assertRaises(ValueError):
                await history_svc.get_history(_TEST_SESSION_ID, limit=-1)
            with self.assertRaises(ValueError):
                await history_svc.get_history(_TEST_SESSION_ID, limit=0)

            # 2) 신규 세션 원자적 소유권 선점 + 타 유저 차단 + malformed fail-closed 검증
            self.assertIs(
                await history_svc.verify_session_owner(_TEST_SESSION_ID, "user-1"),
                True,
            )
            self.assertIs(
                await history_svc.verify_session_owner(_TEST_SESSION_ID, "user-2"),
                False,
            )
            redis_kv["chat:session:meta:bad-meta"] = "{invalid-json"
            self.assertIs(
                await history_svc.verify_session_owner("bad-meta", "user-1"), False
            )

            # 3) 최초 user + assistant 저장 -> True 반환 및 메타/ZSET 생성
            user_added = await history_svc.add_message(
                _TEST_SESSION_ID,
                "user",
                "첫 질의",
                turn_id="turn-dup-001",
                user_id="user-1",
            )
            self.assertIs(user_added, True)
            added = await history_svc.add_message(
                _TEST_SESSION_ID,
                "assistant",
                "중복 방지 답변",
                message_id="msg-dup-001",
                turn_id="turn-dup-001",
                user_id="user-1",
            )
            self.assertIs(added, True)

            # 4) ZSET 항목만 유실된 상태에서 중복 재시도 -> preview는 유지하고 ZSET만 복구
            redis_zsets.get("chat:user:sessions:user-1", {}).pop(_TEST_SESSION_ID, None)
            dup_added = await history_svc.add_message(
                _TEST_SESSION_ID,
                "assistant",
                "덮어쓰면 안 되는 텍스트",
                message_id="msg-dup-001",
                turn_id="turn-dup-001",
                user_id="user-1",
            )
            self.assertIs(dup_added, False)
            saved_meta = json.loads(redis_kv[f"chat:session:meta:{_TEST_SESSION_ID}"])
            self.assertEqual(saved_meta["preview"], "중복 방지 답변")
            self.assertIn(_TEST_SESSION_ID, redis_zsets["chat:user:sessions:user-1"])

            # 5) 20개 초과 메시지 누적 + dedup Set 만료 시에도 오래된 턴 중복 차단 & get_turn_commit_state 백필 검증
            for i in range(25):
                await history_svc.add_message(
                    _TEST_SESSION_ID,
                    "user",
                    f"메시지 {i}",
                    turn_id=f"turn-fill-{i}",
                    user_id="user-1",
                )
            redis_sets.clear()
            old_retry = await history_svc.add_message(
                _TEST_SESSION_ID,
                "assistant",
                "중복 방지 답변",
                message_id="msg-dup-001",
                turn_id="turn-dup-001",
                user_id="user-1",
            )
            self.assertIs(old_retry, False)
            redis_sets.clear()
            u_fb, a_fb = await history_svc.get_turn_commit_state(
                _TEST_SESSION_ID,
                turn_id="turn-dup-001",
                message_id="msg-dup-001",
            )
            self.assertIs(u_fb, True)
            self.assertIs(a_fb, True)
            # get_turn_commit_state가 백필했으므로 이후 조회는 lrange 없이 O(1) sismember만 수행
            mock_redis.lrange.reset_mock()
            u_cached, a_cached = await history_svc.get_turn_commit_state(
                _TEST_SESSION_ID,
                turn_id="turn-dup-001",
                message_id="msg-dup-001",
            )
            self.assertIs(u_cached, True)
            self.assertIs(a_cached, True)
            mock_redis.lrange.assert_not_awaited()

            # 5-1) 등록된 세션(ephemeral_claim 없음, preview=None)은 보호되고 선점 빈 세션만 정리되는지 검증
            redis_kv["chat:session:meta:registered-null-preview"] = json.dumps(
                {
                    "session_id": "registered-null-preview",
                    "user_id": "user-1",
                    "preview": None,
                }
            )
            redis_zsets.setdefault("chat:user:sessions:user-1", {})[
                "registered-null-preview"
            ] = 1.0
            self.assertIs(
                await history_svc.cleanup_empty_claimed_session(
                    "registered-null-preview", "user-1"
                ),
                False,
            )
            self.assertIn("chat:session:meta:registered-null-preview", redis_kv)
            self.assertIn(
                "registered-null-preview", redis_zsets["chat:user:sessions:user-1"]
            )

            self.assertIs(
                await history_svc.cleanup_empty_claimed_session(
                    _TEST_SESSION_ID, "user-1"
                ),
                False,
            )
            await history_svc.verify_session_owner("empty-claimed-session", "user-1")
            # JSON null preview가 포함된 메타도 빈 세션으로 안전하게 정리되는지 검증
            meta_obj = json.loads(redis_kv["chat:session:meta:empty-claimed-session"])
            meta_obj["preview"] = None
            redis_kv["chat:session:meta:empty-claimed-session"] = json.dumps(meta_obj)
            self.assertIn("chat:session:meta:empty-claimed-session", redis_kv)
            self.assertIs(
                await history_svc.cleanup_empty_claimed_session(
                    "empty-claimed-session", "user-1"
                ),
                True,
            )
            self.assertNotIn("chat:session:meta:empty-claimed-session", redis_kv)
            self.assertNotIn(
                "empty-claimed-session",
                redis_zsets.get("chat:user:sessions:user-1", {}),
            )

            # 5-2) 선점된 세션을 rename_session으로 이름 변경 시 ephemeral_claim이 제거되어 정리 대상에서 보호되는지 검증
            await history_svc.verify_session_owner("renamed-claimed-session", "user-1")
            self.assertIs(
                await history_svc.rename_session(
                    "renamed-claimed-session", "내 중요 대화"
                ),
                True,
            )
            renamed_meta = json.loads(
                redis_kv["chat:session:meta:renamed-claimed-session"]
            )
            self.assertNotIn("ephemeral_claim", renamed_meta)
            self.assertIs(
                await history_svc.cleanup_empty_claimed_session(
                    "renamed-claimed-session", "user-1"
                ),
                False,
            )
            self.assertIn("chat:session:meta:renamed-claimed-session", redis_kv)

            # 5-3) 이미 삭제된 세션·배열 메타데이터 거부, 기존 TTL 보존/미설정 TTL 복구, 동시 rename 보존 병합 검증
            self.assertIs(
                await history_svc.rename_session("deleted-session", "새 이름"),
                False,
            )
            self.assertNotIn("chat:session:meta:deleted-session", redis_kv)
            await history_svc.clear_ephemeral_claim("deleted-session")
            self.assertNotIn("chat:session:meta:deleted-session", redis_kv)

            # 배열 형태 JSON 메타는 거부되어야 함
            redis_kv["chat:session:meta:array-session"] = '["not", "an", "object"]'
            self.assertIs(
                await history_svc.rename_session("array-session", "거부 대상"),
                False,
            )
            self.assertIs(
                await history_svc.verify_session_owner("array-session", "user-1"),
                False,
            )

            # 기존 TTL(500s) 보존 및 TTL 없는 키(-1/None)에 세션 TTL 부여 검증
            redis_kv["chat:session:meta:ttl-keep-session"] = json.dumps(
                {
                    "session_id": "ttl-keep-session",
                    "user_id": "user-1",
                    "ephemeral_claim": True,
                }
            )
            redis_ttls["chat:session:meta:ttl-keep-session"] = 500
            await history_svc.clear_ephemeral_claim("ttl-keep-session")
            self.assertEqual(redis_ttls["chat:session:meta:ttl-keep-session"], 500)

            redis_kv["chat:session:meta:ttl-missing-session"] = json.dumps(
                {
                    "session_id": "ttl-missing-session",
                    "user_id": "user-1",
                    "ephemeral_claim": True,
                }
            )
            redis_ttls["chat:session:meta:ttl-missing-session"] = None
            await history_svc.clear_ephemeral_claim("ttl-missing-session")
            self.assertEqual(
                redis_ttls["chat:session:meta:ttl-missing-session"], history_svc.ttl
            )

            # 1초 미만 임박 TTL(0s) 보존 검증
            redis_kv["chat:session:meta:ttl-subsecond-session"] = json.dumps(
                {
                    "session_id": "ttl-subsecond-session",
                    "user_id": "user-1",
                    "ephemeral_claim": True,
                }
            )
            redis_ttls["chat:session:meta:ttl-subsecond-session"] = 0
            await history_svc.clear_ephemeral_claim("ttl-subsecond-session")
            self.assertEqual(redis_ttls["chat:session:meta:ttl-subsecond-session"], 0)
            self.assertIn("current_ttl >= 0", _ATOMIC_UPDATE_SESSION_META_LUA)

            # _touch_session이 배열/손상 메타데이터를 조용히 덮어쓰지 않고 ValueError를 발생시키는지 검증
            with self.assertRaises(ValueError):
                await history_svc._touch_session(
                    "array-session", "user-1", new_preview="x"
                )
            self.assertEqual(
                redis_kv["chat:session:meta:array-session"], '["not", "an", "object"]'
            )

            # _touch_session이 동시 rename_session된 name 필드를 덮어쓰지 않고 병합 보존하는지 검증
            await history_svc.rename_session(_TEST_SESSION_ID, "유저가 지정한 제목")
            await history_svc.add_message(
                _TEST_SESSION_ID,
                "assistant",
                "새 응답으로 preview만 갱신",
                turn_id="turn-merge-001",
                user_id="user-1",
            )
            merged_meta = json.loads(redis_kv[f"chat:session:meta:{_TEST_SESSION_ID}"])
            self.assertEqual(merged_meta["name"], "유저가 지정한 제목")
            self.assertEqual(merged_meta["preview"], "새 응답으로 preview만 갱신")

            # register_session이 동시 rename_session / add_message 결과를 덮어쓰지 않는지 검증
            await history_svc.register_session(
                _TEST_SESSION_ID,
                "user-1",
                name="오래된 등록 제목",
                preview="오래된 등록 미리보기",
            )
            preserved_meta = json.loads(
                redis_kv[f"chat:session:meta:{_TEST_SESSION_ID}"]
            )
            self.assertEqual(preserved_meta["name"], "유저가 지정한 제목")
            self.assertEqual(preserved_meta["preview"], "새 응답으로 preview만 갱신")

            # 실제 동시 경합 재현: add_message의 _touch_session이 메타를 읽은 직후 rename_session이 먼저 커밋되어도 이름 보존
            read_started = asyncio.Event()
            rename_done = asyncio.Event()
            orig_get = mock_redis.get

            async def _interleaving_get(key: str) -> Optional[str]:
                val = await orig_get(key)
                if (
                    key == f"chat:session:meta:{_TEST_SESSION_ID}"
                    and not read_started.is_set()
                ):
                    read_started.set()
                    await rename_done.wait()
                return val

            mock_redis.get = AsyncMock(side_effect=_interleaving_get)

            async def _concurrent_rename() -> None:
                await read_started.wait()
                await history_svc.rename_session(
                    _TEST_SESSION_ID, "경합 중 변경된 제목"
                )
                rename_done.set()

            await asyncio.gather(
                history_svc.add_message(
                    _TEST_SESSION_ID,
                    "assistant",
                    "경합 중 새 응답",
                    turn_id="turn-race-001",
                    user_id="user-1",
                ),
                _concurrent_rename(),
            )
            mock_redis.get = orig_get
            raced_meta = json.loads(redis_kv[f"chat:session:meta:{_TEST_SESSION_ID}"])
            self.assertEqual(raced_meta["name"], "경합 중 변경된 제목")
            self.assertEqual(raced_meta["preview"], "경합 중 새 응답")

            # 다른 소유자의 세션을 register_session으로 덮어쓰려 하면 거부(ValueError)
            with self.assertRaises(ValueError):
                await history_svc.register_session(_TEST_SESSION_ID, "other-user")

            # 타 소유자 세션에 add_message 시도 시 거부(ValueError)되고 히스토리에 메시지가 남지 않음 검증
            hist_len_before = len(redis_lists[f"chat:history:{_TEST_SESSION_ID}"])
            with self.assertRaises(ValueError):
                await history_svc.add_message(
                    _TEST_SESSION_ID,
                    "user",
                    "권한 없는 메시지",
                    turn_id="turn-unauth-001",
                    user_id="other-user",
                )
            self.assertEqual(
                len(redis_lists[f"chat:history:{_TEST_SESSION_ID}"]), hist_len_before
            )

            # 비문자열 user_id가 있는 손상 메타데이터는 미소유로 취급하지 않고 거부(ValueError)
            redis_kv["chat:session:meta:non-str-owner"] = json.dumps(
                {"session_id": "non-str-owner", "user_id": 12345}
            )
            with self.assertRaises(ValueError):
                await history_svc._touch_session(
                    "non-str-owner", "attacker", new_preview="hijack"
                )
            self.assertEqual(
                json.loads(redis_kv["chat:session:meta:non-str-owner"])["user_id"],
                12345,
            )

            # 레거시 메타(last_active_ts 없음, last_active_at만 존재)에 더 오래되거나 동률인 touch가 와도 점수와 preview가 되돌아가지 않음
            newer_dt = datetime(2030, 1, 1, 0, 0, 10, tzinfo=timezone.utc)
            older_dt = datetime(2030, 1, 1, 0, 0, 5, tzinfo=timezone.utc)
            redis_kv["chat:session:meta:legacy-ts-session"] = json.dumps(
                {
                    "session_id": "legacy-ts-session",
                    "user_id": "user-1",
                    "last_active_at": newer_dt.isoformat(),
                    "preview": "최신 레거시 미리보기",
                }
            )
            redis_zsets.setdefault("chat:user:sessions:user-1", {})[
                "legacy-ts-session"
            ] = newer_dt.timestamp()
            await history_svc._touch_session(
                "legacy-ts-session",
                "user-1",
                new_preview="지연된 과거 미리보기",
                now=older_dt,
            )
            await history_svc._touch_session(
                "legacy-ts-session",
                "user-1",
                new_preview="동률 시각 미리보기",
                now=newer_dt,
            )
            legacy_meta_after = json.loads(
                redis_kv["chat:session:meta:legacy-ts-session"]
            )
            self.assertEqual(legacy_meta_after["preview"], "최신 레거시 미리보기")
            self.assertEqual(
                redis_zsets["chat:user:sessions:user-1"]["legacy-ts-session"],
                newer_dt.timestamp(),
            )

            # 소유된 세션에 user_id 없이(또는 공백만) add_message 호출 시 거부(ValueError)
            with self.assertRaises(ValueError):
                await history_svc.add_message(
                    _TEST_SESSION_ID, "user", "소유자 없는 메시지", user_id=None
                )
            with self.assertRaises(ValueError):
                await history_svc.add_message(
                    _TEST_SESSION_ID, "user", "공백 소유자 메시지", user_id="   "
                )
            # 앞뒤 공백 포함 user_id는 정규화되어 정상 저장
            self.assertIs(
                await history_svc.add_message(
                    _TEST_SESSION_ID,
                    "user",
                    "정규화 소유자 메시지",
                    turn_id="turn-norm-uid",
                    user_id="  user-1  ",
                ),
                True,
            )

            # null 소유자("user_id": None) 메타데이터는 미소유로 취급하지 않고 거부(ValueError)
            redis_kv["chat:session:meta:null-owner-session"] = json.dumps(
                {"session_id": "null-owner-session", "user_id": None}
            )
            with self.assertRaises(ValueError):
                await history_svc._touch_session(
                    "null-owner-session", "attacker", new_preview="hijack"
                )
            with self.assertRaises(ValueError):
                await history_svc.add_message(
                    "null-owner-session", "user", "침투", user_id="attacker"
                )

            # 손상된 last_active_at 타임스탬프 메타데이터는 0으로 fallback하지 않고 거부(ValueError)
            redis_kv["chat:session:meta:bad-ts-session"] = json.dumps(
                {
                    "session_id": "bad-ts-session",
                    "user_id": "user-1",
                    "last_active_at": "invalid-iso",
                }
            )
            with self.assertRaises(ValueError):
                await history_svc._touch_session(
                    "bad-ts-session", "user-1", new_preview="stale"
                )

            # ZSET 점수가 메타 점수보다 높을 때 낮은 점수의 touch가 ZSET/메타를 되돌리지 않음 검증
            redis_kv["chat:session:meta:zset-ahead-session"] = json.dumps(
                {
                    "session_id": "zset-ahead-session",
                    "user_id": "user-1",
                    "last_active_ts": older_dt.timestamp(),
                    "preview": "기존 미리보기",
                }
            )
            redis_zsets["chat:user:sessions:user-1"][
                "zset-ahead-session"
            ] = newer_dt.timestamp()
            mid_dt = datetime(2030, 1, 1, 0, 0, 7, tzinfo=timezone.utc)
            await history_svc._touch_session(
                "zset-ahead-session", "user-1", new_preview="역행 미리보기", now=mid_dt
            )
            self.assertEqual(
                json.loads(redis_kv["chat:session:meta:zset-ahead-session"])["preview"],
                "기존 미리보기",
            )
            self.assertEqual(
                json.loads(redis_kv["chat:session:meta:zset-ahead-session"])[
                    "last_active_ts"
                ],
                newer_dt.timestamp(),
            )
            self.assertEqual(
                json.loads(redis_kv["chat:session:meta:zset-ahead-session"])[
                    "last_active_at"
                ],
                newer_dt.isoformat(),
            )
            self.assertEqual(
                redis_zsets["chat:user:sessions:user-1"]["zset-ahead-session"],
                newer_dt.timestamp(),
            )

            # 17차 리뷰 검증: 첫 메시지 add_message 시 preview 누락 없이 기록
            self.assertIs(
                await history_svc.add_message(
                    "first-msg-preview-session",
                    "user",
                    "첫 메시지 미리보기 검증",
                    turn_id="turn-first-preview",
                    user_id="user-1",
                ),
                True,
            )
            first_msg_meta = json.loads(
                redis_kv["chat:session:meta:first-msg-preview-session"]
            )
            self.assertEqual(first_msg_meta["preview"], "첫 메시지 미리보기 검증")
            self.assertNotIn("ephemeral_claim", first_msg_meta)

            # 17·20차 리뷰 검증: user_id 없는 기존 메타는 ZSET 증명 없으면 거부, ZSET 증명 시 선점 후 타 사용자 차단 및 이름 보존
            redis_kv["chat:session:meta:unowned-existing-meta"] = json.dumps(
                {"session_id": "unowned-existing-meta", "name": "기존 세션 제목"}
            )
            with self.assertRaises(ValueError):
                await history_svc.add_message(
                    "unowned-existing-meta",
                    "user",
                    "ZSET 증명 없는 선점 차단",
                    turn_id="turn-unowned-0",
                    user_id="user-1",
                )
            self.assertNotIn("chat:history:unowned-existing-meta", redis_lists)
            redis_zsets.setdefault("chat:user:sessions:user-1", {})[
                "unowned-existing-meta"
            ] = older_dt.timestamp()
            self.assertIs(
                await history_svc.add_message(
                    "unowned-existing-meta",
                    "user",
                    "정상 소유자 첫 메시지",
                    turn_id="turn-unowned-1",
                    user_id="user-1",
                ),
                True,
            )
            with self.assertRaises(ValueError):
                await history_svc.add_message(
                    "unowned-existing-meta",
                    "user",
                    "타 사용자 침투 시도",
                    turn_id="turn-unowned-attacker",
                    user_id="user-2",
                )
            unowned_hist = redis_lists["chat:history:unowned-existing-meta"]
            self.assertEqual(len(unowned_hist), 1)
            self.assertEqual(
                json.loads(redis_kv["chat:session:meta:unowned-existing-meta"])["name"],
                "기존 세션 제목",
            )

            # 17~18차 리뷰 검증: WRONGTYPE 키 충돌(쓰기 후 실패 위치: user_sessions_key, history_key) 시 부분 쓰기 없이 ResponseError("WRONGTYPE") 발생
            redis_kv["chat:user:sessions:wt-user-zset"] = "not-a-zset"
            with self.assertRaises(redis.exceptions.ResponseError) as wt_zset_ctx:
                await history_svc.add_message(
                    "wrongtype-zset-session",
                    "user",
                    "실패해야 할 메시지",
                    turn_id="turn-wt-z",
                    user_id="wt-user-zset",
                )
            self.assertIn("WRONGTYPE", str(wt_zset_ctx.exception))
            self.assertNotIn("chat:session:meta:wrongtype-zset-session", redis_kv)
            self.assertNotIn("chat:history:wrongtype-zset-session", redis_lists)

            redis_kv["chat:history:wrongtype-hist-session"] = "not-a-list"
            with self.assertRaises(redis.exceptions.ResponseError) as wt_hist_ctx:
                await history_svc.add_message(
                    "wrongtype-hist-session",
                    "user",
                    "실패해야 할 메시지",
                    turn_id=None,
                    message_id=None,
                    user_id="user-1",
                )
            self.assertIn("WRONGTYPE", str(wt_hist_ctx.exception))
            self.assertNotIn("chat:session:meta:wrongtype-hist-session", redis_kv)
            self.assertNotIn(
                "wrongtype-hist-session",
                redis_zsets.get("chat:user:sessions:user-1", {}),
            )

            # 18·20차 리뷰 검증: feedback save/get session_id 정규화 및 소유권이 증명된 레거시 공백 키 마이그레이션
            redis_kv["chat:session:meta:  padded-fb-sess  "] = json.dumps(
                {"session_id": "  padded-fb-sess  ", "user_id": "user-1"}
            )
            redis_hashes["chat:feedback:  padded-fb-sess  "] = {
                "m-legacy": json.dumps(
                    {
                        "rating": "up",
                        "text": "과거 공백 세션 피드백",
                        "timestamp": older_dt.isoformat(),
                    }
                )
            }
            await history_svc.save_feedback(
                "  padded-fb-sess  ", "m-new", "down", "정규화 피드백"
            )
            fb_list = await history_svc.get_session_feedback("padded-fb-sess", limit=5)
            fb_ids = {entry["message_id"] for entry in fb_list}
            self.assertEqual(fb_ids, {"m-legacy", "m-new"})
            self.assertNotIn("chat:feedback:  padded-fb-sess  ", redis_hashes)

            # 18차 리뷰 검증: Lua 스크립트 회귀 방지 계약 검증 (첫 메시지 preview·엄격 타임스탬프·Unicode 트림·레거시 선점)
            self.assertRegex(
                _ATOMIC_TOUCH_SESSION_LUA,
                r'if\s+has_preview\s*==\s*"1"[\s\S]*is_preview_missing[\s\S]*meta\["preview"\]\s*=\s*new_preview',
            )
            self.assertIn("_parse_iso8601_epoch", _ATOMIC_ADD_MESSAGE_LUA)
            self.assertIn("_epoch_to_iso", _ATOMIC_TOUCH_SESSION_LUA)
            self.assertIn('meta["user_id"] == nil', _ATOMIC_CLAIM_SESSION_OWNER_LUA)

            # 17차 리뷰 검증: last_active_ts가 있어도 last_active_at이 손상되었거나 비숫자 ts면 RPUSH 전 거부
            redis_kv["chat:session:meta:bad-at-with-ts"] = json.dumps(
                {
                    "session_id": "bad-at-with-ts",
                    "user_id": "user-1",
                    "last_active_ts": newer_dt.timestamp(),
                    "last_active_at": "not-an-iso",
                }
            )
            with self.assertRaises(ValueError):
                await history_svc.add_message(
                    "bad-at-with-ts", "user", "거부 메시지", user_id="user-1"
                )
            self.assertNotIn("chat:history:bad-at-with-ts", redis_lists)

            redis_kv["chat:session:meta:non-numeric-ts"] = json.dumps(
                {
                    "session_id": "non-numeric-ts",
                    "user_id": "user-1",
                    "last_active_ts": "bad-num",
                    "last_active_at": newer_dt.isoformat(),
                }
            )
            with self.assertRaises(ValueError):
                await history_svc._touch_session(
                    "non-numeric-ts", "user-1", new_preview="fail"
                )

            # 17차 리뷰 검증: 기존 높은 ZSCORE가 있을 때 add_message 선점이 ZSET 점수를 낮추지 않음
            redis_zsets.setdefault("chat:user:sessions:user-1", {})[
                "higher-zscore-claim"
            ] = newer_dt.timestamp()
            with patch(
                "backend.services.chat_history_service._now_utc",
                return_value=older_dt,
            ):
                await history_svc.add_message(
                    "higher-zscore-claim",
                    "user",
                    "이전 시각 청구 메시지",
                    turn_id="turn-high-z",
                    user_id="user-1",
                )
            self.assertEqual(
                redis_zsets["chat:user:sessions:user-1"]["higher-zscore-claim"],
                newer_dt.timestamp(),
            )
            high_z_meta = json.loads(redis_kv["chat:session:meta:higher-zscore-claim"])
            self.assertEqual(high_z_meta["last_active_ts"], newer_dt.timestamp())
            self.assertEqual(high_z_meta["last_active_at"], newer_dt.isoformat())
            self.assertEqual(high_z_meta["preview"], "이전 시각 청구 메시지")

            # 17차 리뷰 검증: 공백-only ID 거부 및 앞뒤 공백 ID 정규화 일관성
            with self.assertRaises(ValueError):
                await history_svc.register_session("reg-blank-user", "   ")
            with self.assertRaises(ValueError):
                await history_svc.register_session("   ", "user-1")
            with self.assertRaises(ValueError):
                await history_svc.list_sessions("   ")
            await history_svc.register_session(
                "  padded-session-id  ", "  user-pad  ", name="정규화 세션"
            )
            self.assertIs(
                await history_svc.verify_session_owner(
                    "  padded-session-id  ", "user-pad"
                ),
                True,
            )
            redis_kv["chat:session:meta:padded-legacy-stored"] = json.dumps(
                {
                    "session_id": "padded-legacy-stored",
                    "user_id": "  user-pad  ",
                    "name": "레거시 공백 소유자",
                }
            )
            redis_zsets.setdefault("chat:user:sessions:user-pad", {})[
                "padded-legacy-stored"
            ] = newer_dt.timestamp()
            listed_pad = await history_svc.list_sessions("  user-pad  ")
            listed_sids = {item["session_id"] for item in listed_pad}
            self.assertIn("padded-session-id", listed_sids)
            self.assertIn("padded-legacy-stored", listed_sids)
            self.assertEqual(
                json.loads(redis_kv["chat:session:meta:padded-session-id"])["user_id"],
                "user-pad",
            )

            # 5-4) _save_chat_history 조기 반환 시 clear_ephemeral_claim 장애가 멱등성 성공(False)을 깨뜨리지 않음
            svc_best_effort, hist_best_effort = self._build_test_chat_service()
            hist_best_effort.get_turn_commit_state = AsyncMock(
                return_value=(True, True)
            )
            hist_best_effort.clear_ephemeral_claim = AsyncMock(
                side_effect=RuntimeError("redis temporary failure")
            )
            res_best_effort = await svc_best_effort._save_chat_history(
                session_id=_TEST_SESSION_ID,
                query="중복 질의",
                full_content="중복 응답",
                message_id="msg-best-effort",
                turn_id="turn-best-effort",
            )
            self.assertIs(res_best_effort, False)
            hist_best_effort.clear_ephemeral_claim.assert_awaited_once_with(
                _TEST_SESSION_ID
            )

            # 6) limit=None 전체 조회 반환 결과 검증
            full_history = await history_svc.get_history(_TEST_SESSION_ID, limit=None)
            self.assertEqual(len(full_history), 30)
            self.assertEqual(full_history[0].content, "첫 질의")
            self.assertEqual(full_history[1].content, "중복 방지 답변")

            # 7) clear_history 시 히스토리/dedup/메타/ZSET 모두 원자적 삭제 검증
            await history_svc.clear_history(_TEST_SESSION_ID)
            self.assertNotIn(f"chat:history:{_TEST_SESSION_ID}", redis_lists)
            self.assertNotIn(f"chat:history:dedup:{_TEST_SESSION_ID}", redis_sets)
            self.assertNotIn(f"chat:session:meta:{_TEST_SESSION_ID}", redis_kv)
            self.assertNotIn(
                _TEST_SESSION_ID, redis_zsets.get("chat:user:sessions:user-1", {})
            )

            # 8) clear_history 3회 재시도 모두 실패(0) 시 eval 3회 호출 및 예외 전파 검증
            mock_redis.eval = AsyncMock(return_value=0)
            with self.assertRaises(RuntimeError):
                await history_svc.clear_history("contended-session")
            self.assertEqual(mock_redis.eval.await_count, 3)

    async def test_chat_history_service_real_redis_lua_regressions(self) -> None:
        """실제 redis-server Lua VM으로 preview, WRONGTYPE 가드, 엄격 ISO 검증, 레거시/유니코드/동시 턴 회귀를 검증."""
        redis_bin = shutil.which("redis-server")
        if not redis_bin:
            self.skipTest("redis-server binary is not available in this environment.")

        try:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
                sock.bind(("127.0.0.1", 0))
                port = sock.getsockname()[1]
        except PermissionError:
            self.skipTest("Localhost socket binding is not permitted in this sandbox.")

        from backend.api.models import (  # type: ignore[import, import-untyped, reportMissingImports]
            ChatSessionMeta,
        )
        from backend.services.chat_history_service import (  # type: ignore[import, import-untyped, reportMissingImports]
            _ATOMIC_ADD_MESSAGE_LUA,
            _ATOMIC_CLEAR_HISTORY_LUA,
            _ATOMIC_COMMIT_MIGRATED_FEEDBACK_LUA,
            _ATOMIC_COMMIT_USER_ZSET_BATCH_LUA,
            _ATOMIC_FINALIZE_LEGACY_META_LUA,
            _ATOMIC_MIGRATE_EMPTY_HIST_DEDUP_LUA,
            _ATOMIC_MIGRATE_META_CHECK_LUA,
            _ATOMIC_NORMALIZE_CLEAR_MARKER_LUA,
            _ATOMIC_STAGE_HASH_CHUNK_LUA,
            _ATOMIC_STAGE_LIST_CHUNK_LUA,
            _MIGRATION_BATCH_SIZE,
            ChatHistoryService,
            RedisUnavailableError,
        )

        with tempfile.TemporaryDirectory() as tmpdir:
            proc = subprocess.Popen(
                [
                    redis_bin,
                    "--port",
                    str(port),
                    "--bind",
                    "127.0.0.1",
                    "--save",
                    "",
                    "--appendonly",
                    "no",
                    "--dir",
                    tmpdir,
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            client: Any = aioredis.Redis(
                host="127.0.0.1", port=port, decode_responses=True
            )
            try:
                for _ in range(40):
                    if proc.poll() is not None:
                        self.skipTest(
                            "redis-server could not bind socket in this environment."
                        )
                    try:
                        if await client.ping():
                            break
                    except PermissionError:
                        self.skipTest(
                            "Localhost Redis connection is not permitted in this sandbox."
                        )
                    except (redis.exceptions.RedisError, OSError) as conn_err:
                        if isinstance(
                            getattr(conn_err, "__cause__", None), PermissionError
                        ) or "Operation not permitted" in str(conn_err):
                            self.skipTest(
                                "Localhost Redis connection is not permitted in this sandbox."
                            )
                        await asyncio.sleep(0.05)
                else:
                    self.fail("Timed out waiting for temporary redis-server")

                history_svc = ChatHistoryService()
                with patch(
                    "backend.services.chat_history_service.redis_client"
                ) as mock_redis_client:
                    mock_redis_client.is_connected.return_value = True
                    mock_redis_client.redis = client

                    # 1) 실제 Lua 첫 메시지 preview 기록 및 ephemeral_claim 제거 검증
                    self.assertIs(
                        await history_svc.add_message(
                            "real-preview-sid",
                            "user",
                            "실제 Lua 첫 메시지 미리보기",
                            turn_id="t-1",
                            user_id="user-real",
                        ),
                        True,
                    )
                    meta_raw = await client.get("chat:session:meta:real-preview-sid")
                    self.assertIsNotNone(meta_raw)
                    meta_obj = json.loads(str(meta_raw))
                    self.assertEqual(meta_obj["preview"], "실제 Lua 첫 메시지 미리보기")
                    self.assertNotIn("ephemeral_claim", meta_obj)
                    sessions = await history_svc.list_sessions("user-real")
                    self.assertEqual(len(sessions), 1)
                    validated_meta = ChatSessionMeta(**sessions[0])
                    self.assertEqual(
                        validated_meta.preview, "실제 Lua 첫 메시지 미리보기"
                    )

                    # 2) 실제 Lua WRONGTYPE 사전 가드 검증 (가드 없으면 SET meta 후 ZADD/RPUSH에서 부분 쓰기 발생)
                    await client.set("chat:user:sessions:wt-real-user", "not-a-zset")
                    with self.assertRaises(redis.exceptions.ResponseError) as z_ctx:
                        await history_svc.add_message(
                            "wt-real-sid-1",
                            "user",
                            "부분쓰기 차단",
                            turn_id="t-wt-1",
                            user_id="wt-real-user",
                        )
                    self.assertIn("WRONGTYPE", str(z_ctx.exception))
                    self.assertIsNone(
                        await client.get("chat:session:meta:wt-real-sid-1")
                    )
                    self.assertEqual(await client.llen("chat:history:wt-real-sid-1"), 0)

                    await client.set("chat:history:wt-real-sid-2", "not-a-list")
                    with self.assertRaises(redis.exceptions.ResponseError) as h_ctx:
                        await history_svc.add_message(
                            "wt-real-sid-2",
                            "user",
                            "부분쓰기 차단",
                            turn_id=None,
                            message_id=None,
                            user_id="user-real",
                        )
                    self.assertIn("WRONGTYPE", str(h_ctx.exception))
                    self.assertIsNone(
                        await client.get("chat:session:meta:wt-real-sid-2")
                    )
                    self.assertIsNone(
                        await client.zscore(
                            "chat:user:sessions:user-real", "wt-real-sid-2"
                        )
                    )

                    # 3) 실제 Lua 엄격 ISO-8601 검증: 유효 접두부 + 잘못된 날짜/trailing garbage 직접 Lua 호출로 차단(-5)
                    for bad_iso in (
                        "2025-13-01T00:00:00+00:00",
                        "2025-02-29T00:00:00+00:00",
                        "2025-01-01T25:00:00+00:00",
                        "2025-01-01T00:00:00garbage",
                    ):
                        await client.set(
                            "chat:session:meta:bad-lua-iso",
                            json.dumps(
                                {
                                    "session_id": "bad-lua-iso",
                                    "user_id": "user-real",
                                    "last_active_at": bad_iso,
                                }
                            ),
                        )
                        res_code = await client.eval(
                            _ATOMIC_ADD_MESSAGE_LUA,
                            4,
                            "chat:history:bad-lua-iso",
                            "chat:history:dedup:bad-lua-iso",
                            "chat:session:meta:bad-lua-iso",
                            "chat:user:sessions:user-real",
                            json.dumps({"role": "user", "content": "reject"}),
                            "3600",
                            "user",
                            "t-bad",
                            "",
                            "20",
                            "user-real",
                            "2026-01-01T00:00:00+00:00",
                            "1767225600",
                            "bad-lua-iso",
                        )
                        self.assertEqual(int(res_code), -5)
                        self.assertEqual(
                            await client.llen("chat:history:bad-lua-iso"), 0
                        )

                    # 4) verify_session_owner: ZSET 소유권 증명 없는 비소유 레거시 메타 거부 vs ZSET 증명된 소유자 선점 허용
                    await client.set(
                        "chat:session:meta:legacy-no-owner",
                        json.dumps(
                            {
                                "session_id": "legacy-no-owner",
                                "name": "레거시 제목",
                                "last_active_ts": 1700000000.0,
                            }
                        ),
                    )
                    # 독립 소유권 증명(ZSET 등재) 없는 타 호출자는 비소유 레거시 세션 선점 불가
                    self.assertIs(
                        await history_svc.verify_session_owner(
                            "legacy-no-owner", "attacker-user"
                        ),
                        False,
                    )
                    # 실제 소유자 ZSET에 등재되어 소유권이 증명된 경우에만 선점·보정 허용
                    await client.zadd(
                        "chat:user:sessions:user-real",
                        {"legacy-no-owner": 1700000000.0},
                    )
                    self.assertIs(
                        await history_svc.verify_session_owner(
                            "legacy-no-owner", "user-real"
                        ),
                        True,
                    )
                    self.assertIs(
                        await history_svc.verify_session_owner(
                            "legacy-no-owner", "other-user"
                        ),
                        False,
                    )
                    claimed_legacy = json.loads(
                        str(await client.get("chat:session:meta:legacy-no-owner"))
                    )
                    claimed_legacy_z = await client.zscore(
                        "chat:user:sessions:user-real", "legacy-no-owner"
                    )
                    self.assertEqual(claimed_legacy["user_id"], "user-real")
                    self.assertEqual(claimed_legacy["name"], "레거시 제목")
                    self.assertIsNotNone(claimed_legacy_z)
                    self.assertAlmostEqual(
                        claimed_legacy["last_active_ts"],
                        float(claimed_legacy_z),
                        places=3,
                    )
                    self.assertAlmostEqual(
                        datetime.fromisoformat(
                            claimed_legacy["last_active_at"]
                        ).timestamp(),
                        claimed_legacy["last_active_ts"],
                        places=3,
                    )

                    # 미래 타임스탬프 레거시 메타 + ZSET 증명 시 더 높은 점수를 보존하고 3자 동기화
                    future_ts = datetime(
                        2030, 1, 1, 0, 0, 10, tzinfo=timezone.utc
                    ).timestamp()
                    await client.set(
                        "chat:session:meta:legacy-future-ts",
                        json.dumps(
                            {
                                "session_id": "legacy-future-ts",
                                "last_active_ts": future_ts,
                            }
                        ),
                    )
                    await client.zadd(
                        "chat:user:sessions:user-real",
                        {"legacy-future-ts": future_ts},
                    )
                    self.assertIs(
                        await history_svc.verify_session_owner(
                            "legacy-future-ts", "user-real"
                        ),
                        True,
                    )
                    claimed_future = json.loads(
                        str(await client.get("chat:session:meta:legacy-future-ts"))
                    )
                    self.assertEqual(claimed_future["last_active_ts"], future_ts)
                    self.assertEqual(
                        datetime.fromisoformat(
                            claimed_future["last_active_at"]
                        ).timestamp(),
                        future_ts,
                    )
                    self.assertEqual(
                        await client.zscore(
                            "chat:user:sessions:user-real", "legacy-future-ts"
                        ),
                        future_ts,
                    )

                    await client.set(
                        "chat:session:meta:legacy-null-owner",
                        json.dumps(
                            {"session_id": "legacy-null-owner", "user_id": None}
                        ),
                    )
                    self.assertIs(
                        await history_svc.verify_session_owner(
                            "legacy-null-owner", "user-real"
                        ),
                        False,
                    )

                    # 5) 유니코드 공백(NBSP \u00a0, 전각공백 \u3000) 포함 소유자 Lua 검증
                    unicode_owner = "user-uni"
                    await client.set(
                        "chat:session:meta:unicode-owner-sid",
                        json.dumps(
                            {
                                "session_id": "unicode-owner-sid",
                                "user_id": f"\u00a0\u3000{unicode_owner}\u2003",
                                "last_active_ts": 1700000000.0,
                                "last_active_at": "2023-11-14T22:13:20+00:00",
                            }
                        ),
                    )
                    self.assertIs(
                        await history_svc.verify_session_owner(
                            "unicode-owner-sid", f"\u3000{unicode_owner}\u00a0"
                        ),
                        True,
                    )
                    self.assertIs(
                        await history_svc.add_message(
                            "unicode-owner-sid",
                            "user",
                            "유니코드 소유자 메시지",
                            turn_id="t-uni",
                            user_id=f"\u00a0{unicode_owner}\u3000",
                        ),
                        True,
                    )

                    # 6) 동시 다중 턴 병렬 저장 시 실패 없음 및 ZSCORE/last_active_ts/last_active_at 일치 검증
                    results = await asyncio.gather(
                        *[
                            history_svc.add_message(
                                "concurrent-real-sid",
                                "user",
                                f"동시 메시지 {idx}",
                                turn_id=f"t-conc-{idx}",
                                message_id=f"m-conc-{idx}",
                                user_id="user-conc",
                            )
                            for idx in range(10)
                        ]
                    )
                    self.assertEqual(results, [True] * 10)
                    conc_z = await client.zscore(
                        "chat:user:sessions:user-conc", "concurrent-real-sid"
                    )
                    conc_meta = json.loads(
                        str(await client.get("chat:session:meta:concurrent-real-sid"))
                    )
                    self.assertIsNotNone(conc_z)
                    self.assertAlmostEqual(
                        float(conc_z), conc_meta["last_active_ts"], places=3
                    )
                    self.assertAlmostEqual(
                        datetime.fromisoformat(conc_meta["last_active_at"]).timestamp(),
                        float(conc_z),
                        places=3,
                    )

                    # 7) 공백 포함 레거시 키(history/meta/zset/feedback) 마이그레이션 및 정규화 조회 검증
                    padded_sid = "  legacy-pad-sid  "
                    padded_uid = "  legacy-pad-user  "
                    await client.rpush(
                        f"chat:history:{padded_sid}",
                        json.dumps({"role": "user", "content": "레거시 공백 대화"}),
                    )
                    await client.set(
                        f"chat:session:meta:{padded_sid}",
                        json.dumps(
                            {
                                "session_id": padded_sid,
                                "user_id": padded_uid,
                                "created_at": "2025-01-01T00:00:00+00:00",
                                "last_active_at": "2025-01-01T00:00:00+00:00",
                                "last_active_ts": 1735689600.0,
                            }
                        ),
                    )
                    await client.zadd(
                        f"chat:user:sessions:{padded_uid}", {padded_sid: 1735689600.0}
                    )
                    await client.hset(
                        f"chat:feedback:{padded_sid}",
                        "m-pad-1",
                        json.dumps(
                            {
                                "rating": "up",
                                "text": "레거시 피드백",
                                "timestamp": "2025-01-01T00:00:00+00:00",
                            }
                        ),
                    )
                    listed_legacy = await history_svc.list_sessions(padded_uid)
                    self.assertEqual(len(listed_legacy), 1)
                    self.assertEqual(listed_legacy[0]["session_id"], "legacy-pad-sid")
                    self.assertEqual(listed_legacy[0]["user_id"], "legacy-pad-user")
                    hist_legacy = await history_svc.get_history(padded_sid)
                    self.assertEqual(
                        [m.content for m in hist_legacy], ["레거시 공백 대화"]
                    )
                    fb_legacy = await history_svc.get_session_feedback(padded_sid)
                    self.assertEqual([f["message_id"] for f in fb_legacy], ["m-pad-1"])

                    # 8) 19차 리뷰 검증: 서로 다른 소유자의 패딩/정규 키 공존 시 절대 병합/노출 금지
                    await client.set(
                        "chat:session:meta:  iso-owner-sid  ",
                        json.dumps(
                            {"session_id": "  iso-owner-sid  ", "user_id": "user-a"}
                        ),
                    )
                    await client.rpush(
                        "chat:history:  iso-owner-sid  ",
                        json.dumps({"role": "user", "content": "user-a 비밀 대화"}),
                    )
                    await client.hset(
                        "chat:feedback:  iso-owner-sid  ",
                        "m-secret",
                        json.dumps(
                            {"rating": "up", "timestamp": "2025-01-01T00:00:00+00:00"}
                        ),
                    )
                    await client.set(
                        "chat:session:meta:iso-owner-sid",
                        json.dumps(
                            {"session_id": "iso-owner-sid", "user_id": "user-b"}
                        ),
                    )
                    await client.rpush(
                        "chat:history:iso-owner-sid",
                        json.dumps({"role": "user", "content": "user-b 대화"}),
                    )
                    hist_b = await history_svc.get_history("iso-owner-sid")
                    self.assertEqual([m.content for m in hist_b], ["user-b 대화"])
                    self.assertEqual(
                        await history_svc.get_session_feedback("iso-owner-sid"), []
                    )
                    self.assertIsNotNone(
                        await client.get("chat:session:meta:  iso-owner-sid  ")
                    )

                    # 9) 19차 리뷰 검증: clean_meta 손상 시 raw_meta 보존 및 오류 보고
                    await client.set(
                        "chat:session:meta:  corrupt-clean-sid  ",
                        json.dumps(
                            {
                                "session_id": "  corrupt-clean-sid  ",
                                "user_id": "user-real",
                                "name": "복구 가능 이름",
                            }
                        ),
                    )
                    await client.set(
                        "chat:session:meta:corrupt-clean-sid", "{broken-json"
                    )
                    with self.assertRaises(ValueError):
                        await history_svc.add_message(
                            "  corrupt-clean-sid  ", "user", "실패", user_id="user-real"
                        )
                    self.assertIsNotNone(
                        await client.get("chat:session:meta:  corrupt-clean-sid  ")
                    )

                    # 10) 19차 리뷰 검증: 배치(>100) 병합·시간순·내부중복제거·dedup재백필·피드백필드정규화·canonical 탐색
                    raw_large = "  canon-batch-sid  "
                    for idx in range(0, 120, 2):
                        ts_iso = f"2025-01-01T00:{idx // 60:02d}:{idx % 60:02d}+00:00"
                        await client.rpush(
                            f"chat:history:{raw_large}",
                            json.dumps(
                                {
                                    "role": "user",
                                    "content": f"msg-{idx}",
                                    "turn_id": f"turn-{idx}",
                                    "timestamp": ts_iso,
                                }
                            ),
                        )
                    # raw 내 자체 중복 메시지 1건 삽입
                    await client.rpush(
                        f"chat:history:{raw_large}",
                        json.dumps(
                            {
                                "role": "user",
                                "content": "msg-0-dup",
                                "turn_id": "turn-0",
                                "timestamp": "2025-01-01T00:00:00+00:00",
                            }
                        ),
                    )
                    for idx in range(1, 120, 2):
                        ts_iso = f"2025-01-01T00:{idx // 60:02d}:{idx % 60:02d}+00:00"
                        await client.rpush(
                            "chat:history:canon-batch-sid",
                            json.dumps(
                                {
                                    "role": "user",
                                    "content": f"msg-{idx}",
                                    "turn_id": f"turn-{idx}",
                                    "timestamp": ts_iso,
                                }
                            ),
                        )
                    await client.sadd(
                        "chat:history:dedup:canon-batch-sid", "turn:user:turn-1"
                    )
                    await client.hset(
                        f"chat:feedback:{raw_large}",
                        "  m-norm-fb  ",
                        json.dumps(
                            {"rating": "up", "timestamp": "2025-01-01T00:00:00+00:00"}
                        ),
                    )
                    await client.set(
                        f"chat:session:meta:{raw_large}",
                        json.dumps(
                            {"session_id": raw_large, "user_id": "  user-canon  "}
                        ),
                    )
                    await client.zadd(
                        "chat:user:sessions:  user-canon  ",
                        {"canon-batch-sid": 1735689600.0},
                    )

                    # 20차 #11 검증: 일반 핫패스(canonical ID)에서는 keyspace SCAN을 전혀 호출하지 않음
                    scan_calls = 0
                    orig_scan = client.scan

                    async def _counting_scan(*args: Any, **kwargs: Any) -> Any:
                        nonlocal scan_calls
                        scan_calls += 1
                        return await orig_scan(*args, **kwargs)

                    client.scan = _counting_scan
                    self.assertEqual(await history_svc.list_sessions("user-canon"), [])
                    pre_mig_hist = await history_svc.get_history(
                        "canon-batch-sid", limit=None
                    )
                    self.assertEqual(len(pre_mig_hist), 60)
                    self.assertEqual(
                        await history_svc.get_session_feedback(
                            "canon-batch-sid", limit=10
                        ),
                        [],
                    )
                    self.assertEqual(scan_calls, 0)

                    # 20차 #8·#11 검증: 예약/오프라인 작업 migrate_legacy_padded_aliases()는 cursor=0까지 SCAN해 별칭을 일괄 이관
                    migrated_aliases = await history_svc.migrate_legacy_padded_aliases()
                    self.assertGreaterEqual(migrated_aliases, 2)
                    self.assertGreaterEqual(scan_calls, 1)
                    client.scan = orig_scan

                    canon_sessions = await history_svc.list_sessions("user-canon")
                    self.assertEqual(len(canon_sessions), 1)
                    self.assertEqual(canon_sessions[0]["session_id"], "canon-batch-sid")
                    self.assertEqual(canon_sessions[0]["user_id"], "user-canon")

                    merged_hist = await history_svc.get_history(
                        "canon-batch-sid", limit=None
                    )
                    self.assertEqual(len(merged_hist), 120)
                    self.assertEqual(
                        [m.content for m in merged_hist[:4]],
                        ["msg-0", "msg-1", "msg-2", "msg-3"],
                    )

                    # 20차 #15 검증: 덮어쓰기 전에 마이그레이션된 원본 레거시 피드백(rating="up")을 먼저 검증
                    migrated_fbs = await history_svc.get_session_feedback(
                        "canon-batch-sid", limit=10
                    )
                    self.assertEqual(len(migrated_fbs), 1)
                    self.assertEqual(migrated_fbs[0]["message_id"], "m-norm-fb")
                    self.assertEqual(migrated_fbs[0]["rating"], "up")

                    # 20개 초과 이전 메시지(turn-0) 재시도 시에도 중복 차단됨 (dedup 초기화/재백필 검증)
                    self.assertIs(
                        await history_svc.add_message(
                            "canon-batch-sid",
                            "user",
                            "dup-retry-0",
                            turn_id="turn-0",
                            user_id="user-canon",
                        ),
                        False,
                    )
                    await history_svc.save_feedback(
                        "canon-batch-sid", "m-norm-fb", "down", "수정"
                    )
                    canon_fbs = await history_svc.get_session_feedback(
                        "canon-batch-sid", limit=10
                    )
                    self.assertEqual(
                        [f["message_id"] for f in canon_fbs], ["m-norm-fb"]
                    )
                    self.assertEqual(canon_fbs[0]["rating"], "down")

                    # 11) 19차 리뷰 검증: 범위 초과(5자리 연도) epoch 타임스탬프 차단
                    await client.set(
                        "chat:session:meta:extreme-ts-sid",
                        json.dumps(
                            {
                                "session_id": "extreme-ts-sid",
                                "user_id": "user-real",
                                "last_active_ts": 253402300800.0,
                            }
                        ),
                    )
                    with self.assertRaises(ValueError):
                        await history_svc.add_message(
                            "extreme-ts-sid", "user", "거부", user_id="user-real"
                        )

                    # 12) 20차 리뷰 종합 검증 (실제 Redis Lua VM 기반)
                    # 12-1 (#1): 사전 검증 당시 canonical meta가 비어 있을 때 이관 중 타 사용자가 선점하면 히스토리·피드백 커밋 중단
                    await client.rpush(
                        "chat:history:  race-claim-sid  ",
                        json.dumps({"role": "user", "content": "레거시 비밀 메시지"}),
                    )
                    await client.hset(
                        "chat:feedback:  race-claim-sid  ",
                        "m-secret-fb",
                        json.dumps(
                            {"rating": "up", "timestamp": "2025-01-01T00:00:00+00:00"}
                        ),
                    )
                    await client.set(
                        "chat:session:meta:  race-claim-sid  ",
                        json.dumps(
                            {
                                "session_id": "  race-claim-sid  ",
                                "user_id": "user-victim",
                            }
                        ),
                    )
                    orig_eval_c1 = client.eval
                    claimed_mid_migration = False

                    async def _eval_with_race(
                        script: str, numkeys: int, *args: Any
                    ) -> Any:
                        nonlocal claimed_mid_migration
                        res_r = await orig_eval_c1(script, numkeys, *args)
                        if (
                            not claimed_mid_migration
                            and script == _ATOMIC_STAGE_LIST_CHUNK_LUA
                            and str(args[0]).startswith(
                                "chat:history:race-claim-sid:migrating:"
                            )
                        ):
                            claimed_mid_migration = True
                            # 21차 #12 검증: 첫 스테이징 청크 생성과 동시에 TTL이 원자 설정됨
                            self.assertGreater(await client.ttl(args[0]), 0)
                            await client.set(
                                "chat:session:meta:race-claim-sid",
                                json.dumps(
                                    {
                                        "session_id": "race-claim-sid",
                                        "user_id": "user-attacker",
                                    }
                                ),
                            )
                        return res_r

                    client.eval = _eval_with_race
                    with self.assertRaises(ValueError):
                        await history_svc.add_message(
                            "  race-claim-sid  ",
                            "user",
                            "피해자 신규",
                            user_id="user-victim",
                        )
                    client.eval = orig_eval_c1
                    self.assertTrue(claimed_mid_migration)
                    self.assertEqual(
                        await client.llen("chat:history:race-claim-sid"), 0
                    )
                    self.assertEqual(
                        await client.hgetall("chat:feedback:race-claim-sid"), {}
                    )

                    # 12-2 (#2): 소유자 없는 레거시 데이터(히스토리·피드백·비소유 메타) 이관 거부
                    await client.rpush(
                        "chat:history:  ownerless-mig  ",
                        json.dumps({"role": "user", "content": "비소유 메시지"}),
                    )
                    await client.hset(
                        "chat:feedback:  ownerless-mig  ",
                        "m-ownless",
                        json.dumps(
                            {"rating": "up", "timestamp": "2025-01-01T00:00:00+00:00"}
                        ),
                    )
                    await client.set(
                        "chat:session:meta:  ownerless-mig  ",
                        json.dumps({"session_id": "  ownerless-mig  "}),
                    )
                    with self.assertRaises(ValueError):
                        await history_svc.add_message(
                            "  ownerless-mig  ", "user", "침투", user_id="attacker"
                        )
                    self.assertEqual(await client.llen("chat:history:ownerless-mig"), 0)
                    self.assertEqual(
                        await client.hgetall("chat:feedback:ownerless-mig"), {}
                    )

                    # 12-3 (#3): 타인 소유 패딩 레거시 세션에 verify_session_owner 호출 시 canonical 선점 없이 False(fail closed)
                    await client.set(
                        "chat:session:meta:  conflict-leg-sid  ",
                        json.dumps(
                            {
                                "session_id": "  conflict-leg-sid  ",
                                "user_id": "leg-owner",
                            }
                        ),
                    )
                    self.assertIs(
                        await history_svc.verify_session_owner(
                            "  conflict-leg-sid  ", "intruder-user"
                        ),
                        False,
                    )
                    self.assertIsNone(
                        await client.get("chat:session:meta:conflict-leg-sid")
                    )

                    # 12-4 (#4): 패딩 ZSET 이관 시 타인 소유·메타 누락 canonical 멤버는 clean ZSET에 진입 불가
                    await client.set(
                        "chat:session:meta:zset-valid-sid",
                        json.dumps(
                            {"session_id": "zset-valid-sid", "user_id": "  user-z4  "}
                        ),
                    )
                    await client.set(
                        "chat:session:meta:zset-wrong-sid",
                        json.dumps(
                            {"session_id": "zset-wrong-sid", "user_id": "other-u"}
                        ),
                    )
                    await client.zadd(
                        "chat:user:sessions:  user-z4  ",
                        {
                            "zset-valid-sid": 100.0,
                            "zset-wrong-sid": 200.0,
                            "zset-missing-sid": 300.0,
                        },
                    )
                    # 12-6 (#7): zscan 이후 raw_zset 점수가 더 최신으로 올라가도 커밋 시 높은 실시간 점수 보존
                    orig_zscan = client.zscan

                    async def _zscan_with_score_bump(
                        zkey: str, *args: Any, **kwargs: Any
                    ) -> Any:
                        zres = await orig_zscan(zkey, *args, **kwargs)
                        if zkey == "chat:user:sessions:  user-z4  ":
                            await client.zadd(zkey, {"zset-valid-sid": 999.0})
                        return zres

                    client.zscan = _zscan_with_score_bump
                    z4_list = await history_svc.list_sessions("  user-z4  ")
                    client.zscan = orig_zscan
                    self.assertEqual(
                        [s["session_id"] for s in z4_list], ["zset-valid-sid"]
                    )
                    self.assertEqual(
                        await client.zscore(
                            "chat:user:sessions:user-z4", "zset-valid-sid"
                        ),
                        999.0,
                    )
                    self.assertIsNone(
                        await client.zscore(
                            "chat:user:sessions:user-z4", "zset-wrong-sid"
                        )
                    )
                    self.assertIsNone(
                        await client.zscore(
                            "chat:user:sessions:user-z4", "zset-missing-sid"
                        )
                    )

                    # 12-5 (#5, #6, #14): 이관 중 clear_history 축소 시 부활 차단 + >100건 동시 추가 시 시간순·전체중복제거
                    await client.set(
                        "chat:session:meta:  shrink-mig-sid  ",
                        json.dumps(
                            {"session_id": "  shrink-mig-sid  ", "user_id": "user-cas"}
                        ),
                    )
                    await client.rpush(
                        "chat:history:  shrink-mig-sid  ",
                        json.dumps({"role": "user", "content": "삭제될 메시지"}),
                    )
                    orig_eval_c2 = client.eval
                    did_shrink = False

                    async def _eval_then_clear(
                        script: str, numkeys: int, *args: Any
                    ) -> Any:
                        nonlocal did_shrink
                        res_r = await orig_eval_c2(script, numkeys, *args)
                        if (
                            not did_shrink
                            and script == _ATOMIC_STAGE_LIST_CHUNK_LUA
                            and str(args[0]).startswith(
                                "chat:history:shrink-mig-sid:migrating:"
                            )
                        ):
                            did_shrink = True
                            await client.delete("chat:history:  shrink-mig-sid  ")
                        return res_r

                    client.eval = _eval_then_clear
                    self.assertEqual(
                        await history_svc.get_history("  shrink-mig-sid  ", limit=None),
                        [],
                    )
                    client.eval = orig_eval_c2
                    self.assertTrue(did_shrink)
                    self.assertEqual(
                        await client.llen("chat:history:shrink-mig-sid"), 0
                    )

                    # >100건 + 더 이른 타임스탬프 동시 추가 경합 시 CAS 재시도로 시간순·중복제거 완료
                    await client.set(
                        "chat:session:meta:  grow-mig-sid  ",
                        json.dumps(
                            {"session_id": "  grow-mig-sid  ", "user_id": "user-cas"}
                        ),
                    )
                    for idx in range(110):
                        await client.rpush(
                            "chat:history:  grow-mig-sid  ",
                            json.dumps(
                                {
                                    "role": "user",
                                    "content": f"g-{idx}",
                                    "turn_id": f"tg-{idx}",
                                    "timestamp": f"2025-02-01T00:{idx // 60:02d}:{idx % 60:02d}+00:00",
                                }
                            ),
                        )
                    orig_eval_c3 = client.eval
                    did_grow = False

                    async def _eval_then_grow(
                        script: str, numkeys: int, *args: Any
                    ) -> Any:
                        nonlocal did_grow
                        res_r = await orig_eval_c3(script, numkeys, *args)
                        if (
                            not did_grow
                            and script == _ATOMIC_STAGE_LIST_CHUNK_LUA
                            and str(args[0]).startswith(
                                "chat:history:grow-mig-sid:migrating:"
                            )
                        ):
                            did_grow = True
                            await client.rpush(
                                "chat:history:grow-mig-sid",
                                json.dumps(
                                    {
                                        "role": "user",
                                        "content": "g-dup-0",
                                        "turn_id": "tg-0",
                                        "timestamp": "2025-02-01T00:00:00+00:00",
                                    }
                                ),
                                json.dumps(
                                    {
                                        "role": "user",
                                        "content": "g-earlier",
                                        "turn_id": "tg-early",
                                        "timestamp": "2025-01-31T23:59:59+00:00",
                                    }
                                ),
                            )
                        return res_r

                    client.eval = _eval_then_grow
                    grow_hist = await history_svc.get_history(
                        "  grow-mig-sid  ", limit=None
                    )
                    client.eval = orig_eval_c3
                    self.assertTrue(did_grow)
                    self.assertEqual(len(grow_hist), 111)
                    self.assertEqual(grow_hist[0].content, "g-earlier")
                    self.assertEqual(grow_hist[1].content, "g-0")

                    # 12-7 (#8): migrate_legacy_padded_aliases()가 20페이지 초과 SCAN 커서(25페이지)도 끝까지 순회
                    await client.set(
                        "chat:session:meta:  page25-sid  ",
                        json.dumps(
                            {"session_id": "  page25-sid  ", "user_id": "user-p25"}
                        ),
                    )
                    orig_scan_p25 = client.scan
                    page_idx = 0

                    async def _multi_page_scan(cursor_arg: Any, **kwargs: Any) -> Any:
                        nonlocal page_idx
                        page_idx += 1
                        if page_idx < 25:
                            return (page_idx, [])
                        return (0, ["chat:session:meta:  page25-sid  "])

                    client.scan = _multi_page_scan
                    p25_count = await history_svc.migrate_legacy_padded_aliases()
                    client.scan = orig_scan_p25
                    self.assertEqual(page_idx, 25)
                    self.assertEqual(p25_count, 1)
                    self.assertIsNotNone(
                        await client.get("chat:session:meta:page25-sid")
                    )

                    # 12-8 (#10): 스테이징 rpush 중 예외 발생 시 TTL 누락/고아 :migrating: 키 없이 정리
                    await client.set(
                        "chat:session:meta:  fail-stage-sid  ",
                        json.dumps(
                            {"session_id": "  fail-stage-sid  ", "user_id": "user-fs"}
                        ),
                    )
                    await client.rpush(
                        "chat:history:  fail-stage-sid  ",
                        json.dumps({"role": "user", "content": "첫 청크"}),
                    )
                    orig_eval_c4 = client.eval

                    async def _eval_stage_raise(
                        script: str, numkeys: int, *args: Any
                    ) -> Any:
                        if script == _ATOMIC_STAGE_LIST_CHUNK_LUA and str(
                            args[0]
                        ).startswith("chat:history:fail-stage-sid:migrating:"):
                            await orig_eval_c4(script, numkeys, *args)
                            raise RuntimeError("injected staging error")
                        return await orig_eval_c4(script, numkeys, *args)

                    client.eval = _eval_stage_raise
                    with self.assertRaises(RuntimeError):
                        await history_svc.get_history("  fail-stage-sid  ")
                    client.eval = orig_eval_c4
                    self.assertEqual(
                        await client.keys("chat:history:fail-stage-sid:migrating:*"), []
                    )

                    # 12-9 (#12): naive ISO vs 오프셋(+00:00, +09:00) 혼합 시 UTC 기준 일관 정렬
                    await client.set(
                        "chat:session:meta:  tz-mix-sid  ",
                        json.dumps(
                            {"session_id": "  tz-mix-sid  ", "user_id": "user-tz"}
                        ),
                    )
                    await client.rpush(
                        "chat:history:  tz-mix-sid  ",
                        json.dumps(
                            {
                                "role": "user",
                                "content": "naive-02",
                                "timestamp": "2025-01-01T00:00:02",
                            }
                        ),
                        json.dumps(
                            {
                                "role": "user",
                                "content": "kst-00",
                                "timestamp": "2025-01-01T09:00:00+09:00",
                            }
                        ),
                        json.dumps(
                            {
                                "role": "user",
                                "content": "utc-01",
                                "timestamp": "2025-01-01T00:00:01+00:00",
                            }
                        ),
                    )
                    tz_hist = await history_svc.get_history(
                        "  tz-mix-sid  ", limit=None
                    )
                    self.assertEqual(
                        [m.content for m in tz_hist], ["kst-00", "utc-01", "naive-02"]
                    )

                    # 12-10 (#13): 유효한 ZSET 소유권 증명을 부여해 소유권 가드가 아닌 손상 메타 가드(-2)가 직접 동작함을 검증
                    for bad_idx, bad_val in enumerate(("{broken-raw", '["arr"]')):
                        bad_raw_sid = f"  corrupt-raw-{bad_idx}  "
                        bad_clean_sid = f"corrupt-raw-{bad_idx}"
                        await client.set(f"chat:session:meta:{bad_raw_sid}", bad_val)
                        await client.zadd(
                            "chat:user:sessions:user-real",
                            {bad_raw_sid: 1700000000.0},
                        )
                        pre_bad = int(
                            await client.eval(
                                _ATOMIC_MIGRATE_META_CHECK_LUA,
                                11,
                                f"chat:history:{bad_raw_sid}",
                                f"chat:history:{bad_clean_sid}",
                                f"chat:history:dedup:{bad_raw_sid}",
                                f"chat:history:dedup:{bad_clean_sid}",
                                f"chat:session:meta:{bad_raw_sid}",
                                f"chat:session:meta:{bad_clean_sid}",
                                f"chat:feedback:{bad_raw_sid}",
                                f"chat:feedback:{bad_clean_sid}",
                                "chat:user:sessions:user-real",
                                "chat:user:sessions:user-real",
                                f"chat:session:gen:{bad_clean_sid}",
                                "user-real",
                                bad_raw_sid,
                                bad_clean_sid,
                            )
                        )
                        self.assertEqual(pre_bad, -2)
                        with self.assertRaises(ValueError):
                            await history_svc.add_message(
                                bad_raw_sid, "user", "거부", user_id="user-real"
                            )
                        self.assertIsNone(
                            await client.get(f"chat:session:meta:{bad_clean_sid}")
                        )

                    # 12-11 (#16, #17): 실제 Redis Lua에서 비증명 선점 및 미인증(user_id=None) 쓰기 모두 거부
                    await client.set(
                        "chat:session:meta:lua-unowned-meta",
                        json.dumps({"session_id": "lua-unowned-meta"}),
                    )
                    await client.rpush(
                        "chat:history:lua-hist-nometa",
                        json.dumps({"role": "user", "content": "기존 대화"}),
                    )
                    for target_sid in ("lua-unowned-meta", "lua-hist-nometa"):
                        with self.assertRaises(ValueError):
                            await history_svc.add_message(
                                target_sid, "user", "무증명 쓰기", user_id="attacker"
                            )
                        with self.assertRaises(ValueError):
                            await history_svc._touch_session(
                                target_sid, "attacker", new_preview="무증명 touch"
                            )
                        with self.assertRaises(ValueError):
                            await history_svc.add_message(
                                target_sid, "user", "무인증 쓰기", user_id=None
                            )
                        with self.assertRaises(ValueError):
                            await history_svc._touch_session(
                                target_sid, None, new_preview="무인증 touch"
                            )
                    with self.assertRaises(ValueError):
                        await history_svc._touch_session(
                            "real-preview-sid",
                            None,
                            new_preview="소유세션 무인증 touch",
                        )

                    # 12-12 (21차 #1): 다중 배치(>100) 피드백 이관 중 1차와 2차 스테이징 배치 사이 타인 선점 시 clean_fb 부분 노출 차단
                    await client.set(
                        "chat:session:meta:  fb-batch-race  ",
                        json.dumps(
                            {"session_id": "  fb-batch-race  ", "user_id": "user-fbv"}
                        ),
                    )
                    for idx in range(120):
                        await client.hset(
                            "chat:feedback:  fb-batch-race  ",
                            f"  fb-m-{idx}  ",
                            json.dumps(
                                {
                                    "rating": "up",
                                    "timestamp": "2025-01-01T00:00:00+00:00",
                                }
                            ),
                        )
                    orig_eval_fb = client.eval
                    fb_stage_calls = 0

                    async def _eval_fb_takeover(
                        script: str, numkeys: int, *args: Any
                    ) -> Any:
                        nonlocal fb_stage_calls
                        res_f = await orig_eval_fb(script, numkeys, *args)
                        if script == _ATOMIC_STAGE_HASH_CHUNK_LUA and str(
                            args[0]
                        ).startswith("chat:feedback:fb-batch-race:migrating:"):
                            fb_stage_calls += 1
                            # 21차 #12: 해시 스테이징 청크에도 TTL이 원자 설정됨
                            self.assertGreater(await client.ttl(args[0]), 0)
                            if fb_stage_calls == 1:
                                await client.set(
                                    "chat:session:meta:fb-batch-race",
                                    json.dumps(
                                        {
                                            "session_id": "fb-batch-race",
                                            "user_id": "user-fb-attacker",
                                        }
                                    ),
                                )
                        return res_f

                    client.eval = _eval_fb_takeover
                    with self.assertRaises(ValueError):
                        await history_svc.get_session_feedback("  fb-batch-race  ")
                    client.eval = orig_eval_fb
                    self.assertGreaterEqual(fb_stage_calls, 2)
                    self.assertEqual(
                        await client.hgetall("chat:feedback:fb-batch-race"), {}
                    )
                    self.assertEqual(
                        await client.keys("chat:feedback:fb-batch-race:migrating:*"), []
                    )

                    # 12-13 (21차 #2): ChatService.build_agent_state_and_graph / _save_chat_history가 충돌 별칭 False 전파로 중단
                    from backend.services.chat_service import (  # type: ignore[import, import-untyped, reportMissingImports]
                        ChatService,
                    )

                    cs_test = ChatService(MagicMock(), MagicMock(), history_svc)
                    await client.set(
                        "chat:session:meta:  cs-conflict-sid  ",
                        json.dumps(
                            {
                                "session_id": "  cs-conflict-sid  ",
                                "user_id": "leg-cs-owner",
                            }
                        ),
                    )
                    await client.set(
                        "chat:session:meta:cs-conflict-sid",
                        json.dumps(
                            {
                                "session_id": "cs-conflict-sid",
                                "user_id": "other-cs-owner",
                            }
                        ),
                    )
                    with self.assertRaises(ValueError):
                        await cs_test.build_agent_state_and_graph(
                            query="충돌 조회",
                            user_id="other-cs-owner",
                            session_id="  cs-conflict-sid  ",
                        )
                    with self.assertRaises(ValueError):
                        await cs_test._save_chat_history(
                            session_id="  cs-conflict-sid  ",
                            query="충돌 저장",
                            full_content="차단 응답",
                            user_id="other-cs-owner",
                        )

                    # 12-14 (21차 #3): 스테이징 후 동일 길이를 유지하는 내용 변경(LSET)도 SHA-1 다이제스트 CAS가 감지·보존
                    await client.set(
                        "chat:session:meta:  same-len-sid  ",
                        json.dumps(
                            {"session_id": "  same-len-sid  ", "user_id": "user-sl"}
                        ),
                    )
                    await client.rpush(
                        "chat:history:  same-len-sid  ",
                        json.dumps({"role": "user", "content": "orig-1"}),
                        json.dumps({"role": "assistant", "content": "orig-2"}),
                    )
                    orig_eval_sl = client.eval
                    did_lset = False

                    async def _eval_same_len_lset(
                        script: str, numkeys: int, *args: Any
                    ) -> Any:
                        nonlocal did_lset
                        res_s = await orig_eval_sl(script, numkeys, *args)
                        if (
                            not did_lset
                            and script == _ATOMIC_STAGE_LIST_CHUNK_LUA
                            and str(args[0]).startswith(
                                "chat:history:same-len-sid:migrating:"
                            )
                        ):
                            did_lset = True
                            await client.lset(
                                "chat:history:  same-len-sid  ",
                                0,
                                json.dumps({"role": "user", "content": "rewritten-1"}),
                            )
                        return res_s

                    client.eval = _eval_same_len_lset
                    sl_hist = await history_svc.get_history(
                        "  same-len-sid  ", limit=None
                    )
                    client.eval = orig_eval_sl
                    self.assertTrue(did_lset)
                    self.assertEqual(
                        [m.content for m in sl_hist], ["rewritten-1", "orig-2"]
                    )

                    # 12-15 (21차 #4): 오프라인 별칭 이관 중 canonical clear_history 실행 시 최종 처리/재실행에서도 삭제 세션 부활 차단
                    await client.set(
                        "chat:session:meta:  clear-gen-sid  ",
                        json.dumps(
                            {
                                "session_id": "  clear-gen-sid  ",
                                "user_id": "user-c4",
                                "name": "삭제될 별칭 세션",
                            }
                        ),
                    )
                    await client.rpush(
                        "chat:history:  clear-gen-sid  ",
                        json.dumps({"role": "user", "content": "삭제될 대화"}),
                    )
                    await client.hset(
                        "chat:feedback:  clear-gen-sid  ",
                        "m-c4",
                        json.dumps(
                            {"rating": "up", "timestamp": "2025-01-01T00:00:00+00:00"}
                        ),
                    )
                    orig_eval_c4s = client.eval
                    did_clear_c4 = False

                    # _ATOMIC_COMMIT_MIGRATED_HISTORY_LUA 성공 직후·finalize 직전에 clear_history 실행
                    async def _eval_clear_before_finalize(
                        script: str, numkeys: int, *args: Any
                    ) -> Any:
                        nonlocal did_clear_c4
                        if (
                            not did_clear_c4
                            and script == _ATOMIC_FINALIZE_LEGACY_META_LUA
                            and str(args[0]) == "chat:session:meta:  clear-gen-sid  "
                        ):
                            did_clear_c4 = True
                            client.eval = orig_eval_c4s
                            await history_svc.clear_history("clear-gen-sid", "user-c4")
                            return await orig_eval_c4s(script, numkeys, *args)
                        return await orig_eval_c4s(script, numkeys, *args)

                    client.eval = _eval_clear_before_finalize
                    self.assertIs(
                        await history_svc._migrate_single_session_alias(
                            "  clear-gen-sid  ",
                            "clear-gen-sid",
                            expected_owner="user-c4",
                        ),
                        True,
                    )
                    client.eval = orig_eval_c4s
                    self.assertTrue(did_clear_c4)
                    self.assertEqual(await client.llen("chat:history:clear-gen-sid"), 0)
                    self.assertIsNone(
                        await client.get("chat:session:meta:clear-gen-sid")
                    )
                    self.assertIsNone(
                        await client.get("chat:session:meta:  clear-gen-sid  ")
                    )
                    # 22차 #5 검증: history clear 경합 중에도 패딩 키에만 있던 레거시 피드백은 유실되지 않고 보존됨
                    c4_fbs = await history_svc.get_session_feedback(
                        "clear-gen-sid", limit=10
                    )
                    self.assertEqual([f["message_id"] for f in c4_fbs], ["m-c4"])

                    # ZSET WRONGTYPE는 generation을 바꾸거나 히스토리를 지우기 전에 감지한다.
                    await client.set(
                        "chat:session:meta:clear-wrongtype-sid",
                        json.dumps(
                            {
                                "session_id": "clear-wrongtype-sid",
                                "user_id": "user-wrongtype",
                            }
                        ),
                    )
                    await client.rpush(
                        "chat:history:clear-wrongtype-sid",
                        json.dumps({"role": "user", "content": "preserve on failure"}),
                    )
                    await client.set("chat:user:sessions:user-wrongtype", "wrong-type")
                    with self.assertRaises(RuntimeError):
                        await history_svc.clear_history(
                            "clear-wrongtype-sid", "user-wrongtype"
                        )
                    self.assertIsNone(
                        await client.get("chat:session:gen:clear-wrongtype-sid")
                    )
                    self.assertEqual(
                        await client.llen("chat:history:clear-wrongtype-sid"), 1
                    )
                    await client.delete("chat:user:sessions:user-wrongtype")

                    # Counter overflow during migration must leave a durable clear tombstone.
                    overflow_race_sid = "overflow-race-sid"
                    overflow_race_raw_sid = f"  {overflow_race_sid}  "
                    await client.set(
                        f"chat:session:meta:{overflow_race_raw_sid}",
                        json.dumps(
                            {
                                "session_id": overflow_race_raw_sid,
                                "user_id": "user-overflow-race",
                            }
                        ),
                    )
                    await client.rpush(
                        f"chat:history:{overflow_race_raw_sid}",
                        json.dumps({"role": "user", "content": "legacy row"}),
                    )
                    await client.set(
                        f"chat:session:meta:{overflow_race_sid}",
                        json.dumps(
                            {
                                "session_id": overflow_race_sid,
                                "user_id": "user-overflow-race",
                            }
                        ),
                    )
                    await client.zadd(
                        "chat:user:sessions:user-overflow-race",
                        {overflow_race_sid: 1700000000.0},
                    )
                    await client.rpush(
                        f"chat:history:{overflow_race_sid}",
                        json.dumps({"role": "user", "content": "canonical row"}),
                    )
                    original_eval_overflow = client.eval
                    overflow_cleared_during_migration = False

                    async def _eval_overflow_clear_during_migration(
                        script: str, numkeys: int, *args: Any
                    ) -> Any:
                        nonlocal overflow_cleared_during_migration
                        result = await original_eval_overflow(script, numkeys, *args)
                        if (
                            not overflow_cleared_during_migration
                            and script == _ATOMIC_STAGE_LIST_CHUNK_LUA
                            and str(args[0]).startswith(
                                f"chat:history:{overflow_race_sid}:migrating:"
                            )
                        ):
                            overflow_cleared_during_migration = True
                            client.eval = original_eval_overflow
                            await client.set(
                                f"chat:session:gen:{overflow_race_sid}",
                                "9223372036854775808",
                            )
                            await original_eval_overflow(
                                _ATOMIC_CLEAR_HISTORY_LUA,
                                7,
                                f"chat:history:{overflow_race_sid}",
                                f"chat:history:dedup:{overflow_race_sid}",
                                f"chat:session:meta:{overflow_race_sid}",
                                "chat:user:sessions:__none__",
                                "chat:user:sessions:user-overflow-race",
                                f"chat:session:gen:{overflow_race_sid}",
                                f"chat:session:clear-compat:{overflow_race_sid}",
                                overflow_race_sid,
                                "",
                                "user-overflow-race",
                            )
                        return result

                    client.eval = _eval_overflow_clear_during_migration
                    await history_svc._migrate_single_session_alias(
                        overflow_race_raw_sid,
                        overflow_race_sid,
                        expected_owner="user-overflow-race",
                    )
                    client.eval = original_eval_overflow
                    self.assertTrue(overflow_cleared_during_migration)
                    self.assertEqual(
                        await client.get(
                            f"chat:session:clear-compat:{overflow_race_sid}"
                        ),
                        "counter-reset",
                    )
                    self.assertEqual(
                        await client.ttl(
                            f"chat:session:clear-compat:{overflow_race_sid}"
                        ),
                        -1,
                    )
                    self.assertEqual(
                        await client.exists(f"chat:history:{overflow_race_raw_sid}"),
                        0,
                    )
                    self.assertEqual(
                        await client.llen(f"chat:history:{overflow_race_sid}"), 0
                    )
                    self.assertIsNone(
                        await client.get(f"chat:session:meta:{overflow_race_sid}")
                    )

                    # A clear after an expired preflight deadline is still detected
                    # when the writer records its generation change.
                    expiry_race_sid = "extended-expiry-clear-race"
                    expiry_race_raw_sid = f"  {expiry_race_sid}  "
                    expiry_race_user = "user-extended-expiry"
                    expiry_race_zset = f"chat:user:sessions:{expiry_race_user}"
                    await client.set(
                        f"chat:session:meta:{expiry_race_raw_sid}",
                        json.dumps(
                            {
                                "session_id": expiry_race_raw_sid,
                                "user_id": expiry_race_user,
                            }
                        ),
                    )
                    await client.rpush(
                        f"chat:history:{expiry_race_raw_sid}",
                        json.dumps({"role": "user", "content": "legacy row"}),
                    )
                    await client.set(
                        f"chat:session:meta:{expiry_race_sid}",
                        json.dumps(
                            {
                                "session_id": expiry_race_sid,
                                "user_id": expiry_race_user,
                            }
                        ),
                        px=100,
                    )
                    await client.rpush(
                        f"chat:history:{expiry_race_sid}",
                        json.dumps({"role": "user", "content": "canonical row"}),
                    )
                    await client.pexpire(f"chat:history:{expiry_race_sid}", 100)
                    await client.zadd(expiry_race_zset, {expiry_race_sid: 1700000000.0})
                    await client.pexpire(expiry_race_zset, 100)
                    original_eval_expiry_race = client.eval
                    cleared_expiry_race = False

                    async def _eval_clear_after_expiry_deadline(
                        script: str, numkeys: int, *args: Any
                    ) -> Any:
                        nonlocal cleared_expiry_race
                        result = await original_eval_expiry_race(script, numkeys, *args)
                        if (
                            not cleared_expiry_race
                            and script == _ATOMIC_STAGE_LIST_CHUNK_LUA
                            and str(args[0]).startswith(
                                f"chat:history:{expiry_race_sid}:migrating:"
                            )
                        ):
                            cleared_expiry_race = True
                            client.eval = original_eval_expiry_race
                            await asyncio.sleep(0.15)
                            await client.set(
                                f"chat:session:meta:{expiry_race_sid}",
                                json.dumps(
                                    {
                                        "session_id": expiry_race_sid,
                                        "user_id": expiry_race_user,
                                    }
                                ),
                                ex=10,
                            )
                            await client.rpush(
                                f"chat:history:{expiry_race_sid}",
                                json.dumps({"role": "user", "content": "extended row"}),
                            )
                            await client.expire(f"chat:history:{expiry_race_sid}", 10)
                            await client.zadd(
                                expiry_race_zset,
                                {expiry_race_sid: 1700000001.0},
                            )
                            await client.expire(expiry_race_zset, 10)
                            await client.incr(f"chat:session:gen:{expiry_race_sid}")
                            await client.delete(
                                f"chat:session:meta:{expiry_race_sid}",
                                f"chat:history:{expiry_race_sid}",
                            )
                            await client.zrem(expiry_race_zset, expiry_race_sid)
                        return result

                    client.eval = _eval_clear_after_expiry_deadline
                    await history_svc._migrate_single_session_alias(
                        expiry_race_raw_sid,
                        expiry_race_sid,
                        expected_owner=expiry_race_user,
                    )
                    client.eval = original_eval_expiry_race
                    self.assertTrue(cleared_expiry_race)
                    self.assertEqual(
                        await client.llen(f"chat:history:{expiry_race_sid}"), 0
                    )
                    self.assertEqual(
                        await client.exists(f"chat:history:{expiry_race_raw_sid}"),
                        0,
                    )

                    # signed int64 초과 generation도 안전하게 정규화하고 clear를 완료한다.
                    await client.set(
                        "chat:session:gen:overflow-clear-sid",
                        "9223372036854775808",
                        ex=60,
                    )
                    await client.rpush(
                        "chat:history:overflow-clear-sid",
                        json.dumps({"role": "user", "content": "clear"}),
                    )
                    await history_svc.clear_history("overflow-clear-sid")
                    self.assertEqual(
                        await client.get("chat:session:gen:overflow-clear-sid"), "1"
                    )
                    self.assertEqual(
                        await client.ttl("chat:session:gen:overflow-clear-sid"), -1
                    )
                    # 이후 추가 배치 스캔이 다시 돌아도 삭제된 세션·기록이 복원되지 않음
                    await history_svc.migrate_legacy_padded_aliases()
                    self.assertEqual(await client.llen("chat:history:clear-gen-sid"), 0)
                    self.assertIsNone(
                        await client.get("chat:session:meta:clear-gen-sid")
                    )

                    # 12-16 (21차 #5): 소유자 없는 레거시 데이터의 ZSET 증명이 사전 검사 후 사라지면 후속 단계에서 이관 중단(-7)
                    await client.set(
                        "chat:session:meta:  revoked-zproof  ",
                        json.dumps({"session_id": "  revoked-zproof  "}),
                    )
                    await client.rpush(
                        "chat:history:  revoked-zproof  ",
                        json.dumps({"role": "user", "content": "증명 철회 대화"}),
                    )
                    await client.zadd(
                        "chat:user:sessions:user-p5",
                        {"  revoked-zproof  ": 1700000000.0},
                    )
                    orig_eval_p5 = client.eval
                    revoked_p5 = False

                    async def _eval_revoke_zproof(
                        script: str, numkeys: int, *args: Any
                    ) -> Any:
                        nonlocal revoked_p5
                        res_p5 = await orig_eval_p5(script, numkeys, *args)
                        if (
                            not revoked_p5
                            and script == _ATOMIC_STAGE_LIST_CHUNK_LUA
                            and str(args[0]).startswith(
                                "chat:history:revoked-zproof:migrating:"
                            )
                        ):
                            revoked_p5 = True
                            await client.zrem(
                                "chat:user:sessions:user-p5", "  revoked-zproof  "
                            )
                        return res_p5

                    client.eval = _eval_revoke_zproof
                    self.assertIs(
                        await history_svc._migrate_single_session_alias(
                            "  revoked-zproof  ",
                            "revoked-zproof",
                            expected_owner="user-p5",
                        ),
                        False,
                    )
                    client.eval = orig_eval_p5
                    self.assertTrue(revoked_p5)
                    self.assertEqual(
                        await client.llen("chat:history:revoked-zproof"), 0
                    )
                    self.assertIsNone(
                        await client.get("chat:session:meta:revoked-zproof")
                    )

                    # 12-17 (21차 #6): 정규화 검증 후 ZSET 커밋 직전 소유자가 바뀌면 이전 소유자의 clean ZSET에 적재 차단
                    await client.set(
                        "chat:session:meta:z6-race-sid",
                        json.dumps(
                            {"session_id": "z6-race-sid", "user_id": "user-z6-old"}
                        ),
                    )
                    await client.zadd(
                        "chat:user:sessions:  user-z6-old  ",
                        {"z6-race-sid": 500.0},
                    )
                    orig_eval_z6 = client.eval
                    flipped_z6 = False

                    async def _eval_flip_z6_owner(
                        script: str, numkeys: int, *args: Any
                    ) -> Any:
                        nonlocal flipped_z6
                        if (
                            not flipped_z6
                            and script == _ATOMIC_COMMIT_USER_ZSET_BATCH_LUA
                            and str(args[0]) == "chat:user:sessions:  user-z6-old  "
                        ):
                            flipped_z6 = True
                            await client.set(
                                "chat:session:meta:z6-race-sid",
                                json.dumps(
                                    {
                                        "session_id": "z6-race-sid",
                                        "user_id": "user-z6-new",
                                    }
                                ),
                            )
                        return await orig_eval_z6(script, numkeys, *args)

                    client.eval = _eval_flip_z6_owner
                    await history_svc._migrate_user_zset_alias(
                        "  user-z6-old  ", "user-z6-old"
                    )
                    client.eval = orig_eval_z6
                    self.assertTrue(flipped_z6)
                    self.assertIsNone(
                        await client.zscore(
                            "chat:user:sessions:user-z6-old", "z6-race-sid"
                        )
                    )
                    # 22차 #11 검증: 거부된 커밋 이후에도 원시 패딩 사용자 ZSET 항목이 유실되지 않고 보존됨
                    self.assertEqual(
                        await client.zscore(
                            "chat:user:sessions:  user-z6-old  ", "z6-race-sid"
                        ),
                        500.0,
                    )

                    # 12-18 (21차 #8/#9/#10 & #11): dedup 키 우선 매칭(WRONGTYPE 방지) 및 ':migrating:' 포함 유효 패딩 ID 정상 이관
                    await client.set(
                        "chat:session:meta:  dedup-only-sid  ",
                        json.dumps(
                            {
                                "session_id": "  dedup-only-sid  ",
                                "user_id": "user-dedup-scan",
                            }
                        ),
                    )
                    await client.sadd(
                        "chat:history:dedup:  dedup-only-sid  ", "msg:m-d1"
                    )
                    await client.set(
                        "chat:session:meta:  sess:migrating:custom  ",
                        json.dumps(
                            {
                                "session_id": "  sess:migrating:custom  ",
                                "user_id": "user-mig-id",
                            }
                        ),
                    )
                    await client.rpush(
                        "chat:history:  sess:migrating:custom  ",
                        json.dumps({"role": "user", "content": "특수문자 ID 보존"}),
                    )
                    scan_migrated = await history_svc.migrate_legacy_padded_aliases()
                    self.assertGreaterEqual(scan_migrated, 2)
                    self.assertIsNotNone(
                        await client.get("chat:session:meta:dedup-only-sid")
                    )
                    # 22차 #12 검증: dedup 멤버가 정규 dedup 키로 보존되고 패딩 dedup 키는 제거됨
                    self.assertEqual(
                        await client.smembers("chat:history:dedup:dedup-only-sid"),
                        {"msg:m-d1"},
                    )
                    self.assertEqual(
                        await client.exists("chat:history:dedup:  dedup-only-sid  "),
                        0,
                    )
                    # 23차 #5: 대형 dedup 집합도 배치 단위로 이관하고 원본을 비움
                    await client.set(
                        "chat:session:meta:  batch-dedup-sid  ",
                        json.dumps(
                            {
                                "session_id": "  batch-dedup-sid  ",
                                "user_id": "user-batch-dedup",
                            }
                        ),
                    )
                    await client.sadd(
                        "chat:history:dedup:  batch-dedup-sid  ",
                        *(f"message:{idx}" for idx in range(250)),
                    )
                    original_eval_batch = client.eval
                    dedup_batch_sizes: List[int] = []

                    async def _track_dedup_batches(
                        script: str, numkeys: int, *args: Any
                    ) -> Any:
                        if script == _ATOMIC_MIGRATE_EMPTY_HIST_DEDUP_LUA:
                            dedup_batch_sizes.append(int(args[19]))
                        return await original_eval_batch(script, numkeys, *args)

                    client.eval = _track_dedup_batches
                    await history_svc.get_history("  batch-dedup-sid  ", limit=None)
                    client.eval = original_eval_batch
                    self.assertGreaterEqual(len(dedup_batch_sizes), 3)
                    self.assertTrue(
                        all(size <= _MIGRATION_BATCH_SIZE for size in dedup_batch_sizes)
                    )
                    self.assertEqual(
                        await client.scard("chat:history:dedup:batch-dedup-sid"),
                        250,
                    )
                    self.assertEqual(
                        await client.exists("chat:history:dedup:  batch-dedup-sid  "),
                        0,
                    )
                    mig_custom_hist = await history_svc.get_history(
                        "sess:migrating:custom", limit=None
                    )
                    self.assertEqual(
                        [m.content for m in mig_custom_hist], ["특수문자 ID 보존"]
                    )

                    # 12-19 (21차 #7): 프로덕션 스케줄러 run_legacy_padded_alias_migration 및 start_scheduler 등록 검증
                    from backend.services.scheduler_service import (  # type: ignore[import, import-untyped, reportMissingImports]
                        run_legacy_padded_alias_migration,
                        scheduler,
                        start_scheduler,
                    )

                    await client.set(
                        "chat:session:meta:  sched-mig-sid  ",
                        json.dumps(
                            {
                                "session_id": "  sched-mig-sid  ",
                                "user_id": "user-sched",
                            }
                        ),
                    )
                    sched_count = await run_legacy_padded_alias_migration(history_svc)
                    self.assertGreaterEqual(sched_count, 1)
                    self.assertIsNotNone(
                        await client.get("chat:session:meta:sched-mig-sid")
                    )
                    offline_svc = MagicMock()
                    offline_svc.migrate_legacy_padded_aliases = AsyncMock(
                        side_effect=RedisUnavailableError("down")
                    )
                    self.assertEqual(
                        await run_legacy_padded_alias_migration(offline_svc), 0
                    )
                    with patch.object(scheduler, "start"):
                        start_scheduler()
                        job_ids = {j.id for j in scheduler.get_jobs()}
                    self.assertIn("legacy_padded_alias_migration", job_ids)

                    # 12-20 (22차 #1 & #2): canonical clear 후 남아 있던 패딩 별칭을 이후 스캔해도 삭제 기록 복원 차단(피드백만 보존)
                    await client.set(
                        "chat:session:meta:c22-later-sid",
                        json.dumps(
                            {
                                "session_id": "c22-later-sid",
                                "user_id": "user-c22",
                            }
                        ),
                    )
                    await client.zadd(
                        "chat:user:sessions:user-c22",
                        {"c22-later-sid": 1700000000.0},
                    )
                    await client.set(
                        "chat:session:meta:  c22-later-sid  ",
                        json.dumps(
                            {
                                "session_id": "  c22-later-sid  ",
                                "user_id": "user-c22",
                            }
                        ),
                    )
                    await client.rpush(
                        "chat:history:  c22-later-sid  ",
                        json.dumps({"role": "user", "content": "삭제 후 부활 금지"}),
                    )
                    await client.hset(
                        "chat:feedback:  c22-later-sid  ",
                        "m-c22-fb",
                        json.dumps(
                            {"rating": "up", "timestamp": "2025-01-01T00:00:00+00:00"}
                        ),
                    )
                    await history_svc.clear_history("c22-later-sid", "user-c22")
                    first_marker = await client.get("chat:session:gen:c22-later-sid")
                    self.assertIsNotNone(first_marker)
                    self.assertEqual(
                        await client.ttl("chat:session:gen:c22-later-sid"), -1
                    )
                    await history_svc.migrate_legacy_padded_aliases()
                    self.assertEqual(await client.llen("chat:history:c22-later-sid"), 0)
                    self.assertIsNone(
                        await client.get("chat:session:meta:c22-later-sid")
                    )
                    self.assertEqual(
                        [
                            f["message_id"]
                            for f in await history_svc.get_session_feedback(
                                "c22-later-sid", limit=10
                            )
                        ],
                        ["m-c22-fb"],
                    )
                    await history_svc.migrate_legacy_padded_aliases()
                    self.assertEqual(
                        await client.ttl("chat:session:gen:c22-later-sid"), -1
                    )
                    # 삭제 generation은 정수 카운터라 이전 clear 스크립트와 호환됨 (#1)
                    await history_svc.clear_history("c22-later-sid", "user-c22")
                    second_marker = await client.get("chat:session:gen:c22-later-sid")
                    self.assertGreater(int(second_marker), int(first_marker))

                    await client.set(
                        "chat:session:gen:legacy-uuid-marker",
                        "legacy-uuid-token",
                        ex=60,
                    )
                    await client.set("chat:session:gen:normalize-race", "2")
                    normalize_race_result = await client.eval(
                        _ATOMIC_NORMALIZE_CLEAR_MARKER_LUA,
                        2,
                        "chat:session:gen:normalize-race",
                        "chat:session:clear-compat:normalize-race",
                        "legacy-uuid-token",
                    )
                    self.assertEqual(normalize_race_result, 0)
                    self.assertEqual(
                        await client.get("chat:session:gen:normalize-race"), "2"
                    )
                    await history_svc.migrate_legacy_padded_aliases()
                    self.assertEqual(
                        await client.get("chat:session:gen:legacy-uuid-marker"), "1"
                    )
                    self.assertEqual(
                        await client.ttl("chat:session:gen:legacy-uuid-marker"), -1
                    )
                    self.assertIsNotNone(
                        await client.get("chat:session:clear-compat:legacy-uuid-marker")
                    )

                    # 12-21 (22차 #3): 구버전 인스턴스가 gen 키 없이 canonical 키만 직접 삭제해도 최신 이관이 감지·준수
                    await client.set(
                        "chat:session:meta:  old-clear-sid  ",
                        json.dumps(
                            {
                                "session_id": "  old-clear-sid  ",
                                "user_id": "user-oldc",
                            }
                        ),
                    )
                    await client.rpush(
                        "chat:history:  old-clear-sid  ",
                        json.dumps({"role": "user", "content": "구버전 삭제 대상"}),
                    )
                    await client.set(
                        "chat:session:meta:old-clear-sid",
                        json.dumps(
                            {
                                "session_id": "old-clear-sid",
                                "user_id": "user-oldc",
                            }
                        ),
                    )
                    orig_eval_oc = client.eval
                    did_old_clear = False

                    async def _eval_older_instance_clear(
                        script: str, numkeys: int, *args: Any
                    ) -> Any:
                        nonlocal did_old_clear
                        res_oc = await orig_eval_oc(script, numkeys, *args)
                        if (
                            not did_old_clear
                            and script == _ATOMIC_STAGE_LIST_CHUNK_LUA
                            and str(args[0]).startswith(
                                "chat:history:old-clear-sid:migrating:"
                            )
                        ):
                            did_old_clear = True
                            await client.delete(
                                "chat:session:meta:old-clear-sid",
                                "chat:history:old-clear-sid",
                                "chat:history:dedup:old-clear-sid",
                            )
                        return res_oc

                    client.eval = _eval_older_instance_clear
                    self.assertIs(
                        await history_svc._migrate_single_session_alias(
                            "  old-clear-sid  ",
                            "old-clear-sid",
                            expected_owner="user-oldc",
                        ),
                        True,
                    )
                    client.eval = orig_eval_oc
                    self.assertTrue(did_old_clear)
                    self.assertEqual(await client.llen("chat:history:old-clear-sid"), 0)
                    self.assertIsNone(
                        await client.get("chat:session:meta:old-clear-sid")
                    )

                    # 23차 #7: clear가 history commit보다 먼저 ZSET 증명을 제거해도
                    # preflight 소유권으로 feedback만 이관하고 history는 복원하지 않음.
                    await client.set(
                        "chat:session:meta:  feedback-clear-race  ",
                        json.dumps({"session_id": "  feedback-clear-race  "}),
                    )
                    await client.rpush(
                        "chat:history:  feedback-clear-race  ",
                        json.dumps({"role": "user", "content": "clear race"}),
                    )
                    await client.hset(
                        "chat:feedback:  feedback-clear-race  ",
                        "m-feedback-race",
                        json.dumps(
                            {"rating": "up", "timestamp": "2025-01-01T00:00:00+00:00"}
                        ),
                    )
                    await client.zadd(
                        "chat:user:sessions:user-feedback-race",
                        {"feedback-clear-race": 1700000000.0},
                    )
                    orig_eval_fcr = client.eval
                    cleared_fcr = False

                    async def _eval_clear_before_history_commit(
                        script: str, numkeys: int, *args: Any
                    ) -> Any:
                        nonlocal cleared_fcr
                        result = await orig_eval_fcr(script, numkeys, *args)
                        if (
                            not cleared_fcr
                            and script == _ATOMIC_STAGE_LIST_CHUNK_LUA
                            and str(args[0]).startswith(
                                "chat:history:feedback-clear-race:migrating:"
                            )
                        ):
                            cleared_fcr = True
                            await client.zrem(
                                "chat:user:sessions:user-feedback-race",
                                "feedback-clear-race",
                            )
                            await client.delete(
                                "chat:history:feedback-clear-race",
                                "chat:session:meta:feedback-clear-race",
                            )
                            await client.incr("chat:session:gen:feedback-clear-race")
                        return result

                    client.eval = _eval_clear_before_history_commit
                    await history_svc._migrate_single_session_alias(
                        "  feedback-clear-race  ",
                        "feedback-clear-race",
                        expected_owner="user-feedback-race",
                    )
                    client.eval = orig_eval_fcr
                    self.assertTrue(cleared_fcr)
                    self.assertEqual(
                        await client.llen("chat:history:feedback-clear-race"), 0
                    )
                    self.assertEqual(
                        await client.hlen("chat:feedback:feedback-clear-race"), 1
                    )
                    self.assertEqual(
                        await client.exists("chat:feedback:  feedback-clear-race  "),
                        0,
                    )

                    # 23차 #4: canonical TTL 만료는 구버전 clear로 오인하지 않고 raw history 보존
                    await client.set(
                        "chat:session:meta:  expiring-alias-sid  ",
                        json.dumps(
                            {
                                "session_id": "  expiring-alias-sid  ",
                                "user_id": "user-expiry",
                            }
                        ),
                    )
                    await client.rpush(
                        "chat:history:  expiring-alias-sid  ",
                        json.dumps({"role": "user", "content": "expired canonical"}),
                    )
                    await client.set(
                        "chat:session:meta:expiring-alias-sid",
                        json.dumps(
                            {
                                "session_id": "expiring-alias-sid",
                                "user_id": "user-expiry",
                            }
                        ),
                        px=100,
                    )
                    await client.rpush(
                        "chat:history:expiring-alias-sid",
                        json.dumps({"role": "user", "content": "expired old row"}),
                    )
                    await client.pexpire("chat:history:expiring-alias-sid", 100)
                    await client.zadd(
                        "chat:user:sessions:user-expiry",
                        {"expiring-alias-sid": 1700000000.0},
                    )
                    orig_eval_exp = client.eval
                    expired_during_migration = False

                    async def _eval_expire_canonical_during_migration(
                        script: str, numkeys: int, *args: Any
                    ) -> Any:
                        nonlocal expired_during_migration
                        if (
                            not expired_during_migration
                            and script == _ATOMIC_STAGE_LIST_CHUNK_LUA
                            and str(args[0]).startswith(
                                "chat:history:expiring-alias-sid:migrating:"
                            )
                        ):
                            expired_during_migration = True
                            await asyncio.sleep(0.15)
                        return await orig_eval_exp(script, numkeys, *args)

                    client.eval = _eval_expire_canonical_during_migration
                    await history_svc._migrate_single_session_alias(
                        "  expiring-alias-sid  ",
                        "expiring-alias-sid",
                        expected_owner="user-expiry",
                    )
                    client.eval = orig_eval_exp
                    self.assertTrue(expired_during_migration)
                    migrated_expiry_history = await history_svc.get_history(
                        "expiring-alias-sid", limit=None
                    )
                    self.assertIn(
                        "expired canonical",
                        [message.content for message in migrated_expiry_history],
                    )

                    # 12-22 (22차 #6): temp_fb가 스테이징 후 만료/삭제되어도 raw_fb를 삭제하지 않고 재시도로 복구
                    await client.set(
                        "chat:session:meta:  fb-evict-sid  ",
                        json.dumps(
                            {
                                "session_id": "  fb-evict-sid  ",
                                "user_id": "user-fbe",
                            }
                        ),
                    )
                    await client.hset(
                        "chat:feedback:  fb-evict-sid  ",
                        "m-fbe-1",
                        json.dumps(
                            {"rating": "up", "timestamp": "2025-01-01T00:00:00+00:00"}
                        ),
                    )
                    orig_eval_fbe = client.eval
                    evicted_once = False

                    async def _eval_evict_temp_fb(
                        script: str, numkeys: int, *args: Any
                    ) -> Any:
                        nonlocal evicted_once
                        if (
                            not evicted_once
                            and script == _ATOMIC_COMMIT_MIGRATED_FEEDBACK_LUA
                            and str(args[0]) == "chat:feedback:  fb-evict-sid  "
                        ):
                            evicted_once = True
                            await client.delete(args[2])
                        return await orig_eval_fbe(script, numkeys, *args)

                    client.eval = _eval_evict_temp_fb
                    fbe_res = await history_svc.get_session_feedback(
                        "  fb-evict-sid  ", limit=5
                    )
                    client.eval = orig_eval_fbe
                    self.assertTrue(evicted_once)
                    self.assertEqual([f["message_id"] for f in fbe_res], ["m-fbe-1"])

                    # 12-23 (22차 #7/#8): 소유자 없는 레거시 별칭 읽기 시 build_agent_state_and_graph가 user_id ZSET 증명을 전달해 허용
                    await client.set(
                        "chat:session:meta:  zproof-read-sid  ",
                        json.dumps({"session_id": "  zproof-read-sid  "}),
                    )
                    await client.rpush(
                        "chat:history:  zproof-read-sid  ",
                        json.dumps({"role": "user", "content": "ZSET 증명 읽기 성공"}),
                    )
                    await client.zadd(
                        "chat:user:sessions:user-zread",
                        {"  zproof-read-sid  ": 1700000000.0},
                    )
                    with patch.object(
                        cs_test,
                        "_rephrase_query",
                        new=AsyncMock(return_value="ZSET 질문"),
                    ):
                        state_res, _ = await cs_test.build_agent_state_and_graph(
                            query="ZSET 질문",
                            user_id="user-zread",
                            session_id="  zproof-read-sid  ",
                        )
                    self.assertEqual(len(state_res["messages"]), 2)
                    self.assertEqual(
                        [m.content for m in state_res["messages"]],
                        ["ZSET 증명 읽기 성공", "ZSET 질문"],
                    )

                    # 23차 #8: dedup 네임스페이스와 충돌하는 세션은 이관하지 않고 원본을 보존
                    await client.set(
                        "chat:session:meta:dedup:prefixed-sid  ",
                        json.dumps(
                            {
                                "session_id": "dedup:prefixed-sid  ",
                                "user_id": "user-d9",
                            }
                        ),
                    )
                    await client.rpush(
                        "chat:history:dedup:prefixed-sid  ",
                        json.dumps({"role": "user", "content": "dedup 접두 세션"}),
                    )
                    await history_svc.migrate_legacy_padded_aliases()
                    self.assertEqual(
                        await client.llen("chat:history:dedup:prefixed-sid  "), 1
                    )
                    with self.assertRaises(ValueError):
                        await history_svc.get_history("dedup:prefixed-sid", limit=None)
            finally:
                await client.aclose()
                proc.terminate()
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()

    async def test_chat_stream_endpoint_saves_history_on_done(self) -> None:
        """활성 /api/chat/stream 엔드포인트의 DoneChunk 저장, 소유권 검증(403), 빈 응답 스킵, 저장 실패 ErrorChunk를 검증."""
        from fastapi import HTTPException
        from starlette.requests import Request

        from backend.api.endpoints.chat_stream import stream_chat_endpoint
        from backend.api.models import ChatQueryRequest
        from backend.schemas.streaming import DoneChunk, ReplaceChunk, TokenChunk

        body = ChatQueryRequest(
            query="라이브 스트림 질의",
            user_id="test-user",
            session_id=_TEST_SESSION_ID,
            request_id="req-stream-001",
            turn_id="turn-stream-001",
        )
        request = MagicMock(spec=Request)
        request.headers = {}
        request.is_disconnected = AsyncMock(return_value=False)

        async def _verify_owner(sid: str, uid: str) -> bool:
            return sid == _TEST_SESSION_ID and uid == "test-user"

        mock_chat_service = MagicMock()
        mock_chat_service.chat_history_service = MagicMock()
        mock_chat_service.chat_history_service.verify_session_owner = AsyncMock(
            side_effect=_verify_owner
        )
        mock_chat_service.chat_history_service.cleanup_empty_claimed_session = (
            AsyncMock(return_value=True)
        )
        mock_chat_service.build_agent_state_and_graph = AsyncMock(
            return_value=({}, MagicMock())
        )
        mock_chat_service._save_chat_history = AsyncMock(return_value=True)

        async def _fake_stream(*_args: Any, **_kwargs: Any):
            yield TokenChunk(data="부분 토큰")
            yield ReplaceChunk(data="최종 폴백 응답")
            yield DoneChunk()

        with (
            patch(
                "backend.api.endpoints.chat_stream.get_cached_global_pepper",
                new_callable=AsyncMock,
                return_value="test-pepper",
            ),
            patch(
                "backend.services.chat_service.get_chat_service",
                return_value=mock_chat_service,
            ),
            patch(
                "backend.agent.streaming.stream_agent_response",
                side_effect=_fake_stream,
            ),
        ):
            response = await stream_chat_endpoint(
                request=request,
                body=body,
                current_sse_count=1,
            )
            events = [ev async for ev in response.body_iterator]

        self.assertTrue(len(events) >= 3)
        mock_chat_service.chat_history_service.verify_session_owner.assert_awaited_with(
            _TEST_SESSION_ID, "test-user"
        )
        mock_chat_service._save_chat_history.assert_awaited_once_with(
            session_id=_TEST_SESSION_ID,
            query="라이브 스트림 질의",
            full_content="최종 폴백 응답",
            message_id="req-stream-001",
            turn_id="turn-stream-001",
            user_id="test-user",
        )

        # 타인의 session_id 요청 시 403 차단 검증 (인자 전달 포함)
        other_user_body = body.model_copy(update={"user_id": "other-user"})
        with (
            patch(
                "backend.services.chat_service.get_chat_service",
                return_value=mock_chat_service,
            ),
            self.assertRaises(HTTPException) as ctx,
        ):
            await stream_chat_endpoint(
                request=request,
                body=other_user_body,
                current_sse_count=1,
            )
        self.assertEqual(ctx.exception.status_code, 403)
        mock_chat_service.chat_history_service.verify_session_owner.assert_awaited_with(
            _TEST_SESSION_ID, "other-user"
        )

        # 저장 실패 시 DoneChunk 대신 HISTORY_SAVE_FAILED ErrorChunk 발행 검증
        mock_chat_service.chat_history_service.verify_session_owner = AsyncMock(
            return_value=True
        )
        mock_chat_service._save_chat_history = AsyncMock(
            side_effect=RuntimeError("redis down")
        )
        with (
            patch(
                "backend.api.endpoints.chat_stream.get_cached_global_pepper",
                new_callable=AsyncMock,
                return_value="test-pepper",
            ),
            patch(
                "backend.services.chat_service.get_chat_service",
                return_value=mock_chat_service,
            ),
            patch(
                "backend.agent.streaming.stream_agent_response",
                side_effect=_fake_stream,
            ),
        ):
            err_response = await stream_chat_endpoint(
                request=request,
                body=body,
                current_sse_count=1,
            )
            err_events = [ev async for ev in err_response.body_iterator]
        last_err_event = err_events[-1]
        assert isinstance(last_err_event, dict)
        self.assertEqual(last_err_event["event"], "error")
        self.assertIn("HISTORY_SAVE_FAILED", str(last_err_event["data"]))
        self.assertFalse(
            any(isinstance(ev, dict) and ev.get("event") == "done" for ev in err_events)
        )

        # 빈 응답(DoneChunk만 발행) 시 _save_chat_history 건너뜀 검증
        async def _empty_stream(*_args: Any, **_kwargs: Any):
            yield DoneChunk()

        mock_chat_service._save_chat_history = AsyncMock(return_value=True)
        with (
            patch(
                "backend.api.endpoints.chat_stream.get_cached_global_pepper",
                new_callable=AsyncMock,
                return_value="test-pepper",
            ),
            patch(
                "backend.services.chat_service.get_chat_service",
                return_value=mock_chat_service,
            ),
            patch(
                "backend.agent.streaming.stream_agent_response",
                side_effect=_empty_stream,
            ),
        ):
            empty_response = await stream_chat_endpoint(
                request=request,
                body=body,
                current_sse_count=1,
            )
            empty_events = [ev async for ev in empty_response.body_iterator]
        last_empty_event = empty_events[-1]
        assert isinstance(last_empty_event, dict)
        self.assertEqual(last_empty_event["event"], "done")
        mock_chat_service._save_chat_history.assert_not_awaited()
        mock_chat_service.chat_history_service.cleanup_empty_claimed_session.assert_awaited_with(
            _TEST_SESSION_ID, "test-user"
        )

        # Bearer 토큰 인증 주체(verify_token -> {"id": ...}) 검증 및 불일치(403) 차단 검증
        auth_request = MagicMock(spec=Request)
        auth_request.headers = {"Authorization": "Bearer valid-jwt-token"}
        auth_request.is_disconnected = AsyncMock(return_value=False)
        auth_body = body.model_copy(update={"user_id": "auth-user-1"})

        async def _verify_auth_owner(sid: str, uid: str) -> bool:
            return sid == _TEST_SESSION_ID and uid == "auth-user-1"

        mock_chat_service.chat_history_service.verify_session_owner = AsyncMock(
            side_effect=_verify_auth_owner
        )
        with (
            patch(
                "backend.api.deps.verify_token",
                return_value={
                    "id": "auth-user-1",
                    "username": "auth-user-1",
                    "role": "user",
                },
            ),
            patch(
                "backend.api.endpoints.chat_stream.get_cached_global_pepper",
                new_callable=AsyncMock,
                return_value="test-pepper",
            ),
            patch(
                "backend.services.chat_service.get_chat_service",
                return_value=mock_chat_service,
            ),
            patch(
                "backend.agent.streaming.stream_agent_response",
                side_effect=_fake_stream,
            ),
        ):
            auth_response = await stream_chat_endpoint(
                request=auth_request,
                body=auth_body,
                current_sse_count=1,
            )
            _ = [ev async for ev in auth_response.body_iterator]
        mock_chat_service.chat_history_service.verify_session_owner.assert_awaited_with(
            _TEST_SESSION_ID, "auth-user-1"
        )

        with (
            patch(
                "backend.api.deps.verify_token",
                return_value={
                    "id": "auth-user-1",
                    "username": "auth-user-1",
                    "role": "user",
                },
            ),
            self.assertRaises(HTTPException) as mismatch_ctx,
        ):
            await stream_chat_endpoint(
                request=auth_request,
                body=body.model_copy(update={"user_id": "spoofed-user"}),
                current_sse_count=1,
            )
        self.assertEqual(mismatch_ctx.exception.status_code, 403)


if __name__ == "__main__":
    unittest.main()
