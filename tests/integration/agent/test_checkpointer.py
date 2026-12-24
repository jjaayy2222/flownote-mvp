"""
tests/integration/agent/test_checkpointer.py

Redis Checkpointer를 사용한 LangGraph 상태 복구(Persistence) 통합 테스트.

실행 방법:
    # Redis 서버가 실행 중인지 확인
    redis-cli ping  # PONG이 나와야 함

    # 환경변수 설정 확인
    export REDIS_URL=redis://localhost:6379

    # 테스트 실행
    python -m pytest tests/integration/agent/test_checkpointer.py -v
"""

import os
import uuid

import pytest
from dotenv import load_dotenv
from langchain_core.runnables import RunnableConfig

from backend.agent.state import AgentState

# 테스트 환경 변수 로드
load_dotenv()

# Redis 가용 여부 확인 (없으면 테스트 스킵)
REDIS_URL = os.getenv("REDIS_URL")
try:
    from langgraph.checkpoint.redis import ShallowRedisSaver

    _REDIS_AVAILABLE = True
except ImportError:
    _REDIS_AVAILABLE = False


def _is_redis_reachable() -> bool:
    """Redis 서버에 실제로 연결 가능하고 RedisJSON을 지원하는지 확인합니다."""
    if not REDIS_URL:
        return False
    try:
        import redis

        client = redis.from_url(REDIS_URL, socket_connect_timeout=1)
        if not client.ping():
            return False
        # ShallowRedisSaver도 내부적으로 JSON 명령어를 사용하므로 지원 여부 확인
        # 테스트용 임시 키로 JSON.SET 지원 여부 체크
        try:
            client.execute_command("JSON.SET", "__redis_check__", "$", '{"test": 1}')
            client.delete("__redis_check__")
            return True
        except Exception:
            # RedisJSON 모듈 미설치 시 스킵
            return False
    except Exception:
        return False


_REDIS_REACHABLE = _is_redis_reachable()

skip_if_no_redis = pytest.mark.skipif(
    not (_REDIS_AVAILABLE and _REDIS_REACHABLE),
    reason="Redis not available (REDIS_URL not set, package not installed, or server unreachable)",
)


@skip_if_no_redis
class TestRedisCheckpointer:
    """Redis Checkpointer를 사용한 상태 복구 테스트"""

    def test_checkpointer_initializes(self):
        """get_checkpointer()가 Redis 환경에서 RedisSaver를 반환하는지 검증"""
        from backend.agent.checkpointer import get_checkpointer

        checkpointer = get_checkpointer()

        # REDIS_URL이 설정된 환경에서는 ShallowRedisSaver가 반환되어야 함
        assert isinstance(checkpointer, ShallowRedisSaver), (
            f"Expected ShallowRedisSaver but got {type(checkpointer).__name__}. "
            "Check REDIS_URL and langgraph-checkpoint-redis installation."
        )

    @pytest.mark.asyncio
    async def test_workflow_state_persistence_with_thread_id(self):
        """
        thread_id를 사용하여 에이전트 상태가 Redis에 저장되고 복구되는지 검증.

        시나리오:
        1. 고유한 thread_id로 워크플로우 실행 (1회차)
        2. 동일한 thread_id로 워크플로우 상태 조회 (복구)
        3. 저장된 상태가 존재하는지 확인
        """
        from backend.agent.checkpointer import get_checkpointer
        from backend.agent.graph import create_workflow

        # 고유한 thread_id 생성 (테스트 격리)
        thread_id = f"test-thread-{uuid.uuid4()}"
        config = RunnableConfig(configurable={"thread_id": thread_id})

        # Checkpointer 초기화
        checkpointer = get_checkpointer()
        workflow = create_workflow(checkpointer=checkpointer)

        # 초기 상태 정의
        initial_state = AgentState(
            file_content="LangGraph Persistence Test Document",
            file_name="test_persistence.md",
            extracted_keywords=[],
            retrieved_context="",
            retry_count=0,
            confidence_score=0.0,
        )

        # 1회차 실행
        result = await workflow.ainvoke(initial_state, config=config)

        # 실행 결과 확인
        assert result is not None, "Workflow should return a result"

        # 2회차: 동일 thread_id로 상태 복구 확인
        # aget_state()로 저장된 상태를 가져옴
        saved_state = await workflow.aget_state(config)

        assert saved_state is not None, "State should be saved in Redis"
        assert saved_state.values is not None, "Saved state should have values"

    @pytest.mark.asyncio
    async def test_different_threads_are_isolated(self):
        """
        서로 다른 thread_id는 독립적인 상태를 가지는지 검증 (격리성 테스트).
        """
        from backend.agent.checkpointer import get_checkpointer
        from backend.agent.graph import create_workflow

        checkpointer = get_checkpointer()
        workflow = create_workflow(checkpointer=checkpointer)

        thread_id_1 = f"test-thread-{uuid.uuid4()}"
        thread_id_2 = f"test-thread-{uuid.uuid4()}"

        state_1 = AgentState(
            file_content="Document for Thread 1",
            file_name="thread1.md",
            extracted_keywords=[],
            retrieved_context="",
            retry_count=0,
            confidence_score=0.0,
        )
        state_2 = AgentState(
            file_content="Document for Thread 2",
            file_name="thread2.md",
            extracted_keywords=[],
            retrieved_context="",
            retry_count=0,
            confidence_score=0.0,
        )
        config_1 = RunnableConfig(configurable={"thread_id": thread_id_1})
        config_2 = RunnableConfig(configurable={"thread_id": thread_id_2})

        # 두 개의 독립적인 스레드 실행
        await workflow.ainvoke(state_1, config=config_1)
        await workflow.ainvoke(state_2, config=config_2)

        # 각 스레드의 상태 복구
        saved_1 = await workflow.aget_state(config_1)
        saved_2 = await workflow.aget_state(config_2)

        # 두 상태가 독립적으로 존재해야 함
        assert saved_1 is not None
        assert saved_2 is not None
        # 두 상태의 파일명이 서로 달라야 함
        assert saved_1.values.get("file_name") != saved_2.values.get("file_name")


