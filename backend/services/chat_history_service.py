# backend/services/chat_history_service.py

import contextlib
import json
import logging
import math
from datetime import datetime, timezone
from json import JSONDecodeError
from typing import Any, Dict, List, NoReturn, Optional, Tuple

import redis.exceptions

from backend.agent.chat.state import (  # type: ignore[import, import-untyped]
    FeedbackEntry,
)
from backend.agent.error_utils import build_meta  # type: ignore[import]
from backend.agent.error_utils import log_agent_error
from backend.api.models import ChatMessage  # type: ignore[import]
from backend.api.models.shared import RATING_DOWN  # type: ignore[import]
from backend.api.models.shared import RATING_NONE, RATING_UP, FeedbackRating
from backend.services.redis_pubsub import redis_client  # type: ignore[import]
from backend.utils import mask_pii_id  # type: ignore[import]

logger = logging.getLogger(__name__)

# ─────────────────────────────────────────────────────────────
# Redis 키 프리픽스 상수
# ─────────────────────────────────────────────────────────────
_HISTORY_PREFIX = "chat:history:"
_HISTORY_DEDUP_PREFIX = "chat:history:dedup:"
_SESSION_META_PREFIX = "chat:session:meta:"
_USER_SESSIONS_PREFIX = "chat:user:sessions:"
_FEEDBACK_PREFIX = "chat:feedback:"

# 외부 서비스(예: golden_dataset_service)에서 임포트 가능한 공개 상수.
# 단일 진실 공급원(SSOT): 피드백 키 프리픽스는 이 값에서만 변경하세요.
FEEDBACK_KEY_PREFIX: str = _FEEDBACK_PREFIX

# preview 최대 길이 (하드코딩 방지)
_PREVIEW_MAX_LEN = 80

# 히스토리 조회 API 최대 허용 건수 (DRY: 엔드포인트와 서비스 계층 공유)
MAX_HISTORY_LIMIT = 200

# 롤링 배포/만료/레거시 호환을 위한 bounded tail 스캔 크기 (O(1) 상수 크기)
_DEDUP_FALLBACK_SCAN_LIMIT = 20

# 피드백 통계 최대 반환 건수 (DRY: 엔드포인트와 서비스 계층 단일 진실 공급원)
MAX_FEEDBACK_STATS_LIMIT = 500

# 동일 (role, turn_id) 또는 message_id의 중복 저장을 Redis Set(O(1)) + 레거시/만료 백필로 차단하고,
# RPUSH 직전에 키 타입·메타/타임스탬프 무결성·소유권을 원자적으로 검증/선점하는 Lua 스크립트
_ATOMIC_ADD_MESSAGE_LUA = """
local key = KEYS[1]
local dedup_key = KEYS[2]
local meta_key = KEYS[3]
local user_sessions_key = KEYS[4]
local payload = ARGV[1]
local ttl = tonumber(ARGV[2])
local role = ARGV[3]
local turn_id = ARGV[4]
local message_id = ARGV[5]
local tail_limit = tonumber(ARGV[6]) or 20
local expected_user_id = ARGV[7] or ""
local now_iso = ARGV[8] or ""
local score = tonumber(ARGV[9]) or 0
local session_id = ARGV[10] or ""
local py_zscore = tonumber(ARGV[11]) or 0
local py_zscore_iso = ARGV[12] or ""

local function _trim(s)
    if type(s) ~= "string" then
        return ""
    end
    return string.match(s, "^%s*(.-)%s*$") or ""
end

local function _key_type(k)
    local t = redis.call("TYPE", k)
    if type(t) == "table" then
        return t["ok"] or ""
    end
    return tostring(t)
end

-- 모든 쓰기(SET/ZADD/RPUSH/SADD) 전에 키 타입을 선검증해 WRONGTYPE 부분 쓰기 방지
local t_key = _key_type(key)
if t_key ~= "none" and t_key ~= "list" then
    return -4
end
local t_dedup = _key_type(dedup_key)
if t_dedup ~= "none" and t_dedup ~= "set" then
    return -4
end
local t_meta = _key_type(meta_key)
if t_meta ~= "none" and t_meta ~= "string" then
    return -4
end
if expected_user_id ~= "" then
    local t_zset = _key_type(user_sessions_key)
    if t_zset ~= "none" and t_zset ~= "zset" then
        return -4
    end
end

local existing_meta_raw = redis.call("GET", meta_key)
local meta_obj = nil
local existing_meta_score = 0
if existing_meta_raw then
    if string.match(existing_meta_raw, "^%s*{") == nil then
        return -2
    end
    local ok_m, decoded_m = pcall(cjson.decode, existing_meta_raw)
    if not ok_m or type(decoded_m) ~= "table" or decoded_m[1] ~= nil then
        return -2
    end
    meta_obj = decoded_m
    if meta_obj["user_id"] ~= nil then
        if type(meta_obj["user_id"]) ~= "string" then
            return -2
        end
        local stored_owner = _trim(meta_obj["user_id"])
        if stored_owner == "" then
            return -2
        end
        if expected_user_id == "" or stored_owner ~= expected_user_id then
            return -3
        end
        meta_obj["user_id"] = stored_owner
    end
    if meta_obj["last_active_ts"] ~= nil then
        if type(meta_obj["last_active_ts"]) ~= "number" then
            return -5
        end
        existing_meta_score = meta_obj["last_active_ts"]
    end
    if meta_obj["last_active_at"] ~= nil then
        if type(meta_obj["last_active_at"]) ~= "string" or string.match(meta_obj["last_active_at"], "^%d%d%d%d%-%d%d%-%d%d") == nil then
            return -5
        end
    end
end

local msg_token = ""
if message_id ~= "" then
    msg_token = "msg:" .. message_id
    if redis.call("SISMEMBER", dedup_key, msg_token) == 1 then
        redis.call("EXPIRE", dedup_key, ttl)
        return 0
    end
end

local turn_token = ""
if turn_id ~= "" then
    turn_token = "turn:" .. role .. ":" .. turn_id
    if redis.call("SISMEMBER", dedup_key, turn_token) == 1 then
        redis.call("EXPIRE", dedup_key, ttl)
        return 0
    end
end

if turn_id ~= "" or message_id ~= "" then
    local dedup_exists = redis.call("EXISTS", dedup_key)
    local items = nil
    if dedup_exists == 0 then
        -- dedup Set이 없거나 만료된 세션은 1회 전체 스캔으로 기존 식별자를 백필해 20개 이전 턴도 누락 없이 차단
        items = redis.call("LRANGE", key, 0, -1)
    else
        items = redis.call("LRANGE", key, -tail_limit, -1)
    end
    local dup_found = false
    for _, raw in ipairs(items) do
        local ok, msg = pcall(cjson.decode, raw)
        if ok and type(msg) == "table" then
            if dedup_exists == 0 then
                if type(msg["message_id"]) == "string" and msg["message_id"] ~= "" then
                    redis.call("SADD", dedup_key, "msg:" .. msg["message_id"])
                end
                if type(msg["turn_id"]) == "string" and msg["turn_id"] ~= "" and type(msg["role"]) == "string" then
                    redis.call("SADD", dedup_key, "turn:" .. msg["role"] .. ":" .. msg["turn_id"])
                end
            end
            local matched_msg = (message_id ~= "" and msg["message_id"] == message_id)
            local matched_turn = (turn_id ~= "" and msg["role"] == role and msg["turn_id"] == turn_id)
            if matched_msg or matched_turn then
                dup_found = true
            end
        end
    end
    if dup_found then
        if msg_token ~= "" then
            redis.call("SADD", dedup_key, msg_token)
        end
        if turn_token ~= "" then
            redis.call("SADD", dedup_key, turn_token)
        end
        redis.call("EXPIRE", dedup_key, ttl)
        return 0
    end
end

-- 메타가 없거나 user_id가 비어 있는 기존 메타에 대해서는 RPUSH 직전 소유권을 원자적으로 선점해 경합 차단
if (not meta_obj or meta_obj["user_id"] == nil) and expected_user_id ~= "" and session_id ~= "" then
    local raw_zscore = redis.call("ZSCORE", user_sessions_key, session_id)
    local has_zscore = (raw_zscore ~= false and raw_zscore ~= nil)
    local existing_zscore = has_zscore and (tonumber(raw_zscore) or 0) or 0
    if has_zscore and existing_zscore > score and (math.abs(existing_zscore - py_zscore) > 1e-6 or py_zscore_iso == "") then
        return -6
    end
    local claim_score = math.max(existing_zscore, existing_meta_score, score)
    local claim_meta = meta_obj or {
        session_id = session_id,
        created_at = now_iso,
        ephemeral_claim = true
    }
    claim_meta["session_id"] = claim_meta["session_id"] or session_id
    claim_meta["created_at"] = claim_meta["created_at"] or now_iso
    claim_meta["user_id"] = expected_user_id
    if has_zscore and existing_zscore >= score and existing_zscore >= existing_meta_score and py_zscore_iso ~= "" then
        claim_meta["last_active_at"] = py_zscore_iso
        claim_meta["last_active_ts"] = existing_zscore
    elseif score > existing_meta_score or claim_meta["last_active_ts"] == nil then
        claim_meta["last_active_at"] = now_iso
        claim_meta["last_active_ts"] = score
    end
    redis.call("SET", meta_key, cjson.encode(claim_meta), "EX", ttl)
    redis.call("ZADD", user_sessions_key, claim_score, session_id)
    redis.call("EXPIRE", user_sessions_key, ttl)
end

redis.call("RPUSH", key, payload)
redis.call("EXPIRE", key, ttl)
if msg_token ~= "" then
    redis.call("SADD", dedup_key, msg_token)
end
if turn_token ~= "" then
    redis.call("SADD", dedup_key, turn_token)
end
redis.call("EXPIRE", dedup_key, ttl)
return 1
"""