class TestMemorySaverFallback:
    """Redis 없이 MemorySaver로 폴백되는 경우 테스트 (항상 실행)"""

    def test_checkpointer_falls_back_to_memory_saver(self, monkeypatch):
        """REDIS_URL이 없을 때 MemorySaver로 폴백되는지 검증"""
        from langgraph.checkpoint.memory import MemorySaver

        from backend.agent.checkpointer import get_checkpointer

        # REDIS_URL 환경변수 제거
        monkeypatch.delenv("REDIS_URL", raising=False)

        checkpointer = get_checkpointer()
        assert isinstance(
            checkpointer, MemorySaver
        ), "Should fall back to MemorySaver when REDIS_URL is not set"

    def test_checkpointer_falls_back_when_redis_unavailable(self, monkeypatch):
        """REDIS_URL이 설정되어 있지만 langgraph-checkpoint-redis가 없는 경우 MemorySaver로 폴백되는지 검증"""
        from langgraph.checkpoint.memory import MemorySaver

        from backend.agent import checkpointer as checkpointer_module

        # REDIS_URL이 설정된 상태에서 Redis 의존성이 없는 상황을 시뮬레이션
        monkeypatch.setenv("REDIS_URL", "redis://localhost:6379/0")
        monkeypatch.setattr(
            checkpointer_module,
            "_REDIS_AVAILABLE",
            False,
            raising=False,
        )

        checkpointer = checkpointer_module.get_checkpointer()
        assert isinstance(
            checkpointer, MemorySaver
        ), "Should fall back to MemorySaver when Redis backend is unavailable"

    @pytest.mark.asyncio
    async def test_workflow_runs_with_memory_saver(self, monkeypatch):
        """MemorySaver로도 워크플로우가 정상 실행되는지 검증"""
        from langgraph.checkpoint.memory import MemorySaver

        from backend.agent.graph import create_workflow

        monkeypatch.delenv("REDIS_URL", raising=False)

        thread_id = f"test-memory-{uuid.uuid4()}"
        config = RunnableConfig(configurable={"thread_id": thread_id})

        # MemorySaver 직접 주입
        workflow = create_workflow(checkpointer=MemorySaver())

        initial_state = AgentState(
            file_content="MemorySaver Test Document",
            file_name="memory_test.md",
            extracted_keywords=[],
            retrieved_context="",
            retry_count=0,
            confidence_score=0.0,
        )

        result = await workflow.ainvoke(initial_state, config=config)
        assert result is not None, "Workflow should run successfully with MemorySaver"
        saved_state = await workflow.aget_state(config)
        assert saved_state is not None
        assert not saved_state.next