# 세션 메타와 ZSET을 현재 Redis 값과 원자적으로 병합 갱신하는 Lua 스크립트
# - 손상/배열 메타데이터는 -2, 잘못된 타임스탬프는 -5, WRONGTYPE은 -4 반환으로 거부(조용한 덮어쓰기 금지)
# - KEYS[3]의 ZSET 소유자와 최신 meta.user_id가 다르면 -1 반환해 최신 소유자 ZSET 키로 재시도
# - 다른 소유자의 세션을 덮어쓰려 하면 -3 반환으로 차단
# - preserve_existing_fields=1(register_session)이면 동시 rename/메시지 업데이트를 덮어쓰지 않음
_ATOMIC_TOUCH_SESSION_LUA = """
local history_key = KEYS[1]
local meta_key = KEYS[2]
local user_sessions_key = KEYS[3]
local require_history_exists = ARGV[1]
local session_id = ARGV[2]
local explicit_user_id = ARGV[3]
local now_iso = ARGV[4]
local new_preview = ARGV[5]
local has_preview = ARGV[6]
local ttl = tonumber(ARGV[7])
local score = tonumber(ARGV[8])
local force_name = ARGV[9]
local has_force_name = ARGV[10]
local expected_zset_owner = ARGV[11]
local preserve_existing_fields = ARGV[12]
local legacy_existing_score = tonumber(ARGV[13]) or 0
local py_zscore = tonumber(ARGV[14]) or 0
local py_zscore_iso = ARGV[15] or ""

local function _trim(s)
    if type(s) ~= "string" then
        return ""
    end
    return string.match(s, "^%s*(.-)%s*$") or ""
end

local function _key_type(k)
    local t = redis.call("TYPE", k)
    if type(t) == "table" then
        return t["ok"] or ""
    end
    return tostring(t)
end

local t_hist = _key_type(history_key)
if t_hist ~= "none" and t_hist ~= "list" then
    return -4
end
local t_meta = _key_type(meta_key)
if t_meta ~= "none" and t_meta ~= "string" then
    return -4
end
if expected_zset_owner ~= "" then
    local t_zset = _key_type(user_sessions_key)
    if t_zset ~= "none" and t_zset ~= "zset" then
        return -4
    end
end

if require_history_exists == "1" and redis.call("EXISTS", history_key) == 0 then
    return 0
end

local meta = {}
local is_new_meta = true
local existing_raw = redis.call("GET", meta_key)
if existing_raw then
    if string.match(existing_raw, "^%s*{") == nil then
        return -2
    end
    local ok, decoded = pcall(cjson.decode, existing_raw)
    if not ok or type(decoded) ~= "table" or decoded[1] ~= nil then
        return -2
    end
    meta = decoded
    is_new_meta = false
end

local current_owner = ""
if meta["user_id"] ~= nil then
    if type(meta["user_id"]) ~= "string" then
        return -2
    end
    current_owner = _trim(meta["user_id"])
    if current_owner == "" then
        return -2
    end
end

if explicit_user_id ~= "" and current_owner ~= "" and current_owner ~= explicit_user_id then
    return -3
end

local effective_user_id = current_owner
if effective_user_id == "" then
    effective_user_id = explicit_user_id
end

if effective_user_id ~= expected_zset_owner then
    return -1
end

if meta["last_active_ts"] ~= nil and type(meta["last_active_ts"]) ~= "number" then
    return -5
end
if meta["last_active_at"] ~= nil then
    if type(meta["last_active_at"]) ~= "string" or string.match(meta["last_active_at"], "^%d%d%d%d%-%d%d%-%d%d") == nil then
        return -5
    end
end

local was_ephemeral_claim = (meta["ephemeral_claim"] == true)
meta["ephemeral_claim"] = nil
if not meta["session_id"] then
    meta["session_id"] = session_id
end
if not meta["created_at"] then
    meta["created_at"] = now_iso
end

local meta_score = (meta["last_active_ts"] ~= nil and meta["last_active_ts"]) or legacy_existing_score
local has_zscore = false
local existing_zscore = 0
if effective_user_id ~= "" then
    local raw_zscore = redis.call("ZSCORE", user_sessions_key, session_id)
    if raw_zscore ~= false and raw_zscore ~= nil then
        has_zscore = true
        existing_zscore = tonumber(raw_zscore) or 0
    end
end
local baseline_score = math.max(meta_score, existing_zscore)
local is_strictly_newer = (is_new_meta and not has_zscore) or (score > baseline_score)
local max_score = math.max(baseline_score, score)

if is_strictly_newer then
    meta["last_active_at"] = now_iso
    meta["last_active_ts"] = score
elseif has_zscore and existing_zscore > meta_score then
    if math.abs(existing_zscore - py_zscore) > 1e-6 or py_zscore_iso == "" then
        return -6
    end
    meta["last_active_at"] = py_zscore_iso
    meta["last_active_ts"] = existing_zscore
elseif not meta["last_active_ts"] and baseline_score > 0 then
    meta["last_active_ts"] = baseline_score
end

local is_preview_missing = (meta["preview"] == nil or meta["preview"] == cjson.null or meta["preview"] == "")
if has_preview == "1" then
    if preserve_existing_fields == "1" then
        if is_preview_missing then
            meta["preview"] = new_preview
        end
    elseif is_strictly_newer or (was_ephemeral_claim and is_preview_missing) or is_preview_missing then
        meta["preview"] = new_preview
    end
end

if has_force_name == "1" then
    if preserve_existing_fields == "1" then
        if meta["name"] == nil or meta["name"] == cjson.null or meta["name"] == "" then
            meta["name"] = force_name
        end
    else
        meta["name"] = force_name
    end
end

if effective_user_id ~= "" then
    meta["user_id"] = effective_user_id
end

redis.call("SET", meta_key, cjson.encode(meta), "EX", ttl)
if effective_user_id ~= "" then
    redis.call("ZADD", user_sessions_key, max_score, session_id)
    redis.call("EXPIRE", user_sessions_key, ttl)
end
return 1
"""

# 세션 히스토리·dedup Set·메타·선언된 소유자 ZSET 역색인을 단일 원자 연산으로 삭제하는 Lua 스크립트 (Redis Cluster KEYS 규약 준수)
_ATOMIC_CLEAR_HISTORY_LUA = """
local history_key = KEYS[1]
local dedup_key = KEYS[2]
local meta_key = KEYS[3]
local explicit_zset_key = KEYS[4]
local meta_zset_key = KEYS[5]
local session_id = ARGV[1]
local explicit_user_id = ARGV[2]
local expected_meta_user_id = ARGV[3]

local function _trim(s)
    if type(s) ~= "string" then
        return ""
    end
    return string.match(s, "^%s*(.-)%s*$") or ""
end

local meta_raw = redis.call("GET", meta_key)
if meta_raw and string.match(meta_raw, "^%s*{") ~= nil then
    local ok, meta = pcall(cjson.decode, meta_raw)
    if ok and type(meta) == "table" and meta[1] == nil and type(meta["user_id"]) == "string" then
        local latest_owner = _trim(meta["user_id"])
        if latest_owner ~= "" then
            if latest_owner ~= expected_meta_user_id and latest_owner ~= explicit_user_id then
                -- 극히 드문 동시 소유자 변경 경합: 호출자가 최신 owner의 KEYS[5]로 재시도하도록 중단
                return 0
            end
            if latest_owner == expected_meta_user_id then
                redis.call("ZREM", meta_zset_key, session_id)
            end
        end
    end
end
if explicit_user_id ~= "" then
    redis.call("ZREM", explicit_zset_key, session_id)
end

redis.call("DEL", history_key, dedup_key, meta_key)
return 1
"""

# 히스토리가 전혀 저장되지 않은 빈 세션만 안전하게 정리하는 Lua 스크립트
_ATOMIC_CLEANUP_EMPTY_SESSION_LUA = """
local history_key = KEYS[1]
local meta_key = KEYS[2]
local user_sessions_key = KEYS[3]
local session_id = ARGV[1]
local caller_user_id = ARGV[2]

local function _trim(s)
    if type(s) ~= "string" then
        return ""
    end
    return string.match(s, "^%s*(.-)%s*$") or ""
end

if redis.call("EXISTS", history_key) == 1 then
    return 0
end

local meta_raw = redis.call("GET", meta_key)
if not meta_raw or string.match(meta_raw, "^%s*{") == nil then
    return 0
end

local ok, meta = pcall(cjson.decode, meta_raw)
if not ok or type(meta) ~= "table" or meta[1] ~= nil then
    return 0
end
if type(meta["user_id"]) ~= "string" then
    return 0
end
local stored_owner = _trim(meta["user_id"])
if stored_owner == "" or stored_owner ~= caller_user_id or meta["ephemeral_claim"] ~= true or (meta["preview"] ~= nil and meta["preview"] ~= cjson.null) then
    return 0
end

redis.call("DEL", meta_key)
redis.call("ZREM", user_sessions_key, session_id)
return 1
"""

# 세션 메타데이터를 현재 Redis 값 기준으로 원자적으로 갱신(이름 변경/ephemeral_claim 제거)하는 Lua 스크립트
# 키가 이미 삭제된 경우에는 재생성하지 않으며, KEEPTTL 또는 EX로 TTL 유실/불일치를 차단한다.
_ATOMIC_UPDATE_SESSION_META_LUA = """
local meta_key = KEYS[1]
local new_name = ARGV[1]
local clear_ephemeral = ARGV[2]
local preserve_ttl = ARGV[3]
local ttl = tonumber(ARGV[4])

local raw = redis.call("GET", meta_key)
if not raw or string.match(raw, "^%s*{") == nil then
    return 0
end

local ok, meta = pcall(cjson.decode, raw)
if not ok or type(meta) ~= "table" or meta[1] ~= nil then
    return 0
end

if new_name ~= "" then
    meta["name"] = new_name
end
if clear_ephemeral == "1" then
    meta["ephemeral_claim"] = nil
end

local encoded = cjson.encode(meta)
if preserve_ttl == "1" then
    local current_ttl = redis.call("TTL", meta_key)
    if current_ttl >= 0 then
        redis.call("SET", meta_key, encoded, "KEEPTTL")
    else
        redis.call("SET", meta_key, encoded, "EX", ttl)
    end
else
    redis.call("SET", meta_key, encoded, "EX", ttl)
end
return 1
"""

# 신규 세션 소유권을 원자적으로 선점하고, 기존 세션은 fail-closed로 소유자 일치 여부만 허용하는 Lua 스크립트
_ATOMIC_CLAIM_SESSION_OWNER_LUA = """
local meta_key = KEYS[1]
local user_sessions_key = KEYS[2]
local caller_user_id = ARGV[1]
local meta_json = ARGV[2]
local ttl = tonumber(ARGV[3])
local session_id = ARGV[4]
local score = tonumber(ARGV[5])

local function _trim(s)
    if type(s) ~= "string" then
        return ""
    end
    return string.match(s, "^%s*(.-)%s*$") or ""
end

local function _key_type(k)
    local t = redis.call("TYPE", k)
    if type(t) == "table" then
        return t["ok"] or ""
    end
    return tostring(t)
end

if caller_user_id == "" then
    return 0
end

local t_meta = _key_type(meta_key)
if t_meta ~= "none" and t_meta ~= "string" then
    return -4
end
local t_zset = _key_type(user_sessions_key)
if t_zset ~= "none" and t_zset ~= "zset" then
    return -4
end

local existing_raw = redis.call("GET", meta_key)
if not existing_raw then
    local raw_zscore = redis.call("ZSCORE", user_sessions_key, session_id)
    local existing_zscore = (raw_zscore and tonumber(raw_zscore)) or 0
    local claim_score = math.max(existing_zscore, score)
    redis.call("SET", meta_key, meta_json)
    redis.call("EXPIRE", meta_key, ttl)
    redis.call("ZADD", user_sessions_key, claim_score, session_id)
    redis.call("EXPIRE", user_sessions_key, ttl)
    return 1
end

local ok, meta = pcall(cjson.decode, existing_raw)
if not ok or string.match(existing_raw, "^%s*{") == nil or type(meta) ~= "table" or meta[1] ~= nil then
    return 0
end
if type(meta["user_id"]) ~= "string" then
    return 0
end
local stored_owner = _trim(meta["user_id"])
if stored_owner == "" or stored_owner ~= caller_user_id then
    return 0
end
return 1
"""


# ─────────────────────────────────────────────────────────────
# 커스텀 예외
# ─────────────────────────────────────────────────────────────
class RedisUnavailableError(RuntimeError):
    """Redis 연결 불가 시 발생. main.py의 전역 핸들러에서 503으로 변환된다."""


# ─────────────────────────────────────────────────────────────
# 모듈 레벨 순수 헬퍼 함수
# ─────────────────────────────────────────────────────────────
def _now_utc() -> datetime:
    """항상 UTC timezone-aware datetime을 반환하는 중앙 헬퍼."""
    return datetime.now(timezone.utc)


def _normalize_id(value: Any) -> str:
    """세션/사용자 식별자의 앞뒤 공백을 제거하고, 문자열이 아니거나 공백뿐이면 빈 문자열을 반환한다."""
    if not isinstance(value, str):
        return ""
    return value.strip()


def _format_timestamp_iso(ts: Optional[float]) -> str:
    """Unix epoch 초를 UTC ISO-8601 문자열로 안전하게 변환한다."""
    if ts is None or isinstance(ts, bool) or not isinstance(ts, (int, float)):
        return ""
    val = float(ts)
    if not math.isfinite(val):
        return ""
    try:
        return datetime.fromtimestamp(val, tz=timezone.utc).isoformat()
    except (OverflowError, OSError, ValueError):
        return ""


def _validate_meta_timestamps(meta: Dict[str, Any]) -> float:
    """세션 메타데이터의 타임스탬프 필드를 엄격히 검증하고 기준 epoch 점수를 반환한다.

    `last_active_ts`와 `last_active_at` 중 하나라도 잘못된 형식이거나 비숫자/bool이면
    조용히 0으로 대체하지 않고 ValueError를 발생시킨다.
    """
    ts_score: Optional[float] = None
    if "last_active_ts" in meta:
        raw_ts = meta["last_active_ts"]
        if (
            isinstance(raw_ts, bool)
            or not isinstance(raw_ts, (int, float))
            or not math.isfinite(float(raw_ts))
        ):
            raise ValueError("Invalid or corrupted session timestamp in Redis.")
        ts_score = float(raw_ts)

    iso_score: Optional[float] = None
    if "last_active_at" in meta:
        raw_at = meta["last_active_at"]
        if not isinstance(raw_at, str) or not raw_at.strip():
            raise ValueError("Invalid or corrupted session timestamp in Redis.")
        try:
            iso_score = datetime.fromisoformat(raw_at.strip()).timestamp()
        except ValueError as ts_err:
            raise ValueError(
                "Invalid or corrupted session timestamp in Redis."
            ) from ts_err

    if ts_score is not None:
        return ts_score
    return iso_score if iso_score is not None else 0.0


def _raise_for_lua_status(status: int, *, wrong_owner_message: str) -> None:
    """Lua 스크립트가 반환한 공통 음수 오류 코드를 명시적 예외로 변환한다."""
    if status == -2:
        raise ValueError("Invalid or corrupted session metadata in Redis.")
    if status == -3:
        raise ValueError(wrong_owner_message)
    if status == -4:
        raise redis.exceptions.ResponseError(
            "WRONGTYPE Operation against a key holding the wrong kind of value"
        )
    if status == -5:
        raise ValueError("Invalid or corrupted session timestamp in Redis.")


def _log_and_reraise_generic(
    message: str,
    extra: Dict[str, Any],
    exc: Exception,
) -> NoReturn:
    """예외 종류에 따라 선별적으로 로깅하고 재전파한다.

    - RedisUnavailableError: _ensure_connected에서 이미 로깅됨. 중복 없이 재전파.
    - 그 외 예외: message와 extra를 build_meta로 포장하여 log_agent_error로 기록 후 재전파.

    반환하지 않음(NoReturn): 항상 예외를 raise하므로 호출 이후 코드는 도달 불가.
    이를 통해 각 public 메서드의 더미 return 문이 불필요해진다.
    """
    if isinstance(exc, RedisUnavailableError):
        raise exc  # 중복 로깅 방지

    # 구조화된 로깅 (PII 안전 보장)
    meta = build_meta({"action": message, **extra})
    log_agent_error(logger, message, exc, meta)
    raise exc


def _decode_str(value: Any) -> str:
    """바이트일 경우 디코드하고, 그 외에는 문자열로 캐스팅하는 헬퍼"""
    if isinstance(value, bytes):
        return value.decode("utf-8")
    return str(value)


def _process_feedback_entry(
    session_id: str,
    msg_id_raw: Any,
    meta_raw: Any,
    trends: Dict[str, Dict[str, int]],
) -> tuple[int, int, Optional[Dict[str, Any]]]:
    """단일 피드백 항목 파싱 및 가공을 담당하는 헬퍼"""
    msg_id = _decode_str(msg_id_raw)
    meta_str = _decode_str(meta_raw)

    try:
        meta = json.loads(meta_str)
    except (JSONDecodeError, ValueError, TypeError):
        return 0, 0, None

    raw_rating = meta.get("rating")
    # Frontend FeedbackRating Union 타입('up' | 'down' | 'none')과 일치시키기 위한 강제 캐스팅
    rating = raw_rating if raw_rating in (RATING_UP, RATING_DOWN) else RATING_NONE

    # timestamp가 int(epoch)이거나 str(ISO)일 수 있으므로 타입을 명시적으로 검증하여 정규화
    # 주의: bool은 int의 서브클래스이므로 명시적으로 제외 (True/False가 0/1 epoch으로 처리되는 것을 방지)
    raw_ts = meta.get("timestamp")
    if isinstance(raw_ts, (int, float, str)) and not isinstance(raw_ts, bool):
        ts = str(raw_ts).strip()
    else:
        # bool·비-스칼라 값(Dict/List) 또는 None인 경우 빈 문자열로 처리하여 예기치 못한 객체 문자화 방지
        ts = ""

    up_delta = 1 if rating == RATING_UP else 0
    down_delta = 1 if rating == RATING_DOWN else 0

    if ts and rating in (RATING_UP, RATING_DOWN):
        date_str = ts[:10]
        day = trends.setdefault(date_str, {RATING_UP: 0, RATING_DOWN: 0})
        day[rating] += 1

    item = None
    text_content = meta.get("text")
    if text_content and (txt := str(text_content).strip()) and ts:
        item = {
            "session_id": session_id,
            "message_id": msg_id,
            "rating": rating,
            "text": txt,
            "timestamp": ts,
        }

    return up_delta, down_delta, item


class ChatHistoryService:
    """Redis 기반 채팅 히스토리 및 세션 관리 서비스.

    Redis 연결 불가 시 RedisUnavailableError를 발생시켜 상위 계층이
    적절한 5xx 응답을 반환하도록 Fail-Fast 원칙을 따릅니다.
    """

    def __init__(self, ttl: int = 86400 * 7):  # 기본 7일 유지
        self.ttl = ttl

    @property
    def _redis(self) -> Any:
        if redis_client.redis is None:
            raise RedisUnavailableError("Redis is not connected.")
        return redis_client.redis

    # ── 키 팩토리 ───────────────────────────────────────────────
    def _history_key(self, session_id: str) -> str:
        return f"{_HISTORY_PREFIX}{session_id}"

    def _dedup_key(self, session_id: str) -> str:
        return f"{_HISTORY_DEDUP_PREFIX}{session_id}"

    def _session_meta_key(self, session_id: str) -> str:
        return f"{_SESSION_META_PREFIX}{session_id}"

    def _user_sessions_key(self, user_id: str) -> str:
        return f"{_USER_SESSIONS_PREFIX}{user_id}"

    def _feedback_key(self, session_id: str) -> str:
        return f"{_FEEDBACK_PREFIX}{session_id}"

    # ── 저수준 내부 헬퍼 ───────────────────────────────────────

    async def _ensure_connected(self, context: str) -> None:
        """Redis 연결 보장 헬퍼.

        연결 실패 시 RedisUnavailableError를 raise하여 silent no-op를 방지한다.
        """
        if not redis_client.is_connected():
            try:
                await redis_client.connect()
            except (redis.exceptions.RedisError, OSError) as e:
                log_agent_error(
                    logger,
                    f"Redis connection failed in ChatHistoryService [{context}]",
                    e,
                    level="error",
                    include_traceback=True,
                )
                raise RedisUnavailableError(
                    f"Redis unavailable (context={context})"
                ) from e

    async def _load_json_dict(
        self,
        key: str,
        *,
        log_context: str,
        id_hash: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        """Redis 키에서 값을 읽어 JSON dict로 파싱하는 중앙 헬퍼.

        파싱 실패 또는 키 없을 때 None 반환. 예외·로그 정책을 단일화한다.
        """
        raw = await self._redis.get(key)
        if not raw:
            return None
        try:
            data = json.loads(raw)
            if not isinstance(data, dict):
                raise ValueError("JSON value is not an object (dict)")
            return data
        except (JSONDecodeError, ValueError) as e:
            log_agent_error(
                logger,
                f"Malformed JSON at key during {log_context}, ignoring.",
                e,
                extra_metadata=build_meta({"id_hash": id_hash}),
                level="error",
            )
            return None

    def _parse_message(self, raw: Any) -> Optional[Dict[str, Any]]:
        """개별 히스토리 메시지 항목을 dict로 파싱하는 헬퍼."""
        try:
            msg = json.loads(raw)
            return msg if isinstance(msg, dict) else None
        except (JSONDecodeError, TypeError):
            return None

    def _parse_session_meta_for_list(
        self,
        user_id: str,
        session_id: str,
        raw: Any,
    ) -> Optional[Dict[str, Any]]:
        """mget 결과 1개를 파싱하고 보안 필터를 거쳐 dict를 반환한다.

        파싱 오류, 누락 키, 교차 유저 데이터 발견 시 None 반환.
        list_sessions의 루프 내 중첩을 제거하기 위한 헬퍼.
        """
        if not raw:
            return None
        try:
            meta = json.loads(raw)
            if not isinstance(meta, dict):
                raise ValueError("JSON is not a dict")
        except (JSONDecodeError, ValueError) as parse_err:
            log_agent_error(
                logger,
                "Malformed session meta during list_sessions, skipping.",
                parse_err,
                extra_metadata=build_meta({"session_id_hash": mask_pii_id(session_id)}),
                level="error",
            )
            return None

        # 보안: ZSET 오염으로 인한 교차 유저 데이터 유출 차단 (저장값/요청값 공백 정규화 일치)
        clean_user_id = _normalize_id(user_id)
        stored_owner = _normalize_id(meta.get("user_id"))
        if not stored_owner or stored_owner != clean_user_id:
            logger.warning(
                "Cross-user session leakage detected and blocked.",
                extra={
                    "user_id_hash": mask_pii_id(clean_user_id or user_id),
                    "session_id_hash": mask_pii_id(session_id),
                },
            )
            return None

        meta["user_id"] = stored_owner
        return meta

    async def _get_session_meta(self, session_id: str) -> Optional[Dict[str, Any]]:
        """session_id에 해당하는 메타데이터 dict를 읽어 반환한다."""
        return await self._load_json_dict(
            self._session_meta_key(session_id),
            log_context="get_session_meta",
            id_hash=mask_pii_id(session_id),
        )

    async def _save_session_meta(self, session_id: str, meta: Dict[str, Any]) -> None:
        """메타데이터 dict를 Redis에 TTL과 함께 원자적으로 저장한다."""
        key = self._session_meta_key(session_id)
        await self._redis.set(
            key,
            json.dumps(meta, ensure_ascii=False),
            ex=self.ttl,
        )

    async def _build_session_meta(
        self,
        session_id: str,
        user_id: Optional[str],
        *,
        new_preview: Optional[str],
        now: datetime,
        force_meta: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """메타 dict를 구성하여 반환한다.

        force_meta가 있으면 Redis 읽기를 건너뛰고 복사본을 기반으로 구성한다.
        force_meta가 없으면 기존 메타를 읽어 last_active_at·preview만 업데이트한다.
        """
        now_iso = now.isoformat()
        if force_meta is not None:
            meta = dict(force_meta)  # caller의 dict 직접 변경 방지
        else:
            meta = await self._get_session_meta(session_id) or {}

        effective_user_id = user_id or meta.get("user_id")
        meta.pop("ephemeral_claim", None)
        meta.setdefault("session_id", session_id)
        meta.setdefault("created_at", now_iso)
        meta["last_active_at"] = now_iso
        if new_preview is not None:
            # Checklist (Null Safety): slicing 전에 대상 보장 및 result str 캐스팅
            meta["preview"] = str(new_preview)[:_PREVIEW_MAX_LEN]  # type: ignore[index]
        if effective_user_id:
            meta["user_id"] = effective_user_id

        return meta

    async def _update_session_index(
        self,
        session_id: str,
        user_id: Optional[str],
        now: datetime,
    ) -> None:
        """ZSET score를 갱신하여 최근 활성 순 정렬을 동기화한다."""
        if not user_id:
            return
        user_sessions_key = self._user_sessions_key(user_id)
        await self._redis.zadd(user_sessions_key, {session_id: now.timestamp()})
        await self._redis.expire(user_sessions_key, self.ttl)

    async def _touch_session(
        self,
        session_id: str,
        user_id: Optional[str],
        *,
        new_preview: Optional[str] = None,
        now: Optional[datetime] = None,
        force_meta: Optional[Dict[str, Any]] = None,
        require_history_exists: bool = False,
        preserve_existing_fields: bool = False,
    ) -> None:
        """세션 메타와 ZSET score를 현재 Redis 값과 원자적으로 병합 갱신하는 오케스트레이터.

        Lua 내부에서 최신 메타데이터(예: 동시 rename된 name, 최신 소유자)를 보존한 채 병합하며,
        ZSET 키 소유자 불일치 시 최신 소유자로 재시도하고 손상 메타데이터는 거부합니다.
        """
        clean_session_id = _normalize_id(session_id)
        if not clean_session_id:
            raise ValueError("session_id is required.")

        now = now or _now_utc()
        now_iso = now.isoformat()
        raw_explicit_uid = (
            user_id
            if _normalize_id(user_id)
            else (force_meta.get("user_id") if isinstance(force_meta, dict) else None)
        )
        explicit_user_id = _normalize_id(raw_explicit_uid)

        preview_source = new_preview
        if (
            preview_source is None
            and isinstance(force_meta, dict)
            and force_meta.get("preview") is not None
        ):
            preview_source = str(force_meta.get("preview"))
        has_preview = "1" if preview_source is not None else "0"
        preview_str = (
            str(preview_source)[:_PREVIEW_MAX_LEN]  # type: ignore[index]
            if preview_source is not None
            else ""
        )

        force_name = (
            str(force_meta.get("name"))
            if isinstance(force_meta, dict) and force_meta.get("name")
            else ""
        )
        has_force_name = "1" if force_name else "0"

        for _ in range(3):
            expected_owner = explicit_user_id
            legacy_existing_score = 0.0
            existing = await self._get_session_meta(clean_session_id)
            if isinstance(existing, dict):
                if "user_id" in existing:
                    raw_owner = _normalize_id(existing["user_id"])
                    if not raw_owner:
                        raise ValueError(
                            "Invalid or corrupted session metadata in Redis."
                        )
                    if not expected_owner:
                        expected_owner = raw_owner
                legacy_existing_score = _validate_meta_timestamps(existing)

            user_sessions_key = (
                self._user_sessions_key(expected_owner)
                if expected_owner
                else self._user_sessions_key("__none__")
            )
            existing_zscore: Optional[float] = None
            if expected_owner:
                existing_zscore = await self._redis.zscore(
                    user_sessions_key, clean_session_id
                )
            zscore_val = float(existing_zscore) if existing_zscore is not None else 0.0
            zscore_iso = _format_timestamp_iso(existing_zscore)
            res = int(
                await self._redis.eval(
                    _ATOMIC_TOUCH_SESSION_LUA,
                    3,
                    self._history_key(clean_session_id),
                    self._session_meta_key(clean_session_id),
                    user_sessions_key,
                    "1" if require_history_exists else "0",
                    clean_session_id,
                    explicit_user_id,
                    now_iso,
                    preview_str,
                    has_preview,
                    str(self.ttl),
                    str(now.timestamp()),
                    force_name,
                    has_force_name,
                    expected_owner,
                    "1" if preserve_existing_fields else "0",
                    str(legacy_existing_score),
                    str(zscore_val),
                    zscore_iso,
                )
            )
            _raise_for_lua_status(
                res,
                wrong_owner_message="Session owner mismatch during touch.",
            )
            if res not in (-1, -6):
                return
        raise RuntimeError(
            "Failed to touch session atomically due to concurrent owner changes."
        )

    # ── 공개 API ───────────────────────────────────────────────

    async def register_session(
        self,
        session_id: str,
        user_id: str,
        name: Optional[str] = None,
        preview: Optional[str] = None,
    ) -> None:
        """세션 메타데이터를 Redis에 등록하거나 갱신한다.

        동일 session_id로 재호출 시 created_at은 최초값을 유지하고
        last_active_at과 Sorted Set score만 갱신된다.

        Raises:
            ValueError: 필수 입력 누락.
            RedisUnavailableError: Redis 연결 불가.
        """
        clean_session_id = _normalize_id(session_id)
        clean_user_id = _normalize_id(user_id)
        if not clean_session_id or not clean_user_id:
            raise ValueError("session_id and user_id are required.")

        try:
            await self._ensure_connected("register_session")

            now = _now_utc()
            existing_meta = await self._get_session_meta(clean_session_id)
            created_at = (
                existing_meta.get("created_at", now.isoformat())
                if existing_meta
                else now.isoformat()
            )

            force_meta: Dict[str, Any] = {
                "session_id": clean_session_id,
                "user_id": clean_user_id,
                "name": name,
                "created_at": created_at,
                "preview": preview,
            }
            # ZSET 갱신 포함: _touch_session에 완전 위임 (SSOT)
            # 기존 동시 rename/메시지 업데이트를 덮어쓰지 않도록 preserve_existing_fields=True
            await self._touch_session(
                clean_session_id,
                clean_user_id,
                now=now,
                force_meta=force_meta,
                preserve_existing_fields=True,
            )

        except (
            redis.exceptions.RedisError,
            OSError,
            ValueError,
            TypeError,
            KeyError,
            AttributeError,
            RuntimeError,
        ) as e:
            _log_and_reraise_generic(
                "Failed to register session",
                {"session_id_hash": mask_pii_id(clean_session_id)},
                e,
            )

    async def list_sessions(self, user_id: str) -> List[Dict[str, Any]]:
        """사용자의 세션 목록을 최근 활성순으로 반환한다.

        mget을 사용해 N+1 Redis 호출을 ZSET 1회 + mget 1회로 최적화한다.
        보안: 메타의 user_id가 요청자와 일치하는 항목만 포함한다.

        Raises:
            ValueError: user_id 누락.
            RedisUnavailableError: Redis 연결 불가.
        """
        clean_user_id = _normalize_id(user_id)
        if not clean_user_id:
            raise ValueError("user_id is required.")

        try:
            await self._ensure_connected("list_sessions")

            user_sessions_key = self._user_sessions_key(clean_user_id)
            # str() 캐스팅: decode_responses 설정 변경에 방어적으로 str 보장
            raw_ids = await self._redis.zrevrange(user_sessions_key, 0, -1)
            if not raw_ids:
                return []

            sids = [str(r) for r in raw_ids]
            meta_keys = [self._session_meta_key(sid) for sid in sids]

            # mget으로 N+1 → 2 Redis 라운드트립으로 최적화
            raws = await self._redis.mget(*meta_keys)

            # _parse_session_meta_for_list가 파싱+보안 필터를 담당 (루프 평탄화)
            results: List[Dict[str, Any]] = []
            for sid, raw in zip(sids, raws):
                meta = self._parse_session_meta_for_list(clean_user_id, sid, raw)
                if meta is not None:
                    results.append(meta)
            return results

        except (
            redis.exceptions.RedisError,
            OSError,
            ValueError,
            TypeError,
            KeyError,
            AttributeError,
            RuntimeError,
        ) as e:
            _log_and_reraise_generic(
                "Failed to list sessions",
                {"user_id_hash": mask_pii_id(clean_user_id)},
                e,
            )

    async def rename_session(self, session_id: str, name: str) -> bool:
        """세션 이름을 수정한다. 세션이 없으면 False 반환.

        Raises:
            ValueError: 필수 입력 누락.
            RedisUnavailableError: Redis 연결 불가.
        """
        clean_session_id = _normalize_id(session_id)
        clean_name = name.strip() if isinstance(name, str) else ""
        if not clean_session_id or not clean_name:
            raise ValueError("session_id and name are required.")

        try:
            await self._ensure_connected("rename_session")

            updated_raw = await self._redis.eval(
                _ATOMIC_UPDATE_SESSION_META_LUA,
                1,
                self._session_meta_key(clean_session_id),
                clean_name,
                "1",
                "1",
                str(self.ttl),
            )
            return bool(int(updated_raw))

        except (
            redis.exceptions.RedisError,
            OSError,
            ValueError,
            TypeError,
            KeyError,
            AttributeError,
            RuntimeError,
        ) as e:
            _log_and_reraise_generic(
                "Failed to rename session",
                {"session_id_hash": mask_pii_id(clean_session_id)},
                e,
            )

    async def add_message(
        self,
        session_id: str,
        role: str,
        content: str,
        *,
        message_id: Optional[str] = None,
        turn_id: Optional[str] = None,
        user_id: Optional[str] = None,
    ) -> bool:
        """메시지를 Redis 리스트에 원자적·멱등적으로 추가하고 세션 메타와 ZSET score를 갱신한다.

        message_id와 turn_id가 제공되면 메시지 dict에 함께 저장하며,
        동일 `(role, turn_id)` 또는 `message_id`가 이미 존재할 경우 중복 저장하지 않고 `False`를 반환합니다.

        Returns:
            실제로 새 메시지가 추가되었으면 `True`, 중복으로 건너뛰었으면 `False`.

        Raises:
            ValueError: session_id 누락, 손상된 세션 메타데이터/타임스탬프, 또는 세션 소유자 불일치.
            RedisUnavailableError: Redis 연결 불가.
        """
        clean_session_id = _normalize_id(session_id)
        if not clean_session_id:
            raise ValueError("session_id is required to add messages to history.")
        if user_id is not None and not _normalize_id(user_id):
            raise ValueError("user_id must not be blank when provided.")

        try:
            await self._ensure_connected("add_message")

            now = _now_utc()
            now_iso = now.isoformat()
            key = self._history_key(clean_session_id)
            message: Dict[str, Any] = {
                "role": role,
                "content": content,
                "timestamp": now_iso,
            }
            # message_id가 유효한 비공백 문자열인 경우에만 포함 (eval_service의 정확한 매칭에 사용됨)
            # 빈 문자열("")이나 공백만 있는 값도 저장하지 않아 eval 파이프라인의 오매칭을 방지합니다.
            clean_message_id = _normalize_id(message_id)
            clean_turn_id = _normalize_id(turn_id)
            clean_user_id = _normalize_id(user_id)
            if clean_message_id:
                message["message_id"] = clean_message_id
            if clean_turn_id:
                message["turn_id"] = clean_turn_id

            payload_json = json.dumps(message)
            dedup_key = self._dedup_key(clean_session_id)
            user_sessions_key = (
                self._user_sessions_key(clean_user_id)
                if clean_user_id
                else self._user_sessions_key("__none__")
            )
            score = now.timestamp()
            added_raw = 0
            for _ in range(3):
                existing_meta = await self._get_session_meta(clean_session_id)
                if isinstance(existing_meta, dict):
                    _validate_meta_timestamps(existing_meta)
                existing_zscore: Optional[float] = None
                if clean_user_id:
                    existing_zscore = await self._redis.zscore(
                        user_sessions_key, clean_session_id
                    )
                zscore_val = (
                    float(existing_zscore) if existing_zscore is not None else 0.0
                )
                zscore_iso = _format_timestamp_iso(existing_zscore)
                added_raw = int(
                    await self._redis.eval(
                        _ATOMIC_ADD_MESSAGE_LUA,
                        4,
                        key,
                        dedup_key,
                        self._session_meta_key(clean_session_id),
                        user_sessions_key,
                        payload_json,
                        str(self.ttl),
                        role,
                        clean_turn_id,
                        clean_message_id,
                        str(_DEDUP_FALLBACK_SCAN_LIMIT),
                        clean_user_id,
                        now_iso,
                        str(score),
                        clean_session_id,
                        str(zscore_val),
                        zscore_iso,
                    )
                )
                if added_raw != -6:
                    break
            else:
                raise RuntimeError(
                    "Failed to add message atomically due to concurrent index updates."
                )
            _raise_for_lua_status(
                added_raw,
                wrong_owner_message="Session owner mismatch while adding message.",
            )
            added = bool(added_raw)

            if added:
                await self._touch_session(
                    clean_session_id,
                    user_id=clean_user_id or None,
                    new_preview=content,
                    now=now,
                    require_history_exists=True,
                )
            else:
                # 중복 재시도가 기존 preview나 활성 순서를 덮어쓰지 않도록 보호하면서도,
                # 소유권 검증 후 누락된 메타데이터 또는 누락된 ZSET 인덱스 항목만 안전하게 복구합니다.
                existing_meta = await self._get_session_meta(clean_session_id)
                if existing_meta is None:
                    await self._touch_session(
                        clean_session_id,
                        user_id=clean_user_id or None,
                        new_preview=content,
                        now=now,
                        require_history_exists=True,
                    )
                else:
                    if "user_id" in existing_meta:
                        stored_owner = _normalize_id(existing_meta["user_id"])
                        if not stored_owner:
                            raise ValueError(
                                "Invalid or corrupted session metadata in Redis."
                            )
                        if not clean_user_id or stored_owner != clean_user_id:
                            raise ValueError(
                                "Session owner mismatch on duplicate message."
                            )
                        owner = stored_owner
                    elif clean_user_id:
                        await self._touch_session(
                            clean_session_id,
                            user_id=clean_user_id,
                            new_preview=content,
                            now=now,
                            require_history_exists=True,
                            preserve_existing_fields=True,
                        )
                        owner = ""
                    else:
                        owner = ""
                    if owner:
                        user_sessions_key = self._user_sessions_key(owner)
                        existing_score = await self._redis.zscore(
                            user_sessions_key, clean_session_id
                        )
                        if existing_score is None:
                            repair_ts = _validate_meta_timestamps(existing_meta)
                            repair_dt = (
                                datetime.fromtimestamp(repair_ts, tz=timezone.utc)
                                if repair_ts > 0
                                else now
                            )
                            await self._update_session_index(
                                clean_session_id, owner, repair_dt
                            )
            return added

        except (
            redis.exceptions.RedisError,
            OSError,
            ValueError,
            TypeError,
            KeyError,
            AttributeError,
            RuntimeError,
        ) as e:
            _log_and_reraise_generic(
                "Failed to add message to history",
                {"session_id_hash": mask_pii_id(clean_session_id)},
                e,
            )

    async def get_turn_commit_state(
        self,
        session_id: str,
        turn_id: Optional[str] = None,
        message_id: Optional[str] = None,
    ) -> Tuple[bool, bool]:
        """Redis Set 기반 O(1) 조회로 해당 턴의 user/assistant 저장 여부를 반환합니다."""
        clean_session_id = _normalize_id(session_id)
        if not clean_session_id:
            raise ValueError("session_id is required to inspect turn commit state.")

        clean_turn_id = _normalize_id(turn_id)
        clean_message_id = _normalize_id(message_id)
        if not clean_turn_id and not clean_message_id:
            return False, False

        try:
            await self._ensure_connected("get_turn_commit_state")
            dedup_key = self._dedup_key(clean_session_id)

            user_saved = False
            assistant_saved = False
            if clean_turn_id:
                user_saved = bool(
                    await self._redis.sismember(dedup_key, f"turn:user:{clean_turn_id}")
                )
                assistant_saved = bool(
                    await self._redis.sismember(
                        dedup_key, f"turn:assistant:{clean_turn_id}"
                    )
                )
            if not assistant_saved and clean_message_id:
                assistant_saved = bool(
                    await self._redis.sismember(dedup_key, f"msg:{clean_message_id}")
                )

            # 롤링 배포, dedup Set 만료, 또는 도입 이전 레거시 히스토리 호환을 위해
            # Set에 없는 경우 dedup Set 유무에 따라 전체(미존재 시) 또는 최근 tail(존재 시)을 보완 조회합니다.
            if not user_saved or not assistant_saved:
                dedup_exists = await self._redis.exists(dedup_key)
                range_start = -_DEDUP_FALLBACK_SCAN_LIMIT if dedup_exists else 0
                tail_raw = await self._redis.lrange(
                    self._history_key(clean_session_id), range_start, -1
                )
                backfill_tokens: List[str] = []
                for raw in tail_raw:
                    msg = self._parse_message(raw)
                    if msg is None:
                        continue
                    msg_role = msg.get("role")
                    msg_turn_id = msg.get("turn_id")
                    msg_id = msg.get("message_id")
                    if not dedup_exists:
                        if isinstance(msg_id, str) and msg_id:
                            backfill_tokens.append(f"msg:{msg_id}")
                        if (
                            isinstance(msg_turn_id, str)
                            and msg_turn_id
                            and isinstance(msg_role, str)
                            and msg_role
                        ):
                            backfill_tokens.append(f"turn:{msg_role}:{msg_turn_id}")
                    if (
                        not user_saved
                        and clean_turn_id
                        and msg_role == "user"
                        and msg_turn_id == clean_turn_id
                    ):
                        user_saved = True
                    if not assistant_saved and (
                        (
                            clean_turn_id
                            and msg_role == "assistant"
                            and msg_turn_id == clean_turn_id
                        )
                        or (clean_message_id and msg_id == clean_message_id)
                    ):
                        assistant_saved = True
                    if (user_saved and assistant_saved) and dedup_exists:
                        break
                if not dedup_exists and backfill_tokens:
                    await self._redis.sadd(dedup_key, *backfill_tokens)
                    await self._redis.expire(dedup_key, self.ttl)
            return user_saved, assistant_saved
        except (
            redis.exceptions.RedisError,
            OSError,
            ValueError,
            TypeError,
            KeyError,
            AttributeError,
            RuntimeError,
        ) as e:
            _log_and_reraise_generic(
                "Failed to inspect turn commit state",
                {"session_id_hash": mask_pii_id(session_id)},
                e,
            )

    async def get_history(
        self, session_id: str, limit: Optional[int] = 20
    ) -> List[ChatMessage]:
        """최근 또는 전체 대화 내역 조회.

        `limit`은 양의 정수이거나, 내부 전체 조회를 위한 `None`이어야 합니다.
        0 이하의 값이 전달되면 ValueError를 발생시켜 비정상/음수 limit으로 인한
        의도치 않은 전체 히스토리 노출을 차단합니다.

        Raises:
            ValueError: session_id 누락 또는 limit <= 0.
            RedisUnavailableError: Redis 연결 불가.
        """
        clean_session_id = _normalize_id(session_id)
        if not clean_session_id:
            raise ValueError("session_id is required to get chat history.")
        if limit is not None and limit <= 0:
            raise ValueError("limit must be a positive integer or None.")

        try:
            await self._ensure_connected("get_history")

            key = self._history_key(clean_session_id)
            start_index = 0 if limit is None else -limit
            data = await self._redis.lrange(key, start_index, -1)
            messages: List[ChatMessage] = []
            parse_errors: int = 0
            for item in data:
                msg_dict = self._parse_message(item)
                if msg_dict is None:
                    # Checklist (Wait): Linter가 parse_errors 타입을 인식 못 하는 경우를 위해
                    # int 정체성 보장 (Pyre2 binding 이슈 대응)
                    parse_errors = int(parse_errors + 1)  # type: ignore[operator]
                    continue
                messages.append(ChatMessage(**msg_dict))
            if parse_errors:
                # 루프 내 개별 로깅 대신 요약 1회 출력 (로그 스팸 방지)
                logger.error(
                    "Skipped malformed messages during get_history.",
                    extra={
                        "session_id_hash": mask_pii_id(clean_session_id),
                        "skipped_count": parse_errors,
                    },
                )
            return messages

        except (
            redis.exceptions.RedisError,
            OSError,
            ValueError,
            TypeError,
            KeyError,
            AttributeError,
            RuntimeError,
        ) as e:
            _log_and_reraise_generic(
                "Failed to get history",
                {"session_id_hash": mask_pii_id(clean_session_id)},
                e,
            )

    async def verify_session_owner(self, session_id: str, user_id: str) -> bool:
        """세션 소유권을 원자적으로 검증하거나 신규 세션의 소유권을 fail-closed로 선점합니다."""
        clean_session_id = _normalize_id(session_id)
        clean_user_id = _normalize_id(user_id)
        if not clean_session_id or not clean_user_id:
            return False
        await self._ensure_connected("verify_session_owner")
        now = _now_utc()
        now_iso = now.isoformat()
        initial_meta = {
            "session_id": clean_session_id,
            "user_id": clean_user_id,
            "created_at": now_iso,
            "last_active_at": now_iso,
            "ephemeral_claim": True,
        }
        claimed_raw = int(
            await self._redis.eval(
                _ATOMIC_CLAIM_SESSION_OWNER_LUA,
                2,
                self._session_meta_key(clean_session_id),
                self._user_sessions_key(clean_user_id),
                clean_user_id,
                json.dumps(initial_meta, ensure_ascii=False),
                str(self.ttl),
                clean_session_id,
                str(now.timestamp()),
            )
        )
        _raise_for_lua_status(
            claimed_raw,
            wrong_owner_message="Session owner mismatch during verification.",
        )
        return bool(claimed_raw)

    async def cleanup_empty_claimed_session(
        self, session_id: str, user_id: str
    ) -> bool:
        """히스토리가 전혀 저장되지 않은 선점 빈 세션 메타·ZSET을 안전하게 정리합니다."""
        clean_session_id = _normalize_id(session_id)
        clean_user_id = _normalize_id(user_id)
        if not clean_session_id or not clean_user_id:
            return False
        await self._ensure_connected("cleanup_empty_claimed_session")
        cleaned_raw = await self._redis.eval(
            _ATOMIC_CLEANUP_EMPTY_SESSION_LUA,
            3,
            self._history_key(clean_session_id),
            self._session_meta_key(clean_session_id),
            self._user_sessions_key(clean_user_id),
            clean_session_id,
            clean_user_id,
        )
        return bool(int(cleaned_raw))

    async def clear_ephemeral_claim(self, session_id: str) -> None:
        """이미 커밋된 세션 메타에 임시 선점 마커(ephemeral_claim)가 남아 있으면 기존 TTL을 유지한 채 원자적으로 제거합니다."""
        clean_session_id = _normalize_id(session_id)
        if not clean_session_id:
            return
        await self._ensure_connected("clear_ephemeral_claim")
        await self._redis.eval(
            _ATOMIC_UPDATE_SESSION_META_LUA,
            1,
            self._session_meta_key(clean_session_id),
            "",
            "1",
            "1",
            str(self.ttl),
        )

    async def clear_history(
        self, session_id: str, user_id: Optional[str] = None
    ) -> None:
        """특정 세션의 히스토리 + 메타 + ZSET 역색인을 완전 삭제한다.

        user_id가 없으면 메타에서 자동으로 복원하여 ZSET 항목도 제거한다.

        Raises:
            ValueError: session_id 누락.
            RedisUnavailableError: Redis 연결 불가.
            RuntimeError: 동시 갱신 경합으로 3회 재시도 후에도 원자적 삭제 실패.
        """
        clean_session_id = _normalize_id(session_id)
        if not clean_session_id:
            raise ValueError("session_id is required to clear history.")

        try:
            await self._ensure_connected("clear_history")

            explicit_user_id = _normalize_id(user_id)
            explicit_zset_key = (
                self._user_sessions_key(explicit_user_id)
                if explicit_user_id
                else self._user_sessions_key("__none__")
            )
            for _ in range(3):
                meta = await self._get_session_meta(clean_session_id)
                meta_owner = (
                    _normalize_id(meta.get("user_id")) if isinstance(meta, dict) else ""
                )
                meta_zset_key = (
                    self._user_sessions_key(meta_owner)
                    if meta_owner
                    else self._user_sessions_key("__none__")
                )
                cleared_raw = await self._redis.eval(
                    _ATOMIC_CLEAR_HISTORY_LUA,
                    5,
                    self._history_key(clean_session_id),
                    self._dedup_key(clean_session_id),
                    self._session_meta_key(clean_session_id),
                    explicit_zset_key,
                    meta_zset_key,
                    clean_session_id,
                    explicit_user_id,
                    meta_owner,
                )
                if int(cleared_raw) == 1:
                    break
            else:
                logger.error(
                    "clear_history atomic deletion failed after retries.",
                    extra={"session_id_hash": mask_pii_id(clean_session_id)},
                )
                raise RuntimeError(
                    "Failed to clear chat history atomically after retries."
                )

        except (
            redis.exceptions.RedisError,
            OSError,
            ValueError,
            TypeError,
            KeyError,
            AttributeError,
            RuntimeError,
        ) as e:
            _log_and_reraise_generic(
                "Failed to clear history",
                {"session_id_hash": mask_pii_id(clean_session_id)},
                e,
            )

    async def save_feedback(
        self,
        session_id: str,
        message_id: str,
        rating: FeedbackRating,
        feedback_text: Optional[str] = None,
    ) -> None:
        """AI 응답 사용자 피드백을 Redis Hash형태로 저장.

        Raises:
            ValueError: 필수 입력 누락.
            RedisUnavailableError: Redis 연결 불가.
        """
        if not session_id or not message_id or not rating:
            raise ValueError(
                "session_id, message_id, rating are required for feedback."
            )

        try:
            await self._ensure_connected("save_feedback")
            key = self._feedback_key(session_id)
            meta = {
                "rating": rating,
                "text": feedback_text,
                "timestamp": _now_utc().isoformat(),
            }
            await self._redis.hset(
                key, message_id, json.dumps(meta, ensure_ascii=False)
            )
            await self._redis.expire(key, self.ttl)
        except (
            redis.exceptions.RedisError,
            OSError,
            ValueError,
            TypeError,
            KeyError,
            AttributeError,
            RuntimeError,
        ) as e:
            _log_and_reraise_generic(
                "Failed to save feedback",
                {
                    "session_id_hash": mask_pii_id(session_id),
                    "message_id_hash": mask_pii_id(message_id),
                },
                e,
            )

    async def get_feedback_stats(self, limit_recent: int = 50) -> Dict[str, Any]:
        """AI 피드백 전체 통계를 집계하여 반환한다.

        Redis의 `scan`을 사용하여 모든 `chat:feedback:*` 키를 차단(Blocking) 없이 순회하고,
        일자별(Up/Down) 트렌드 및 최근 상세 피드백 내역(텍스트 포함)을 묶어서 반환한다.
        """
        import heapq

        # 내부 오작동 방지를 위한 상/하한선 (Service Layer clamping)
        limit_recent = max(1, min(limit_recent, MAX_FEEDBACK_STATS_LIMIT))

        try:
            await self._ensure_connected("get_feedback_stats")

            cursor = 0
            recent_heap: List[Any] = []
            tiebreaker = 0
            up_count = down_count = 0
            trends: Dict[str, Dict[str, int]] = {}

            # 1. 키 목록 수집 & 배치 단위 실시간 처리 (Streaming Aggregation 차용)
            while True:
                cursor, partial_keys = await self._redis.scan(
                    cursor, match=f"{_FEEDBACK_PREFIX}*", count=100
                )

                # 2. 배치별 즉시 처리
                for raw_key in partial_keys:
                    key_str = _decode_str(raw_key)
                    session_id = key_str.replace(_FEEDBACK_PREFIX, "")

                    feedback_hash = await self._redis.hgetall(key_str)
                    for msg_id_raw, meta_raw in feedback_hash.items():
                        up_delta, down_delta, item = _process_feedback_entry(
                            session_id, msg_id_raw, meta_raw, trends
                        )
                        up_count += up_delta
                        down_count += down_delta

                        if item:
                            tiebreaker += 1
                            # Min-Heap 활용하여 O(1) 메모리 유지: timestamp가 가장 작은(오래된) 항목을 자동 pop
                            heapq.heappush(
                                recent_heap, (item["timestamp"], tiebreaker, item)
                            )
                            if len(recent_heap) > limit_recent:
                                heapq.heappop(recent_heap)

                # 안전하게 int로 캐스팅하여 종료 조건 체크
                if int(cursor) == 0:
                    break

            # 3. YYYY-MM-DD 정렬
            sorted_trends = [
                {"date": d, "up": trends[d][RATING_UP], "down": trends[d][RATING_DOWN]}
                for d in sorted(trends.keys())
            ]

            # 4. Heap에서 아이템 추출 후 최신순 역렬
            recent_feedbacks = sorted(
                [val for _, _, val in recent_heap],
                key=lambda x: x.get("timestamp", ""),
                reverse=True,
            )

            return {
                "total_up": up_count,
                "total_down": down_count,
                "trends": sorted_trends,
                "recent_feedbacks": recent_feedbacks,
            }

        except (
            redis.exceptions.RedisError,
            OSError,
            ValueError,
            TypeError,
            KeyError,
            AttributeError,
            RuntimeError,
        ) as e:
            _log_and_reraise_generic(
                "Failed to get feedback stats",
                {},
                e,
            )

    async def get_session_feedback(
        self, session_id: str, limit: int = 3
    ) -> List[FeedbackEntry]:
        """특정 세션의 최근 피드백 이력을 조회합니다.

        Raises:
            ValueError: session_id 누락.
            RedisUnavailableError: Redis 연결 불가.
        """
        if not session_id or not session_id.strip():
            raise ValueError("session_id is required to get session feedback.")

        try:
            await self._ensure_connected("get_session_feedback")
            key = self._feedback_key(session_id)
            feedback_hash = await self._redis.hgetall(key)

            def _parse_timestamp(ts: Any) -> float:
                if isinstance(ts, (int, float)) and not isinstance(ts, bool):
                    return float(ts)
                if isinstance(ts, str):
                    ts_str = ts.strip()
                    try:
                        # ISO 8601 parsing fallback
                        return datetime.fromisoformat(
                            ts_str.replace("Z", "+00:00")
                        ).timestamp()
                    except ValueError:
                        with contextlib.suppress(ValueError):
                            # Numeric string fallback
                            return float(ts_str)
                return 0.0

            feedbacks_with_keys: List[Tuple[float, FeedbackEntry]] = []
            for msg_id_raw, meta_raw in feedback_hash.items():
                msg_id = _decode_str(msg_id_raw)
                meta_str = _decode_str(meta_raw)
                try:
                    meta = json.loads(meta_str)
                    if isinstance(meta, dict):
                        raw_ts = meta.get("timestamp")
                        if isinstance(raw_ts, (int, float, str)) and not isinstance(
                            raw_ts, bool
                        ):
                            ts_str = str(raw_ts).strip()
                        else:
                            ts_str = ""

                        raw_rating = meta.get("rating")
                        rating = (
                            str(raw_rating).lower().strip()
                            if raw_rating is not None
                            else RATING_NONE
                        )
                        if rating not in {RATING_UP, RATING_DOWN, RATING_NONE}:
                            rating = RATING_NONE

                        entry: FeedbackEntry = {
                            "message_id": msg_id,
                            "rating": rating,
                            "text": str(meta.get("text")) if meta.get("text") else None,
                            "timestamp": ts_str,
                        }
                        feedbacks_with_keys.append((_parse_timestamp(raw_ts), entry))
                except (JSONDecodeError, ValueError, TypeError):
                    continue

            # 최신순 정렬 (숫자형 우선, 내림차순) 및 원본 자료형(FeedbackEntry) 리스트로 반환 (Mutation 방지)
            feedbacks_with_keys.sort(key=lambda x: x[0], reverse=True)
            return [entry for _, entry in feedbacks_with_keys[:limit]]

        except (
            redis.exceptions.RedisError,
            OSError,
            ValueError,
            TypeError,
            KeyError,
            AttributeError,
            RuntimeError,
        ) as e:
            _log_and_reraise_generic(
                "Failed to get session feedback",
                {"session_id_hash": mask_pii_id(session_id)},
                e,
            )


def get_chat_history_service() -> ChatHistoryService:
    return ChatHistoryService()
