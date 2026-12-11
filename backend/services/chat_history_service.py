# backend/services/chat_history_service.py

import contextlib
import hashlib
import inspect
import json
import logging
import math
import re
import uuid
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
_RESERVED_SESSION_ID_PREFIXES = ("dedup:",)
_SESSION_META_PREFIX = "chat:session:meta:"
_USER_SESSIONS_PREFIX = "chat:user:sessions:"
_FEEDBACK_PREFIX = "chat:feedback:"
_SESSION_CLEAR_GEN_PREFIX = "chat:session:gen:"
_SESSION_CLEAR_COMPAT_PREFIX = "chat:session:clear-compat:"
_STAGING_KEY_RE = re.compile(r"^chat:(?:history|feedback):.+:migrating:[0-9a-f]{32}$")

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

# ISO-8601 4자리 연도(0001~9999)와 일치하는 유효 Unix epoch 초 범위
_MIN_EPOCH_TS = -62135596800.0  # 0001-01-01T00:00:00+00:00
_MAX_EPOCH_TS = 253402300799.999999  # 9999-12-31T23:59:59.999999+00:00

# 레거시 키 배치 마이그레이션 및 동시성 CAS 재시도 상한 (Redis 타임아웃/무한루프 방지)
_MIGRATION_BATCH_SIZE = 100
_MIGRATION_MAX_RETRIES = 5
_LEGACY_SCAN_COUNT = 200

# 여러 Lua 스크립트가 공유하는 공통 헬퍼 (Unicode 공백 트림, 키 타입 검사, 엄격한 ISO-8601 파싱/포매팅)
_LUA_COMMON_HELPERS = """
local function _trim(s)
    if type(s) ~= "string" then
        return ""
    end
    local n = #s
    local i = 1
    while i <= n do
        local b1 = string.byte(s, i)
        if (b1 >= 9 and b1 <= 13) or (b1 >= 28 and b1 <= 32) then
            i = i + 1
        elseif b1 == 194 and i + 1 <= n then
            local b2 = string.byte(s, i + 1)
            if b2 == 133 or b2 == 160 then
                i = i + 2
            else
                break
            end
        elseif i + 2 <= n then
            local b2 = string.byte(s, i + 1)
            local b3 = string.byte(s, i + 2)
            if b1 == 225 and b2 == 154 and b3 == 128 then
                i = i + 3
            elseif b1 == 226 and b2 == 128 and ((b3 >= 128 and b3 <= 138) or b3 == 168 or b3 == 169 or b3 == 175) then
                i = i + 3
            elseif b1 == 226 and b2 == 129 and b3 == 159 then
                i = i + 3
            elseif b1 == 227 and b2 == 128 and b3 == 128 then
                i = i + 3
            else
                break
            end
        else
            break
        end
    end
    local j = n
    while j >= i do
        local b1 = string.byte(s, j)
        if (b1 >= 9 and b1 <= 13) or (b1 >= 28 and b1 <= 32) then
            j = j - 1
        elseif j - 1 >= i and string.byte(s, j - 1) == 194 and (b1 == 133 or b1 == 160) then
            j = j - 2
        elseif j - 2 >= i then
            local p1 = string.byte(s, j - 2)
            local p2 = string.byte(s, j - 1)
            if p1 == 225 and p2 == 154 and b1 == 128 then
                j = j - 3
            elseif p1 == 226 and p2 == 128 and ((b1 >= 128 and b1 <= 138) or b1 == 168 or b1 == 169 or b1 == 175) then
                j = j - 3
            elseif p1 == 226 and p2 == 129 and b1 == 159 then
                j = j - 3
            elseif p1 == 227 and p2 == 128 and b1 == 128 then
                j = j - 3
            else
                break
            end
        else
            break
        end
    end
    if i > j then
        return ""
    end
    return string.sub(s, i, j)
end

local function _key_type(k)
    local t = redis.call("TYPE", k)
    if type(t) == "table" then
        return t["ok"] or ""
    end
    return tostring(t)
end

local function _parse_iso8601_epoch(raw)
    if type(raw) ~= "string" then
        return nil
    end
    local s = _trim(raw)
    if s == "" then
        return nil
    end
    local ys, ms, ds = string.match(s, "^(%d%d%d%d)%-(%d%d)%-(%d%d)")
    local rest_idx = 11
    if not ys then
        ys, ms, ds = string.match(s, "^(%d%d%d%d)(%d%d)(%d%d)")
        if not ys then
            return nil
        end
        rest_idx = 9
    end
    local y = tonumber(ys)
    local mo = tonumber(ms)
    local d = tonumber(ds)
    if not y or not mo or not d or y < 1 or mo < 1 or mo > 12 or d < 1 then
        return nil
    end
    local mdays = {31, 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31}
    local max_d = mdays[mo]
    if mo == 2 and ((y % 4 == 0 and y % 100 ~= 0) or (y % 400 == 0)) then
        max_d = 29
    end
    if d > max_d then
        return nil
    end
    local hh, mi, ss, frac, offset_sec = 0, 0, 0, 0, 0
    local rest = string.sub(s, rest_idx)
    if rest ~= "" then
        local sep = string.sub(rest, 1, 1)
        if sep ~= "T" and sep ~= "t" and sep ~= " " then
            return nil
        end
        local tpart = string.sub(rest, 2)
        local hhs, mis, sss, tail = string.match(tpart, "^(%d%d):(%d%d):(%d%d)(.*)$")
        if not hhs then
            hhs, mis, tail = string.match(tpart, "^(%d%d):(%d%d)(.*)$")
            sss = "00"
        end
        if not hhs then
            return nil
        end
        hh = tonumber(hhs)
        mi = tonumber(mis)
        ss = tonumber(sss)
        if not hh or not mi or not ss or hh > 23 or mi > 59 or ss > 59 then
            return nil
        end
        if tail ~= "" then
            if string.sub(tail, 1, 1) == "." then
                local fdigits, after_f = string.match(tail, "^%.(%d+)(.*)$")
                if not fdigits then
                    return nil
                end
                frac = tonumber("0." .. fdigits) or 0
                tail = after_f
            end
            if tail ~= "" and tail ~= "Z" and tail ~= "z" then
                local sign, ohs, oms = string.match(tail, "^([+-])(%d%d):(%d%d)$")
                if not sign then
                    sign, ohs, oms = string.match(tail, "^([+-])(%d%d)(%d%d)$")
                end
                if not sign then
                    return nil
                end
                local oh = tonumber(ohs)
                local om = tonumber(oms)
                if not oh or not om or oh > 23 or om > 59 then
                    return nil
                end
                local mult = (sign == "-") and -1 or 1
                offset_sec = mult * (oh * 3600 + om * 60)
            end
        end
    end
    local yy = y - (mo <= 2 and 1 or 0)
    local era = math.floor(yy / 400)
    local yoe = yy - era * 400
    local mm_adj = mo + (mo > 2 and -3 or 9)
    local doy = math.floor((153 * mm_adj + 2) / 5) + d - 1
    local doe = yoe * 365 + math.floor(yoe / 4) - math.floor(yoe / 100) + doy
    local days = era * 146097 + doe - 719468
    return days * 86400 + hh * 3600 + mi * 60 + ss - offset_sec + frac
end

local function _epoch_to_iso(ts)
    if type(ts) ~= "number" or ts ~= ts or ts < -62135596800 or ts > 253402300799.999999 then
        return nil
    end
    local whole = math.floor(ts)
    local micros = math.floor((ts - whole) * 1000000 + 0.5)
    if micros >= 1000000 then
        whole = whole + 1
        micros = micros - 1000000
    end
    if whole < -62135596800 or whole > 253402300799 then
        return nil
    end
    local days = math.floor(whole / 86400)
    local rem = whole - days * 86400
    local hh = math.floor(rem / 3600)
    rem = rem - hh * 3600
    local mi = math.floor(rem / 60)
    local ss = rem - mi * 60
    local z = days + 719468
    local era = math.floor(z / 146097)
    local doe = z - era * 146097
    local yoe = math.floor((doe - math.floor(doe / 1460) + math.floor(doe / 36524) - math.floor(doe / 146096)) / 365)
    local y = yoe + era * 400
    local doy = doe - (365 * yoe + math.floor(yoe / 4) - math.floor(yoe / 100))
    local mp = math.floor((5 * doy + 2) / 153)
    local d = doy - math.floor((153 * mp + 2) / 5) + 1
    local m = mp + (mp < 10 and 3 or -9)
    y = y + (m <= 2 and 1 or 0)
    if y < 1 or y > 9999 then
        return nil
    end
    if micros > 0 then
        return string.format("%04d-%02d-%02dT%02d:%02d:%02d.%06d+00:00", y, m, d, hh, mi, ss, micros)
    end
    return string.format("%04d-%02d-%02dT%02d:%02d:%02d+00:00", y, m, d, hh, mi, ss)
end

local function _validate_meta_ts_lua(meta_obj)
    local ts_score = 0
    local iso_score = 0
    if meta_obj["last_active_ts"] ~= nil then
        if type(meta_obj["last_active_ts"]) ~= "number" then
            return nil
        end
        local v = meta_obj["last_active_ts"]
        if not _epoch_to_iso(v) then
            return nil
        end
        ts_score = v
    end
    if meta_obj["last_active_at"] ~= nil then
        local parsed = _parse_iso8601_epoch(meta_obj["last_active_at"])
        if not parsed or not _epoch_to_iso(parsed) then
            return nil
        end
        iso_score = parsed
    end
    return math.max(ts_score, iso_score)
end
"""

# 동일 (role, turn_id) 또는 message_id의 중복 저장을 Redis Set(O(1)) + 레거시/만료 백필로 차단하고,
# RPUSH 직전에 키 타입·메타/타임스탬프 무결성·소유권을 원자적으로 검증/선점하는 Lua 스크립트
_ATOMIC_ADD_MESSAGE_LUA = (
    _LUA_COMMON_HELPERS
    + """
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
if expected_user_id == "" then
    return -3
end
local t_zset = _key_type(user_sessions_key)
if t_zset ~= "none" and t_zset ~= "zset" then
    return -4
end

local has_zscore = false
local existing_zscore = 0
if session_id ~= "" then
    local raw_zscore = redis.call("ZSCORE", user_sessions_key, session_id)
    if raw_zscore ~= false and raw_zscore ~= nil then
        has_zscore = true
        existing_zscore = tonumber(raw_zscore) or 0
    end
end
local history_exists = (redis.call("EXISTS", key) == 1)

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
        if stored_owner ~= expected_user_id then
            return -3
        end
        meta_obj["user_id"] = stored_owner
    elseif not has_zscore then
        -- 소유자 없는 레거시 메타는 ZSET 독립 소유권 증명이 있는 경우에만 허용
        return -3
    end
    local validated_score = _validate_meta_ts_lua(meta_obj)
    if not validated_score then
        return -5
    end
    existing_meta_score = validated_score
elseif history_exists and not has_zscore then
    -- 메타데이터 없이 이미 히스토리가 존재하는 세션도 ZSET 소유권 증명 없으면 거부
    return -3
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

-- 메타가 없거나 user_id가 비어 있는(ZSET 증명된) 기존 메타에 대해서는 RPUSH 직전 소유권을 원자적으로 선점해 경합 차단
if (not meta_obj or meta_obj["user_id"] == nil) and expected_user_id ~= "" and session_id ~= "" then
    local claim_score = math.max(existing_zscore, existing_meta_score, score)
    local claim_meta = meta_obj or {
        session_id = session_id,
        created_at = now_iso,
        ephemeral_claim = true
    }
    claim_meta["session_id"] = claim_meta["session_id"] or session_id
    claim_meta["created_at"] = claim_meta["created_at"] or now_iso
    claim_meta["user_id"] = expected_user_id
    claim_meta["last_active_ts"] = claim_score
    if claim_score == score and now_iso ~= "" and _epoch_to_iso(score) then
        claim_meta["last_active_at"] = now_iso
    else
        local iso_val = _epoch_to_iso(claim_score)
        if not iso_val then
            return -5
        end
        claim_meta["last_active_at"] = iso_val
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
)

# 세션 메타와 ZSET을 현재 Redis 값과 원자적으로 병합 갱신하는 Lua 스크립트
# - 손상/배열 메타데이터는 -2, 잘못된 타임스탬프는 -5, WRONGTYPE은 -4 반환으로 거부(조용한 덮어쓰기 금지)
# - KEYS[3]의 ZSET 소유자와 최신 meta.user_id가 다르면 -1 반환해 최신 소유자 ZSET 키로 재시도
# - 다른 소유자의 세션을 덮어쓰려 하면 -3 반환으로 차단
# - preserve_existing_fields=1(register_session)이면 동시 rename/메시지 업데이트를 덮어쓰지 않음
_ATOMIC_TOUCH_SESSION_LUA = (
    _LUA_COMMON_HELPERS
    + """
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

if explicit_user_id == "" then
    return -3
end
if current_owner ~= "" and current_owner ~= explicit_user_id then
    return -3
end

local effective_user_id = current_owner
if effective_user_id == "" then
    effective_user_id = explicit_user_id
end

if effective_user_id ~= expected_zset_owner then
    return -1
end

local has_zscore = false
local existing_zscore = 0
if effective_user_id ~= "" then
    local raw_zscore = redis.call("ZSCORE", user_sessions_key, session_id)
    if raw_zscore ~= false and raw_zscore ~= nil then
        has_zscore = true
        existing_zscore = tonumber(raw_zscore) or 0
    end
end

-- 기존 비소유 레거시 메타 또는 메타 없는 기존 히스토리는 ZSET 독립 소유권 증명이 있는 경우에만 허용
if current_owner == "" and (not is_new_meta or redis.call("EXISTS", history_key) == 1) and not has_zscore then
    return -3
end

local meta_score = _validate_meta_ts_lua(meta)
if not meta_score then
    return -5
end

local was_ephemeral_claim = (meta["ephemeral_claim"] == true)
meta["ephemeral_claim"] = nil
if not meta["session_id"] then
    meta["session_id"] = session_id
end
if not meta["created_at"] then
    meta["created_at"] = now_iso
end

local baseline_score = math.max(meta_score, existing_zscore)
local is_strictly_newer = (is_new_meta and not has_zscore) or (score > baseline_score)
local max_score = math.max(baseline_score, score)

meta["last_active_ts"] = max_score
if max_score == score and now_iso ~= "" and _epoch_to_iso(score) then
    meta["last_active_at"] = now_iso
else
    local iso_val = _epoch_to_iso(max_score)
    if not iso_val then
        return -5
    end
    meta["last_active_at"] = iso_val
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
)

# 이전 UUID generation 마커를 관측값이 바뀌지 않은 경우에만 호환 정수로 원자 정규화한다.
_ATOMIC_NORMALIZE_CLEAR_MARKER_LUA = (
    _LUA_COMMON_HELPERS
    + """
local gen_key = KEYS[1]
local compat_key = KEYS[2]
local expected_marker = ARGV[1]
local t_gen = _key_type(gen_key)
local t_compat = _key_type(compat_key)
if (t_gen ~= "none" and t_gen ~= "string")
    or (t_compat ~= "none" and t_compat ~= "string") then
    return -4
end
if redis.call("GET", gen_key) ~= expected_marker
    or string.match(expected_marker, "^%-?%d+$") then
    return 0
end
local ttl = redis.call("PTTL", gen_key)
redis.call("SET", compat_key, expected_marker .. "|1")
redis.call("SET", gen_key, "1")
if ttl > 0 then
    redis.call("PEXPIRE", compat_key, ttl)
    redis.call("PEXPIRE", gen_key, ttl)
else
    redis.call("PERSIST", compat_key)
    redis.call("PERSIST", gen_key)
end
return 1
"""
)

# 세션 히스토리·dedup Set·메타·선언된 소유자 ZSET 역색인을 단일 원자 연산으로 삭제하는 Lua 스크립트 (Redis Cluster KEYS 규약 준수)
_ATOMIC_CLEAR_HISTORY_LUA = (
    _LUA_COMMON_HELPERS
    + """
local history_key = KEYS[1]
local dedup_key = KEYS[2]
local meta_key = KEYS[3]
local explicit_zset_key = KEYS[4]
local meta_zset_key = KEYS[5]
local gen_key = KEYS[6]
local compat_key = KEYS[7]
local session_id = ARGV[1]
local explicit_user_id = ARGV[2]
local expected_meta_user_id = ARGV[3]

local t_gen = _key_type(gen_key)
local t_compat = _key_type(compat_key)
if (t_gen ~= "none" and t_gen ~= "string")
    or (t_compat ~= "none" and t_compat ~= "string") then
    return -4
end

local meta_raw = redis.call("GET", meta_key)
local remove_meta_session = false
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
                remove_meta_session = true
            end
        end
    end
end
if (explicit_user_id ~= "" and _key_type(explicit_zset_key) ~= "none"
    and _key_type(explicit_zset_key) ~= "zset")
    or (remove_meta_session and _key_type(meta_zset_key) ~= "none"
    and _key_type(meta_zset_key) ~= "zset") then
    return -4
end
-- Generation 키는 구버전 INCR clear 스크립트와 계속 호환되어야 한다.
-- UUID/손상된 값은 정수 카운터로 정규화하고, 카운터를 먼저 갱신해 실패 시
-- ZSET 삭제 등 부분 변경이 발생하지 않도록 한다.
local current_generation = redis.call("GET", gen_key)
if current_generation and not string.match(current_generation, "^%-?%d+$") then
    redis.call("SET", compat_key, current_generation .. "|1")
    redis.call("SET", gen_key, "1")
end
local incremented = redis.pcall("INCR", gen_key)
if type(incremented) == "table" and incremented.err then
    -- Preserve an unmistakable epoch-change marker so an in-flight migration
    -- cannot mistake the reset counter for an earlier generation with the same value.
    redis.call("SET", compat_key, "counter-reset")
    redis.call("SET", gen_key, "0")
    incremented = redis.pcall("INCR", gen_key)
end
if type(incremented) == "table" and incremented.err then
    return -4
end
redis.call("PERSIST", gen_key)
redis.call("PERSIST", compat_key)
if remove_meta_session then
    redis.call("ZREM", meta_zset_key, session_id)
end
if explicit_user_id ~= "" then
    redis.call("ZREM", explicit_zset_key, session_id)
end

-- Tombstone은 패딩된 레거시 별칭이 모두 정리될 때까지 보존한다. 해당 별칭은
-- 별도 키이며 TTL이 없을 수도 있어 canonical 키 TTL만으로 안전한 만료 시점을 계산할 수 없다.
redis.call("DEL", history_key, dedup_key, meta_key)
return 1
"""
)

# 히스토리가 전혀 저장되지 않은 빈 세션만 안전하게 정리하는 Lua 스크립트
_ATOMIC_CLEANUP_EMPTY_SESSION_LUA = (
    _LUA_COMMON_HELPERS
    + """
local history_key = KEYS[1]
local meta_key = KEYS[2]
local user_sessions_key = KEYS[3]
local session_id = ARGV[1]
local caller_user_id = ARGV[2]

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
)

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

# 신규 세션 또는 ZSET으로 독립 소유권이 증명된 비소유 레거시 세션만 원자적으로 선점·검증하는 Lua 스크립트
_ATOMIC_CLAIM_SESSION_OWNER_LUA = (
    _LUA_COMMON_HELPERS
    + """
local meta_key = KEYS[1]
local user_sessions_key = KEYS[2]
local history_key = KEYS[3]
local caller_user_id = ARGV[1]
local meta_json = ARGV[2]
local ttl = tonumber(ARGV[3])
local session_id = ARGV[4]
local score = tonumber(ARGV[5])
local now_iso = ARGV[6] or ""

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
local t_hist = _key_type(history_key)
if t_hist ~= "none" and t_hist ~= "list" then
    return -4
end

local raw_zscore = redis.call("ZSCORE", user_sessions_key, session_id)
local has_zscore = (raw_zscore ~= false and raw_zscore ~= nil)
local existing_zscore = has_zscore and (tonumber(raw_zscore) or 0) or 0

local existing_raw = redis.call("GET", meta_key)
if not existing_raw then
    -- 이미 히스토리가 존재하는 세션의 메타가 없다면, 호출자의 ZSET에 등록되어 있을 때만 소유권 복구 허용
    if redis.call("EXISTS", history_key) == 1 and not has_zscore then
        return 0
    end
    local claim_score = math.max(existing_zscore, score)
    local ok_i, init_meta = pcall(cjson.decode, meta_json)
    if not ok_i or type(init_meta) ~= "table" then
        return 0
    end
    init_meta["last_active_ts"] = claim_score
    if claim_score == score and now_iso ~= "" and _epoch_to_iso(score) then
        init_meta["last_active_at"] = now_iso
    else
        local iso_val = _epoch_to_iso(claim_score)
        if not iso_val then
            return -5
        end
        init_meta["last_active_at"] = iso_val
    end
    redis.call("SET", meta_key, cjson.encode(init_meta), "EX", ttl)
    redis.call("ZADD", user_sessions_key, claim_score, session_id)
    redis.call("EXPIRE", user_sessions_key, ttl)
    return 1
end

local ok, meta = pcall(cjson.decode, existing_raw)
if not ok or string.match(existing_raw, "^%s*{") == nil or type(meta) ~= "table" or meta[1] ~= nil then
    return 0
end
if meta["user_id"] == nil then
    -- 소유자 없는 레거시 메타는 호출자 ZSET에 이미 등재된 독립 소유권 증명이 있는 경우에만 선점 허용
    if not has_zscore then
        return 0
    end
    local existing_meta_score = _validate_meta_ts_lua(meta)
    if not existing_meta_score then
        return 0
    end
    local claim_score = math.max(existing_zscore, existing_meta_score, score)
    meta["user_id"] = caller_user_id
    meta["session_id"] = meta["session_id"] or session_id
    meta["created_at"] = meta["created_at"] or now_iso
    meta["last_active_ts"] = claim_score
    if claim_score == score and now_iso ~= "" and _epoch_to_iso(score) then
        meta["last_active_at"] = now_iso
    else
        local iso_val = _epoch_to_iso(claim_score)
        if not iso_val then
            return -5
        end
        meta["last_active_at"] = iso_val
    end
    redis.call("SET", meta_key, cjson.encode(meta), "EX", ttl)
    redis.call("ZADD", user_sessions_key, claim_score, session_id)
    redis.call("EXPIRE", user_sessions_key, ttl)
    return 1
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
)

# 마이그레이션 Lua 스크립트가 공유하는 소유권·ZSET 증명·리스트/해시 내용 다이제스트 검증 헬퍼
_LUA_MIGRATION_HELPERS = (
    _LUA_COMMON_HELPERS
    + """
local function _parse_meta_checked(meta_val)
    if not meta_val then
        return 1, nil, "", 0
    end
    if string.match(meta_val, "^%s*{") == nil then
        return -2, nil, "", 0
    end
    local ok_m, m_obj = pcall(cjson.decode, meta_val)
    if not ok_m or type(m_obj) ~= "table" or m_obj[1] ~= nil then
        return -2, nil, "", 0
    end
    local ts_val = _validate_meta_ts_lua(m_obj)
    if not ts_val then
        return -5, nil, "", 0
    end
    local owner = ""
    if m_obj["user_id"] ~= nil then
        if type(m_obj["user_id"]) ~= "string" then
            return -2, nil, "", 0
        end
        owner = _trim(m_obj["user_id"])
        if owner == "" then
            return -2, nil, "", 0
        end
    end
    return 1, m_obj, owner, ts_val
end

local function _has_zset_proof(raw_zset, clean_zset, expected_owner, raw_sid, clean_sid)
    if expected_owner == "" then
        return false
    end
    if raw_sid ~= "" then
        local z1 = redis.call("ZSCORE", raw_zset, raw_sid)
        local z2 = redis.call("ZSCORE", clean_zset, raw_sid)
        if (z1 ~= false and z1 ~= nil) or (z2 ~= false and z2 ~= nil) then
            return true
        end
    end
    if clean_sid ~= "" then
        local z3 = redis.call("ZSCORE", raw_zset, clean_sid)
        local z4 = redis.call("ZSCORE", clean_zset, clean_sid)
        if (z3 ~= false and z3 ~= nil) or (z4 ~= false and z4 ~= nil) then
            return true
        end
    end
    return false
end

local function _verify_migration_ownership(raw_val, clean_val, raw_zset, clean_zset, expected_owner, raw_sid, clean_sid, allow_missing_zset_proof)
    local r_code, r_obj, r_owner, r_ts = _parse_meta_checked(raw_val)
    if r_code ~= 1 then
        return r_code, nil, nil, "", "", 0, 0
    end
    local c_code, c_obj, c_owner, c_ts = _parse_meta_checked(clean_val)
    if c_code ~= 1 then
        return c_code, nil, nil, "", "", 0, 0
    end
    if expected_owner == "" then
        return -7, nil, nil, "", "", 0, 0
    end
    if (c_owner ~= "" and r_owner ~= "" and c_owner ~= r_owner)
        or (r_owner ~= "" and r_owner ~= expected_owner)
        or (c_owner ~= "" and c_owner ~= expected_owner) then
        return -7, nil, nil, "", "", 0, 0
    end
    if r_owner == "" and allow_missing_zset_proof ~= true
        and not _has_zset_proof(raw_zset, clean_zset, expected_owner, raw_sid, clean_sid) then
        return -7, nil, nil, "", "", 0, 0
    end
    return 1, r_obj, c_obj, r_owner, c_owner, r_ts, c_ts
end

local function _list_digest(list_key)
    local len = redis.call("LLEN", list_key)
    if len == 0 then
        return "0:"
    end
    local items = redis.call("LRANGE", list_key, 0, -1)
    local acc = tostring(len)
    for _, v in ipairs(items) do
        acc = redis.sha1hex(acc .. "\\0" .. v)
    end
    return acc
end

local function _hash_digest(hash_key)
    local raw_flat = redis.call("HGETALL", hash_key)
    local count = #raw_flat / 2
    if count == 0 then
        return "0:"
    end
    local pairs_list = {}
    for i = 1, #raw_flat, 2 do
        table.insert(pairs_list, {k = raw_flat[i], v = raw_flat[i + 1]})
    end
    table.sort(pairs_list, function(a, b) return a.k < b.k end)
    local acc = tostring(count)
    for _, p in ipairs(pairs_list) do
        acc = redis.sha1hex(acc .. "\\0" .. p.k .. "\\0" .. p.v)
    end
    return acc
end

local function _detect_clear_conflict(gen_key, compat_key, expected_token, had_meta, had_hist, had_zset, clean_val, clean_hist, clean_zset, clean_sid, expected_owner, synthetic_token, ttl, meta_expiry_ms, hist_expiry_ms, zset_expiry_ms)
    meta_expiry_ms = tonumber(meta_expiry_ms) or -1
    hist_expiry_ms = tonumber(hist_expiry_ms) or -1
    zset_expiry_ms = tonumber(zset_expiry_ms) or -1
    local cur_token = redis.call("GET", gen_key) or ""
    local compat_type = _key_type(compat_key)
    if compat_type ~= "none" and compat_type ~= "string" then
        return true
    end
    local compat_value = redis.call("GET", compat_key) or ""
    if compat_value == "counter-reset" then
        return true
    end
    if cur_token ~= expected_token then
        if compat_value ~= (expected_token .. "|" .. cur_token) then
            return true
        end
    end
    local redis_time = redis.call("TIME")
    local now_ms = tonumber(redis_time[1]) * 1000 + math.floor(tonumber(redis_time[2]) / 1000)
    local function expired_at(expiry_ms)
        return expiry_ms == -2 or (expiry_ms > 0 and now_ms >= expiry_ms)
    end
    local meta_missing = had_meta == "1" and not clean_val
        and not expired_at(meta_expiry_ms)
    local hist_missing = had_hist == "1" and redis.call("EXISTS", clean_hist) == 0
        and not expired_at(hist_expiry_ms)
    local zset_member_missing = false
    if had_zset == "1" and expected_owner ~= "" then
        local score = redis.call("ZSCORE", clean_zset, clean_sid)
        if score == false or score == nil then
            local zset_gone = _key_type(clean_zset) == "none"
            zset_member_missing = not (zset_gone and expired_at(zset_expiry_ms))
        end
    end
    local older_cleared = meta_missing or hist_missing or zset_member_missing
    if older_cleared then
        if cur_token == "" and synthetic_token ~= "" then
            redis.call("INCR", gen_key)
        end
        return true
    end
    return false
end
"""
)

# 스테이징 임시 리스트 청크 적재 + TTL 설정을 단일 Lua 호출로 원자 실행 (TTL 누락 고아 키 방지)
_ATOMIC_STAGE_LIST_CHUNK_LUA = (
    _LUA_COMMON_HELPERS
    + """
local temp_key = KEYS[1]
local ttl = tonumber(ARGV[1])
local t = _key_type(temp_key)
if t ~= "none" and t ~= "list" then
    return -4
end
for i = 2, #ARGV do
    redis.call("RPUSH", temp_key, ARGV[i])
end
if redis.call("EXISTS", temp_key) == 1 then
    redis.call("EXPIRE", temp_key, ttl)
end
return 1
"""
)

# 스테이징 임시 해시 청크 적재 + TTL 설정을 단일 Lua 호출로 원자 실행
_ATOMIC_STAGE_HASH_CHUNK_LUA = (
    _LUA_COMMON_HELPERS
    + """
local temp_key = KEYS[1]
local ttl = tonumber(ARGV[1])
local t = _key_type(temp_key)
if t ~= "none" and t ~= "hash" then
    return -4
end
for i = 2, #ARGV, 2 do
    redis.call("HSET", temp_key, ARGV[i], ARGV[i + 1])
end
if redis.call("EXISTS", temp_key) == 1 then
    redis.call("EXPIRE", temp_key, ttl)
end
return 1
"""
)

# 레거시 마이그레이션 사전 검증 Lua: 손상 메타·소유권·ZSET 증명 확인 후 삭제 마커 및 정식 키 존재 플래그 반환
_ATOMIC_MIGRATE_META_CHECK_LUA = (
    _LUA_MIGRATION_HELPERS
    + """
local raw_hist = KEYS[1]
local clean_hist = KEYS[2]
local raw_dedup = KEYS[3]
local clean_dedup = KEYS[4]
local raw_meta = KEYS[5]
local clean_meta = KEYS[6]
local raw_fb = KEYS[7]
local clean_fb = KEYS[8]
local raw_zset = KEYS[9]
local clean_zset = KEYS[10]
local gen_key = KEYS[11]
local expected_owner = ARGV[1] or ""
local raw_sid = ARGV[2] or ""
local clean_sid = ARGV[3] or ""

local checks = {
    {raw_hist, "list"}, {clean_hist, "list"},
    {raw_dedup, "set"}, {clean_dedup, "set"},
    {raw_meta, "string"}, {clean_meta, "string"},
    {raw_fb, "hash"}, {clean_fb, "hash"},
    {gen_key, "string"},
}
for _, pair in ipairs(checks) do
    local t = _key_type(pair[1])
    if t ~= "none" and t ~= pair[2] then
        return -4
    end
end
if expected_owner ~= "" then
    for _, zkey in ipairs({raw_zset, clean_zset}) do
        local tz = _key_type(zkey)
        if tz ~= "none" and tz ~= "zset" then
            return -4
        end
    end
end

local raw_val = redis.call("GET", raw_meta)
local r_code = _parse_meta_checked(raw_val)
if r_code ~= 1 then
    return r_code
end

local has_raw_data = (raw_val ~= false and raw_val ~= nil)
    or (redis.call("EXISTS", raw_hist) == 1)
    or (redis.call("EXISTS", raw_fb) == 1)
    or (redis.call("EXISTS", raw_dedup) == 1)
if not has_raw_data then
    return 0
end

local clean_val = redis.call("GET", clean_meta)
local v_code = _verify_migration_ownership(
    raw_val, clean_val, raw_zset, clean_zset, expected_owner, raw_sid, clean_sid
)
if v_code ~= 1 then
    return v_code
end

local cur_token = redis.call("GET", gen_key) or ""
local had_meta = (clean_val ~= false and clean_val ~= nil) and "1" or "0"
local had_hist = (redis.call("EXISTS", clean_hist) == 1) and "1" or "0"
local had_zset = "0"
if expected_owner ~= "" then
    local cz = redis.call("ZSCORE", clean_zset, clean_sid)
    if cz ~= false and cz ~= nil then
        had_zset = "1"
    end
end
local redis_time = redis.call("TIME")
local now_ms = tonumber(redis_time[1]) * 1000 + math.floor(tonumber(redis_time[2]) / 1000)
local function expiry_ms(key)
    local pttl = redis.call("PTTL", key)
    if pttl == -1 then
        return -1
    elseif pttl == -2 then
        return -2
    elseif pttl < 0 then
        return 0
    end
    return now_ms + pttl
end
return {
    1, cur_token, had_meta, had_hist, had_zset,
    expiry_ms(clean_meta), expiry_ms(clean_hist), expiry_ms(clean_zset)
}
"""
)

# 빈 히스토리 세션의 레거시 dedup 집합도 유실 없이 clean_dedup으로 병합 이관하는 Lua
_ATOMIC_MIGRATE_EMPTY_HIST_DEDUP_LUA = (
    _LUA_MIGRATION_HELPERS
    + """
local raw_hist = KEYS[1]
local clean_hist = KEYS[2]
local raw_dedup = KEYS[3]
local clean_dedup = KEYS[4]
local raw_meta = KEYS[5]
local clean_meta = KEYS[6]
local raw_zset = KEYS[7]
local clean_zset = KEYS[8]
local gen_key = KEYS[9]
local compat_key = KEYS[10]
local ttl = tonumber(ARGV[1])
local expected_owner = ARGV[2] or ""
local expected_token = ARGV[3] or ""
local had_meta = ARGV[4] or "0"
local had_hist = ARGV[5] or "0"
local had_zset = ARGV[6] or "0"
local synthetic_token = ARGV[7] or ""
local raw_sid = ARGV[8] or ""
local clean_sid = ARGV[9] or ""
local batch_size = tonumber(ARGV[10]) or 100
local meta_expiry_ms = ARGV[11]
local hist_expiry_ms = ARGV[12]
local zset_expiry_ms = ARGV[13]

for _, pair in ipairs({{raw_hist, "list"}, {clean_hist, "list"}, {raw_dedup, "set"}, {clean_dedup, "set"}, {raw_meta, "string"}, {clean_meta, "string"}, {gen_key, "string"}}) do
    local t = _key_type(pair[1])
    if t ~= "none" and t ~= pair[2] then
        return -4
    end
end
if expected_owner ~= "" then
    for _, zkey in ipairs({raw_zset, clean_zset}) do
        local tz = _key_type(zkey)
        if tz ~= "none" and tz ~= "zset" then
            return -4
        end
    end
end
if redis.call("LLEN", raw_hist) > 0 then
    return -8
end
local raw_val = redis.call("GET", raw_meta)
local clean_val = redis.call("GET", clean_meta)
local v_code = _verify_migration_ownership(
    raw_val, clean_val, raw_zset, clean_zset, expected_owner, raw_sid, clean_sid
)
if v_code ~= 1 then
    return v_code
end
if _detect_clear_conflict(gen_key, compat_key, expected_token, had_meta, had_hist, had_zset, clean_val, clean_hist, clean_zset, clean_sid, expected_owner, synthetic_token, ttl, meta_expiry_ms, hist_expiry_ms, zset_expiry_ms) then
    redis.call("DEL", raw_dedup)
    return -9
end
-- Copy before removal so a failed SADD cannot lose source members. Repeated
-- batches are idempotent if SREM fails after some destination writes.
local members = redis.call("SRANDMEMBER", raw_dedup, batch_size) or {}
for _, m in ipairs(members) do
    redis.call("SADD", clean_dedup, m)
end
if #members > 0 then
    redis.call("SREM", raw_dedup, unpack(members))
end
if redis.call("EXISTS", clean_dedup) == 1 then
    redis.call("EXPIRE", clean_dedup, ttl)
end
if redis.call("EXISTS", raw_dedup) == 1 then
    return 1
end
return 2
"""
)

# 스테이징된 temp_hist 커밋 시 소유권·ZSET증명·clear마커·구버전삭제·내용다이제스트 원자 검증
_ATOMIC_COMMIT_MIGRATED_HISTORY_LUA = (
    _LUA_MIGRATION_HELPERS
    + """
local raw_hist = KEYS[1]
local clean_hist = KEYS[2]
local temp_hist = KEYS[3]
local raw_dedup = KEYS[4]
local clean_dedup = KEYS[5]
local raw_meta = KEYS[6]
local clean_meta = KEYS[7]
local raw_zset = KEYS[8]
local clean_zset = KEYS[9]
local gen_key = KEYS[10]
local compat_key = KEYS[11]
local expected_raw_digest = ARGV[1] or ""
local expected_clean_digest = ARGV[2] or ""
local ttl = tonumber(ARGV[3])
local expected_owner = ARGV[4] or ""
local expected_token = ARGV[5] or ""
local raw_sid = ARGV[6] or ""
local clean_sid = ARGV[7] or ""
local expect_temp = ARGV[8] or "0"
local had_meta = ARGV[9] or "0"
local had_hist = ARGV[10] or "0"
local had_zset = ARGV[11] or "0"
local synthetic_token = ARGV[12] or ""
local meta_expiry_ms = ARGV[13]
local hist_expiry_ms = ARGV[14]
local zset_expiry_ms = ARGV[15]

local type_checks = {
    {raw_hist, "list"}, {clean_hist, "list"}, {temp_hist, "list"},
    {raw_dedup, "set"}, {clean_dedup, "set"},
    {raw_meta, "string"}, {clean_meta, "string"},
    {gen_key, "string"},
}
for _, pair in ipairs(type_checks) do
    local t = _key_type(pair[1])
    if t ~= "none" and t ~= pair[2] then
        redis.call("DEL", temp_hist)
        return -4
    end
end
if expected_owner ~= "" then
    for _, zkey in ipairs({raw_zset, clean_zset}) do
        local tz = _key_type(zkey)
        if tz ~= "none" and tz ~= "zset" then
            redis.call("DEL", temp_hist)
            return -4
        end
    end
end

local raw_val = redis.call("GET", raw_meta)
local clean_val = redis.call("GET", clean_meta)
local v_code = _verify_migration_ownership(
    raw_val, clean_val, raw_zset, clean_zset, expected_owner, raw_sid, clean_sid, true
)
if v_code ~= 1 then
    redis.call("DEL", temp_hist)
    return v_code
end

if _detect_clear_conflict(gen_key, compat_key, expected_token, had_meta, had_hist, had_zset, clean_val, clean_hist, clean_zset, clean_sid, expected_owner, synthetic_token, ttl, meta_expiry_ms, hist_expiry_ms, zset_expiry_ms) then
    redis.call("DEL", temp_hist, raw_hist, raw_dedup)
    return -9
end

-- A still-active migration must retain current ZSET ownership proof. The relaxed
-- preflight proof above is used only to distinguish a concurrent clear first.
v_code = _verify_migration_ownership(
    raw_val, clean_val, raw_zset, clean_zset, expected_owner, raw_sid, clean_sid
)
if v_code ~= 1 then
    redis.call("DEL", temp_hist)
    return v_code
end

local cur_raw_digest = _list_digest(raw_hist)
local cur_clean_digest = _list_digest(clean_hist)
if cur_raw_digest ~= expected_raw_digest or cur_clean_digest ~= expected_clean_digest then
    redis.call("DEL", temp_hist)
    return -8
end

if expect_temp == "1" and redis.call("EXISTS", temp_hist) == 0 then
    return -8
end

if redis.call("EXISTS", temp_hist) == 1 then
    redis.call("RENAME", temp_hist, clean_hist)
    redis.call("EXPIRE", clean_hist, ttl)
end
redis.call("DEL", raw_hist, raw_dedup, clean_dedup)
return 1
"""
)

# 스테이징된 temp_fb 커밋 시 소유권·ZSET증명·내용다이제스트·temp_fb 존재 여부를 검증해 단일 원자 교체 (clear 시에도 피드백 보존)
_ATOMIC_COMMIT_MIGRATED_FEEDBACK_LUA = (
    _LUA_MIGRATION_HELPERS
    + """
local raw_fb = KEYS[1]
local clean_fb = KEYS[2]
local temp_fb = KEYS[3]
local raw_meta = KEYS[4]
local clean_meta = KEYS[5]
local raw_zset = KEYS[6]
local clean_zset = KEYS[7]
local expected_raw_digest = ARGV[1] or ""
local expected_clean_digest = ARGV[2] or ""
local ttl = tonumber(ARGV[3])
local expected_owner = ARGV[4] or ""
local raw_sid = ARGV[5] or ""
local clean_sid = ARGV[6] or ""
local expect_temp = ARGV[7] or "0"
local preflight_owner_proof = ARGV[8] == "1"

local type_checks = {
    {raw_fb, "hash"}, {clean_fb, "hash"}, {temp_fb, "hash"},
    {raw_meta, "string"}, {clean_meta, "string"},
}
for _, pair in ipairs(type_checks) do
    local t = _key_type(pair[1])
    if t ~= "none" and t ~= pair[2] then
        redis.call("DEL", temp_fb)
        return -4
    end
end
if expected_owner ~= "" then
    for _, zkey in ipairs({raw_zset, clean_zset}) do
        local tz = _key_type(zkey)
        if tz ~= "none" and tz ~= "zset" then
            redis.call("DEL", temp_fb)
            return -4
        end
    end
end

local raw_val = redis.call("GET", raw_meta)
local clean_val = redis.call("GET", clean_meta)
local v_code = _verify_migration_ownership(
    raw_val, clean_val, raw_zset, clean_zset, expected_owner, raw_sid, clean_sid, preflight_owner_proof
)
if v_code ~= 1 then
    redis.call("DEL", temp_fb)
    return v_code
end

local cur_raw_digest = _hash_digest(raw_fb)
local cur_clean_digest = _hash_digest(clean_fb)
if cur_raw_digest ~= expected_raw_digest or cur_clean_digest ~= expected_clean_digest then
    redis.call("DEL", temp_fb)
    return -8
end

if expect_temp == "1" and redis.call("EXISTS", temp_fb) == 0 then
    return -8
end

if redis.call("EXISTS", temp_fb) == 1 then
    redis.call("RENAME", temp_fb, clean_fb)
    redis.call("EXPIRE", clean_fb, ttl)
end
redis.call("DEL", raw_fb)
return 1
"""
)

# 데이터 이관 완료 후 최종 단계에서 소유권·ZSET증명·clear마커·구버전삭제를 재확인하고 raw_fb는 보존한 채 메타만 정리
_ATOMIC_FINALIZE_LEGACY_META_LUA = (
    _LUA_MIGRATION_HELPERS
    + """
local raw_meta = KEYS[1]
local clean_meta = KEYS[2]
local raw_zset = KEYS[3]
local clean_zset = KEYS[4]
local gen_key = KEYS[5]
local raw_hist = KEYS[6]
local raw_dedup = KEYS[7]
local clean_hist = KEYS[8]
local compat_key = KEYS[9]
local clean_sid = ARGV[1]
local ttl = tonumber(ARGV[2])
local expected_owner = ARGV[3] or ""
local expected_token = ARGV[4] or ""
local raw_sid = ARGV[5] or ""
local had_meta = ARGV[6] or "0"
local had_hist = ARGV[7] or "0"
local had_zset = ARGV[8] or "0"
local synthetic_token = ARGV[9] or ""
local force_clear = ARGV[10] or "0"
local meta_expiry_ms = ARGV[11]
local hist_expiry_ms = ARGV[12]
local zset_expiry_ms = ARGV[13]

for _, pair in ipairs({{raw_meta, "string"}, {clean_meta, "string"}, {gen_key, "string"}, {raw_hist, "list"}, {raw_dedup, "set"}, {clean_hist, "list"}}) do
    local tm = _key_type(pair[1])
    if tm ~= "none" and tm ~= pair[2] then
        return -4
    end
end
if expected_owner ~= "" then
    for _, zkey in ipairs({raw_zset, clean_zset}) do
        local tz = _key_type(zkey)
        if tz ~= "none" and tz ~= "zset" then
            return -4
        end
    end
end

local raw_val = redis.call("GET", raw_meta)
local clean_val = redis.call("GET", clean_meta)
local v_code, r_obj, c_obj, r_owner, c_owner, r_ts, c_ts = _verify_migration_ownership(
    raw_val, clean_val, raw_zset, clean_zset, expected_owner, raw_sid, clean_sid, true
)
if v_code ~= 1 then
    return v_code
end

local is_cleared = (force_clear == "1") or _detect_clear_conflict(
    gen_key, compat_key, expected_token, had_meta, had_hist, had_zset, clean_val, clean_hist, clean_zset, clean_sid, expected_owner, synthetic_token, ttl,
    meta_expiry_ms, hist_expiry_ms, zset_expiry_ms
)
if is_cleared then
    -- 삭제된 canonical 세션을 복원하지 않고 낡은 raw 메타·히스토리·dedup만 정리 (raw_fb는 보존)
    redis.call("DEL", raw_meta, raw_hist, raw_dedup)
    return -9
end

v_code, r_obj, c_obj, r_owner, c_owner, r_ts, c_ts = _verify_migration_ownership(
    raw_val, clean_val, raw_zset, clean_zset, expected_owner, raw_sid, clean_sid
)
if v_code ~= 1 then
    return v_code
end

if not raw_val then
    return 1
end

if not clean_val then
    r_obj["session_id"] = clean_sid
    r_obj["user_id"] = (r_owner ~= "") and r_owner or expected_owner
    if r_ts > 0 then
        local iso_val = _epoch_to_iso(r_ts)
        if not iso_val then
            return -5
        end
        r_obj["last_active_ts"] = r_ts
        r_obj["last_active_at"] = iso_val
    end
    redis.call("SET", clean_meta, cjson.encode(r_obj), "EX", ttl)
    redis.call("DEL", raw_meta)
    return 1
end

c_obj["session_id"] = clean_sid
if c_owner ~= "" then
    c_obj["user_id"] = c_owner
else
    c_obj["user_id"] = (r_owner ~= "") and r_owner or expected_owner
end
if not c_obj["name"] and r_obj["name"] then
    c_obj["name"] = r_obj["name"]
end
if (not c_obj["preview"] or c_obj["preview"] == cjson.null) and r_obj["preview"] and r_obj["preview"] ~= cjson.null then
    c_obj["preview"] = r_obj["preview"]
end
if not c_obj["created_at"] and r_obj["created_at"] then
    c_obj["created_at"] = r_obj["created_at"]
end
if r_obj["ephemeral_claim"] ~= true then
    c_obj["ephemeral_claim"] = nil
end

local best_ts = math.max(c_ts, r_ts)
if best_ts > 0 then
    local iso_val = _epoch_to_iso(best_ts)
    if not iso_val then
        return -5
    end
    c_obj["last_active_ts"] = best_ts
    c_obj["last_active_at"] = iso_val
end

redis.call("SET", clean_meta, cjson.encode(c_obj), "EX", ttl)
redis.call("DEL", raw_meta)
return 1
"""
)

# 정규 세션 ID의 메타데이터 소유자를 엄격 검증하고 패딩된 user_id를 정규화 (미존재 0, 타소유자 -7)
_ATOMIC_NORMALIZE_META_OWNER_LUA = (
    _LUA_COMMON_HELPERS
    + """
local meta_key = KEYS[1]
local expected_owner = ARGV[1] or ""
local ttl = tonumber(ARGV[2])

local t_meta = _key_type(meta_key)
if t_meta ~= "none" and t_meta ~= "string" then
    return -4
end

local raw = redis.call("GET", meta_key)
if not raw then
    return 0
end
if string.match(raw, "^%s*{") == nil then
    return -2
end
local ok, meta = pcall(cjson.decode, raw)
if not ok or type(meta) ~= "table" or meta[1] ~= nil then
    return -2
end
if type(meta["user_id"]) ~= "string" then
    return -2
end
local trimmed = _trim(meta["user_id"])
if trimmed == "" then
    return -2
end
if trimmed ~= expected_owner then
    return -7
end
if meta["user_id"] ~= trimmed then
    meta["user_id"] = trimmed
    local encoded = cjson.encode(meta)
    local current_ttl = redis.call("TTL", meta_key)
    if current_ttl >= 0 then
        redis.call("SET", meta_key, encoded, "KEEPTTL")
    else
        redis.call("SET", meta_key, encoded, "EX", ttl)
    end
end
return 1
"""
)

# ZSET 배치 커밋 시 동일 Lua 스크립트 안에서 메타 소유자를 재검증한 항목만 clean_zset에 반영하고 raw_zset에서 제거
_ATOMIC_COMMIT_USER_ZSET_BATCH_LUA = (
    _LUA_MIGRATION_HELPERS
    + """
local raw_zset = KEYS[1]
local clean_zset = KEYS[2]
local ttl = tonumber(ARGV[1])
local expected_owner = ARGV[2] or ""

local t_raw = _key_type(raw_zset)
if t_raw ~= "none" and t_raw ~= "zset" then
    return -4
end
local t_clean = _key_type(clean_zset)
if t_clean ~= "none" and t_clean ~= "zset" then
    return -4
end
if expected_owner == "" then
    return -7
end

local pair_count = (#ARGV - 2) / 2
for idx = 1, pair_count do
    local meta_key = KEYS[2 + idx]
    local raw_member = ARGV[2 + (idx - 1) * 2 + 1]
    local clean_member = ARGV[2 + (idx - 1) * 2 + 2]
    local tm = _key_type(meta_key)
    if tm ~= "none" and tm ~= "string" then
        return -4
    end
    local cur_raw_v = redis.call("ZSCORE", raw_zset, raw_member)
    if cur_raw_v ~= false and cur_raw_v ~= nil then
        local m_raw = redis.call("GET", meta_key)
        local m_code, _, m_owner = _parse_meta_checked(m_raw)
        if m_raw and m_code == 1 and m_owner ~= "" and m_owner == expected_owner then
            local cur_raw = tonumber(cur_raw_v) or 0
            if clean_member and clean_member ~= "" then
                local existing_raw = redis.call("ZSCORE", clean_zset, clean_member)
                local existing_score = (existing_raw ~= false and existing_raw ~= nil) and (tonumber(existing_raw) or 0) or 0
                local best_score = math.max(existing_score, cur_raw)
                redis.call("ZADD", clean_zset, best_score, clean_member)
            end
            if raw_zset ~= clean_zset or raw_member ~= clean_member then
                redis.call("ZREM", raw_zset, raw_member)
            end
        end
    end
end
if redis.call("EXISTS", clean_zset) == 1 then
    redis.call("EXPIRE", clean_zset, ttl)
end
return 1
"""
)

# 동일 ZSET 내 패딩 멤버 승격 시에도 메타 소유자를 원자적으로 재확인한 뒤 max 점수로 정규 멤버 병합
_ATOMIC_ZSET_PROMOTE_MAX_LUA = (
    _LUA_MIGRATION_HELPERS
    + """
local zset_key = KEYS[1]
local meta_key = KEYS[2]
local raw_member = ARGV[1]
local clean_member = ARGV[2]
local ttl = tonumber(ARGV[3])
local expected_owner = ARGV[4] or ""

local tz = _key_type(zset_key)
if tz ~= "none" and tz ~= "zset" then
    return -4
end
local tm = _key_type(meta_key)
if tm ~= "none" and tm ~= "string" then
    return -4
end

local raw_score_v = redis.call("ZSCORE", zset_key, raw_member)
if raw_score_v ~= false and raw_score_v ~= nil then
    local m_raw = redis.call("GET", meta_key)
    local m_code, _, m_owner = _parse_meta_checked(m_raw)
    if not m_raw or m_code ~= 1 or m_owner == "" or expected_owner == "" or m_owner ~= expected_owner then
        return 0
    end
    local raw_score = tonumber(raw_score_v) or 0
    local clean_score_v = redis.call("ZSCORE", zset_key, clean_member)
    local clean_score = (clean_score_v ~= false and clean_score_v ~= nil) and (tonumber(clean_score_v) or 0) or 0
    redis.call("ZADD", zset_key, math.max(raw_score, clean_score), clean_member)
    if raw_member ~= clean_member then
        redis.call("ZREM", zset_key, raw_member)
    end
    redis.call("EXPIRE", zset_key, ttl)
end
return 1
"""
)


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


def _parse_iso_epoch_utc(raw_iso: str) -> float:
    """ISO-8601 문자열을 UTC 기준 Unix epoch 초로 변환한다(naive 문자열은 UTC로 간주)."""
    dt = datetime.fromisoformat(raw_iso.strip().replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def _validate_meta_timestamps(meta: Dict[str, Any]) -> float:
    """세션 메타데이터의 타임스탬프 필드를 엄격히 검증하고 기준 epoch 점수를 반환한다.

    `last_active_ts`와 `last_active_at` 중 하나라도 잘못된 형식이거나 비숫자/bool/범위 초과이면
    조용히 0으로 대체하지 않고 ValueError를 발생시키며, 두 필드가 모두 있으면 더 최신 값을 사용한다.
    """
    ts_score: Optional[float] = None
    if "last_active_ts" in meta:
        raw_ts = meta["last_active_ts"]
        if (
            isinstance(raw_ts, bool)
            or not isinstance(raw_ts, (int, float))
            or not math.isfinite(float(raw_ts))
            or float(raw_ts) < _MIN_EPOCH_TS
            or float(raw_ts) > _MAX_EPOCH_TS
        ):
            raise ValueError("Invalid or corrupted session timestamp in Redis.")
        ts_score = float(raw_ts)

    iso_score: Optional[float] = None
    if "last_active_at" in meta:
        raw_at = meta["last_active_at"]
        if not isinstance(raw_at, str) or not raw_at.strip():
            raise ValueError("Invalid or corrupted session timestamp in Redis.")
        try:
            iso_score = _parse_iso_epoch_utc(raw_at)
        except ValueError as ts_err:
            raise ValueError(
                "Invalid or corrupted session timestamp in Redis."
            ) from ts_err
        if iso_score < _MIN_EPOCH_TS or iso_score > _MAX_EPOCH_TS:
            raise ValueError("Invalid or corrupted session timestamp in Redis.")

    if ts_score is not None and iso_score is not None:
        return max(ts_score, iso_score)
    if ts_score is not None:
        return ts_score
    return iso_score if iso_score is not None else 0.0


def _parse_msg_timestamp_epoch(raw_item: str) -> float:
    """히스토리 메시지 JSON에서 정렬용 UTC timestamp epoch를 추출한다 (실패 시 0.0)."""
    try:
        obj = json.loads(raw_item)
        if isinstance(obj, dict) and isinstance(obj.get("timestamp"), str):
            return _parse_iso_epoch_utc(obj["timestamp"])
    except (JSONDecodeError, ValueError, TypeError):
        return 0.0
    return 0.0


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
        if _normalize_id(session_id).startswith(_RESERVED_SESSION_ID_PREFIXES):
            raise ValueError("session_id uses a reserved storage prefix.")
        return f"{_HISTORY_PREFIX}{session_id}"

    def _dedup_key(self, session_id: str) -> str:
        if _normalize_id(session_id).startswith(_RESERVED_SESSION_ID_PREFIXES):
            raise ValueError("session_id uses a reserved storage prefix.")
        return f"{_HISTORY_DEDUP_PREFIX}{session_id}"

    def _session_meta_key(self, session_id: str) -> str:
        return f"{_SESSION_META_PREFIX}{session_id}"

    def _user_sessions_key(self, user_id: str) -> str:
        return f"{_USER_SESSIONS_PREFIX}{user_id}"

    def _feedback_key(self, session_id: str) -> str:
        return f"{_FEEDBACK_PREFIX}{session_id}"

    def _clear_gen_key(self, session_id: str) -> str:
        return f"{_SESSION_CLEAR_GEN_PREFIX}{session_id}"

    def _clear_compat_key(self, session_id: str) -> str:
        return f"{_SESSION_CLEAR_COMPAT_PREFIX}{session_id}"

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

    async def _append_list_records_batched(
        self,
        list_key: str,
        total_len: int,
        source_rank: int,
        records: List[Tuple[float, int, int, str]],
    ) -> str:
        """Redis 리스트를 배치 분할 조회해 단일 정렬 레코드 목록에 적재하고 내용 다이제스트를 반환한다."""
        if total_len == 0:
            return "0:"
        acc = str(total_len)
        for start in range(0, total_len, _MIGRATION_BATCH_SIZE):
            stop = min(total_len - 1, start + _MIGRATION_BATCH_SIZE - 1)
            chunk = await self._redis.lrange(list_key, start, stop)
            if not chunk:
                continue
            for offset, raw in enumerate(chunk):
                item = _decode_str(raw)
                acc = hashlib.sha1(f"{acc}\x00{item}".encode("utf-8")).hexdigest()
                records.append(
                    (
                        _parse_msg_timestamp_epoch(item),
                        source_rank,
                        start + offset,
                        item,
                    )
                )
        return acc

    async def _read_hash_with_digest(self, hash_key: str) -> Tuple[Dict[str, str], str]:
        """Redis 해시를 분할 스캔해 dict와 결정적 SHA-1 내용 다이제스트를 반환한다."""
        mapping: Dict[str, str] = {}
        if not await self._redis.exists(hash_key):
            return mapping, "0:"

        hscan_fn = getattr(self._redis, "hscan", None)
        if callable(hscan_fn):
            cursor: Any = 0
            while True:
                res = hscan_fn(hash_key, cursor, match="*", count=_MIGRATION_BATCH_SIZE)
                if inspect.isawaitable(res):
                    res = await res
                if not isinstance(res, tuple) or len(res) != 2:
                    break
                next_cursor, field_map = res
                if isinstance(field_map, dict):
                    for k, v in field_map.items():
                        mapping[_decode_str(k)] = _decode_str(v)
                if int(next_cursor) == 0:
                    break
                cursor = next_cursor
        else:
            raw_map = await self._redis.hgetall(hash_key)
            if isinstance(raw_map, dict):
                for k, v in raw_map.items():
                    mapping[_decode_str(k)] = _decode_str(v)

        if not mapping:
            return mapping, "0:"
        acc = str(len(mapping))
        for k, v in sorted(mapping.items()):
            acc = hashlib.sha1(f"{acc}\x00{k}\x00{v}".encode("utf-8")).hexdigest()
        return mapping, acc

    async def _migrate_session_history_batched(
        self,
        raw_sid: str,
        clean_sid: str,
        *,
        expected_migration_owner: str,
        raw_zset: str,
        clean_zset: str,
        expected_clear_token: str,
        had_clean_meta: bool,
        had_clean_hist: bool,
        had_clean_zset: bool,
        synthetic_clear_token: str,
        clean_meta_expiry_ms: int,
        clean_hist_expiry_ms: int,
        clean_zset_expiry_ms: int,
    ) -> int:
        """패딩된 레거시 히스토리를 원자 TTL 스테이징 + 전체 내용 다이제스트 CAS로 이관한다."""
        raw_hist = self._history_key(raw_sid)
        clean_hist = self._history_key(clean_sid)
        raw_dedup = self._dedup_key(raw_sid)
        clean_dedup = self._dedup_key(clean_sid)
        raw_meta = self._session_meta_key(raw_sid)
        clean_meta = self._session_meta_key(clean_sid)
        gen_key = self._clear_gen_key(clean_sid)

        dedup_contention = False
        for _ in range(_MIGRATION_MAX_RETRIES):
            raw_len = int(await self._redis.llen(raw_hist))
            if raw_len == 0:
                if await self._redis.exists(raw_dedup):
                    retry_dedup = False
                    for _batch in range(_MIGRATION_MAX_RETRIES):
                        dedup_res = int(
                            await self._redis.eval(
                                _ATOMIC_MIGRATE_EMPTY_HIST_DEDUP_LUA,
                                10,
                                raw_hist,
                                clean_hist,
                                raw_dedup,
                                clean_dedup,
                                raw_meta,
                                clean_meta,
                                raw_zset,
                                clean_zset,
                                gen_key,
                                self._clear_compat_key(clean_sid),
                                str(self.ttl),
                                expected_migration_owner,
                                expected_clear_token,
                                "1" if had_clean_meta else "0",
                                "1" if had_clean_hist else "0",
                                "1" if had_clean_zset else "0",
                                synthetic_clear_token,
                                raw_sid,
                                clean_sid,
                                str(_MIGRATION_BATCH_SIZE),
                                str(clean_meta_expiry_ms),
                                str(clean_hist_expiry_ms),
                                str(clean_zset_expiry_ms),
                            )
                        )
                        if dedup_res == 1:
                            continue
                        if dedup_res == 2:
                            break
                        if dedup_res == -8:
                            retry_dedup = True
                            break
                        if dedup_res in (-7, -9):
                            return dedup_res
                        _raise_for_lua_status(
                            dedup_res,
                            wrong_owner_message="History dedup conflict during migration.",
                        )
                    else:
                        retry_dedup = True
                    if retry_dedup:
                        dedup_contention = True
                        continue
                return 1

            clean_len = int(await self._redis.llen(clean_hist))
            records: List[Tuple[float, int, int, str]] = []
            raw_digest = await self._append_list_records_batched(
                raw_hist, raw_len, 0, records
            )
            clean_digest = await self._append_list_records_batched(
                clean_hist, clean_len, 1, records
            )
            records.sort(key=lambda e: (e[0], e[1], e[2]))

            seen_msg: set[str] = set()
            seen_turn: set[Tuple[str, str]] = set()
            temp_hist = f"{clean_hist}:migrating:{uuid.uuid4().hex}"
            chunk_buf: List[str] = []
            staged_any = False

            try:
                for _, _, _, item in records:
                    parsed = self._parse_message(item)
                    is_dup = False
                    mid = ""
                    tid = ""
                    role = ""
                    if isinstance(parsed, dict):
                        raw_mid = parsed.get("message_id")
                        raw_tid = parsed.get("turn_id")
                        raw_role = parsed.get("role")
                        mid = raw_mid if isinstance(raw_mid, str) and raw_mid else ""
                        tid = raw_tid if isinstance(raw_tid, str) and raw_tid else ""
                        role = (
                            raw_role if isinstance(raw_role, str) and raw_role else ""
                        )
                        if mid and mid in seen_msg:
                            is_dup = True
                        if tid and role and (role, tid) in seen_turn:
                            is_dup = True
                    if not is_dup:
                        if mid:
                            seen_msg.add(mid)
                        if tid and role:
                            seen_turn.add((role, tid))
                        chunk_buf.append(item)
                        if len(chunk_buf) >= _MIGRATION_BATCH_SIZE:
                            stage_res = int(
                                await self._redis.eval(
                                    _ATOMIC_STAGE_LIST_CHUNK_LUA,
                                    1,
                                    temp_hist,
                                    str(self.ttl),
                                    *chunk_buf,
                                )
                            )
                            _raise_for_lua_status(
                                stage_res,
                                wrong_owner_message="History staging conflict.",
                            )
                            staged_any = True
                            chunk_buf.clear()

                records.clear()
                if chunk_buf:
                    stage_res = int(
                        await self._redis.eval(
                            _ATOMIC_STAGE_LIST_CHUNK_LUA,
                            1,
                            temp_hist,
                            str(self.ttl),
                            *chunk_buf,
                        )
                    )
                    _raise_for_lua_status(
                        stage_res,
                        wrong_owner_message="History staging conflict.",
                    )
                    staged_any = True
                    chunk_buf.clear()

                commit_res = int(
                    await self._redis.eval(
                        _ATOMIC_COMMIT_MIGRATED_HISTORY_LUA,
                        11,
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
                        self._clear_compat_key(clean_sid),
                        raw_digest,
                        clean_digest,
                        str(self.ttl),
                        expected_migration_owner,
                        expected_clear_token,
                        raw_sid,
                        clean_sid,
                        "1" if staged_any else "0",
                        "1" if had_clean_meta else "0",
                        "1" if had_clean_hist else "0",
                        "1" if had_clean_zset else "0",
                        synthetic_clear_token,
                        str(clean_meta_expiry_ms),
                        str(clean_hist_expiry_ms),
                        str(clean_zset_expiry_ms),
                    )
                )
            except BaseException:
                with contextlib.suppress(Exception):
                    await self._redis.delete(temp_hist)
                raise

            if commit_res in (-7, -9):
                return commit_res
            if commit_res != -8:
                _raise_for_lua_status(
                    commit_res,
                    wrong_owner_message="History conflict during migration.",
                )
                return 1
        if dedup_contention:
            return -8
        raise RuntimeError(
            "Failed to migrate session history due to concurrent writes."
        )

    async def _migrate_session_feedback_batched(
        self,
        raw_sid: str,
        clean_sid: str,
        *,
        expected_migration_owner: str,
        raw_zset: str,
        clean_zset: str,
    ) -> int:
        """패딩된 피드백 해시를 임시 해시에 원자 TTL 스테이징한 뒤 소유권·다이제스트 CAS로 단일 교체한다."""
        raw_fb = self._feedback_key(raw_sid)
        clean_fb = self._feedback_key(clean_sid)
        raw_meta = self._session_meta_key(raw_sid)
        clean_meta = self._session_meta_key(clean_sid)

        for _ in range(_MIGRATION_MAX_RETRIES):
            raw_map, raw_digest = await self._read_hash_with_digest(raw_fb)
            if not raw_map:
                return 1
            clean_map, clean_digest = await self._read_hash_with_digest(clean_fb)

            merged_fb = dict(clean_map)
            for rf, rval in raw_map.items():
                cf = _normalize_id(rf)
                if not cf:
                    continue
                if cf not in merged_fb:
                    merged_fb[cf] = rval
                else:
                    if _parse_msg_timestamp_epoch(rval) > _parse_msg_timestamp_epoch(
                        merged_fb[cf]
                    ):
                        merged_fb[cf] = rval

            temp_fb = f"{clean_fb}:migrating:{uuid.uuid4().hex}"
            expect_temp = "1" if merged_fb else "0"
            try:
                items = list(merged_fb.items())
                for start in range(0, len(items), _MIGRATION_BATCH_SIZE):
                    chunk_pairs: List[str] = []
                    for fk, fv in items[start : start + _MIGRATION_BATCH_SIZE]:
                        chunk_pairs.extend([fk, fv])
                    stage_res = int(
                        await self._redis.eval(
                            _ATOMIC_STAGE_HASH_CHUNK_LUA,
                            1,
                            temp_fb,
                            str(self.ttl),
                            *chunk_pairs,
                        )
                    )
                    _raise_for_lua_status(
                        stage_res,
                        wrong_owner_message="Feedback staging conflict.",
                    )

                commit_res = int(
                    await self._redis.eval(
                        _ATOMIC_COMMIT_MIGRATED_FEEDBACK_LUA,
                        7,
                        raw_fb,
                        clean_fb,
                        temp_fb,
                        raw_meta,
                        clean_meta,
                        raw_zset,
                        clean_zset,
                        raw_digest,
                        clean_digest,
                        str(self.ttl),
                        expected_migration_owner,
                        raw_sid,
                        clean_sid,
                        expect_temp,
                        "1",
                    )
                )
            except BaseException:
                with contextlib.suppress(Exception):
                    await self._redis.delete(temp_fb)
                raise

            if commit_res == -7:
                return -7
            if commit_res != -8:
                _raise_for_lua_status(
                    commit_res,
                    wrong_owner_message="Feedback conflict during migration.",
                )
                return 1
        raise RuntimeError(
            "Failed to migrate session feedback due to concurrent writes."
        )

    async def _migrate_single_session_alias(
        self,
        raw_sid: str,
        clean_sid: str,
        *,
        expected_owner: str = "",
        raw_user_id: str = "",
    ) -> bool:
        """단일 패딩 세션 별칭의 소유자/무결성 검증 후 clear 마커·구버전 삭제·내용 CAS를 재확인하며 이관한다."""
        raw_hist = self._history_key(raw_sid)
        clean_hist = self._history_key(clean_sid)
        raw_dedup = self._dedup_key(raw_sid)
        clean_dedup = self._dedup_key(clean_sid)
        raw_meta = self._session_meta_key(raw_sid)
        clean_meta = self._session_meta_key(clean_sid)
        raw_fb = self._feedback_key(raw_sid)
        clean_fb = self._feedback_key(clean_sid)
        gen_key = self._clear_gen_key(clean_sid)

        effective_owner = expected_owner
        if not effective_owner:
            meta_vals = await self._redis.mget(raw_meta, clean_meta)
            for raw_m_val in meta_vals or ():
                if not raw_m_val:
                    continue
                try:
                    m_obj = json.loads(_decode_str(raw_m_val))
                    if isinstance(m_obj, dict):
                        uid_cand = _normalize_id(m_obj.get("user_id"))
                        if uid_cand:
                            effective_owner = uid_cand
                            break
                except (JSONDecodeError, TypeError, ValueError):
                    break

        zset_raw_uid = (
            raw_user_id
            if isinstance(raw_user_id, str) and _normalize_id(raw_user_id)
            else effective_owner
        )
        raw_zset = (
            self._user_sessions_key(zset_raw_uid)
            if zset_raw_uid
            else self._user_sessions_key("__none__")
        )
        clean_zset = (
            self._user_sessions_key(effective_owner)
            if effective_owner
            else self._user_sessions_key("__none__")
        )

        pre_raw = await self._redis.eval(
            _ATOMIC_MIGRATE_META_CHECK_LUA,
            11,
            raw_hist,
            clean_hist,
            raw_dedup,
            clean_dedup,
            raw_meta,
            clean_meta,
            raw_fb,
            clean_fb,
            raw_zset,
            clean_zset,
            gen_key,
            effective_owner,
            raw_sid,
            clean_sid,
        )
        if not isinstance(pre_raw, (list, tuple)):
            pre_res = int(pre_raw)
            if pre_res == 0:
                return True
            if pre_res == -7:
                logger.warning(
                    "Skipped legacy padded session migration due to owner mismatch or missing proof.",
                    extra={"session_id_hash": mask_pii_id(clean_sid)},
                )
                return False
            _raise_for_lua_status(
                pre_res,
                wrong_owner_message="Session owner mismatch during migration.",
            )
            return True

        expected_clear_token = _decode_str(pre_raw[1])
        had_clean_meta = _decode_str(pre_raw[2]) == "1"
        had_clean_hist = _decode_str(pre_raw[3]) == "1"
        had_clean_zset = _decode_str(pre_raw[4]) == "1"
        clean_meta_expiry_ms = int(_decode_str(pre_raw[5]))
        clean_hist_expiry_ms = int(_decode_str(pre_raw[6]))
        clean_zset_expiry_ms = int(_decode_str(pre_raw[7]))
        synthetic_clear_token = f"{_now_utc().timestamp()}:{uuid.uuid4().hex}"

        if expected_clear_token:
            # 이미 canonical clear 마커가 존재하면 이후 스캔에서도 stale 히스토리·메타를 복원하지 않음
            hist_status = -9
        else:
            hist_status = await self._migrate_session_history_batched(
                raw_sid,
                clean_sid,
                expected_migration_owner=effective_owner,
                raw_zset=raw_zset,
                clean_zset=clean_zset,
                expected_clear_token=expected_clear_token,
                had_clean_meta=had_clean_meta,
                had_clean_hist=had_clean_hist,
                had_clean_zset=had_clean_zset,
                synthetic_clear_token=synthetic_clear_token,
                clean_meta_expiry_ms=clean_meta_expiry_ms,
                clean_hist_expiry_ms=clean_hist_expiry_ms,
                clean_zset_expiry_ms=clean_zset_expiry_ms,
            )
            if hist_status == -7:
                return False
            if hist_status == -8:
                # A legacy writer is still updating the source set; keep the alias intact for a later retry.
                return False
            if hist_status == 1 and await self._redis.exists(clean_hist):
                had_clean_hist = True

        # clear_history 경합/완료 여부와 무관하게 레거시 피드백은 소유권 검증 하에 유실 없이 병합
        fb_status = await self._migrate_session_feedback_batched(
            raw_sid,
            clean_sid,
            expected_migration_owner=effective_owner,
            raw_zset=raw_zset,
            clean_zset=clean_zset,
        )
        if fb_status == -7:
            return False

        fin_res = int(
            await self._redis.eval(
                _ATOMIC_FINALIZE_LEGACY_META_LUA,
                9,
                raw_meta,
                clean_meta,
                raw_zset,
                clean_zset,
                gen_key,
                raw_hist,
                raw_dedup,
                clean_hist,
                self._clear_compat_key(clean_sid),
                clean_sid,
                str(self.ttl),
                effective_owner,
                expected_clear_token,
                raw_sid,
                "1" if had_clean_meta else "0",
                "1" if had_clean_hist else "0",
                "1" if had_clean_zset else "0",
                synthetic_clear_token,
                "1" if (bool(expected_clear_token) or hist_status == -9) else "0",
                str(clean_meta_expiry_ms),
                str(clean_hist_expiry_ms),
                str(clean_zset_expiry_ms),
            )
        )
        if fin_res == -7:
            return False
        if fin_res == -9:
            return True
        _raise_for_lua_status(
            fin_res,
            wrong_owner_message="Session owner mismatch during migration.",
        )
        return True

    async def _migrate_user_zset_alias(self, raw_uid: str, clean_uid: str) -> None:
        """패딩된 사용자 ZSET을 배치 단위로 이관하며, 커밋 Lua 내에서 소유자 일치 검증을 통과한 항목만 반영한다."""
        raw_zset = self._user_sessions_key(raw_uid)
        clean_zset = self._user_sessions_key(clean_uid)
        if not await self._redis.exists(raw_zset):
            return

        zscan_fn = getattr(self._redis, "zscan", None)
        collected_members: List[str] = []
        if callable(zscan_fn):
            cursor: Any = 0
            while True:
                res = zscan_fn(raw_zset, cursor, match="*", count=_MIGRATION_BATCH_SIZE)
                if inspect.isawaitable(res):
                    res = await res
                if not isinstance(res, tuple) or len(res) != 2:
                    break
                next_cursor, pairs = res
                for raw_m, _ in pairs or ():
                    collected_members.append(_decode_str(raw_m))
                if int(next_cursor) == 0:
                    break
                cursor = next_cursor
        else:
            raw_members = await self._redis.zrevrange(raw_zset, 0, -1)
            for m in raw_members or ():
                collected_members.append(_decode_str(m))

        unique_members = list(dict.fromkeys(collected_members))
        for start in range(0, len(unique_members), _MIGRATION_BATCH_SIZE):
            chunk = unique_members[start : start + _MIGRATION_BATCH_SIZE]
            flat_args: List[str] = []
            meta_keys: List[str] = []
            for raw_m in chunk:
                clean_m = _normalize_id(raw_m)
                if not clean_m:
                    continue
                if raw_m != clean_m:
                    migrated = await self._migrate_single_session_alias(
                        raw_m,
                        clean_m,
                        expected_owner=clean_uid,
                        raw_user_id=raw_uid,
                    )
                    if not migrated:
                        continue
                else:
                    norm_res = int(
                        await self._redis.eval(
                            _ATOMIC_NORMALIZE_META_OWNER_LUA,
                            1,
                            self._session_meta_key(clean_m),
                            clean_uid,
                            str(self.ttl),
                        )
                    )
                    if norm_res == 0:
                        continue
                    if norm_res == -7:
                        logger.warning(
                            "Skipped canonical ZSET member migration due to owner mismatch.",
                            extra={
                                "user_id_hash": mask_pii_id(clean_uid),
                                "session_id_hash": mask_pii_id(clean_m),
                            },
                        )
                        continue
                    _raise_for_lua_status(
                        norm_res,
                        wrong_owner_message="User index mismatch during migration.",
                    )
                meta_keys.append(self._session_meta_key(clean_m))
                flat_args.extend([raw_m, clean_m])
            if flat_args:
                commit_z = int(
                    await self._redis.eval(
                        _ATOMIC_COMMIT_USER_ZSET_BATCH_LUA,
                        2 + len(meta_keys),
                        raw_zset,
                        clean_zset,
                        *meta_keys,
                        str(self.ttl),
                        clean_uid,
                        *flat_args,
                    )
                )
                _raise_for_lua_status(
                    commit_z,
                    wrong_owner_message="User index mismatch during migration.",
                )

    async def _migrate_legacy_padded_ids(
        self,
        raw_session_id: Optional[str],
        raw_user_id: Optional[str],
    ) -> bool:
        """호출자 입력이 공백 패딩된 레거시 ID인 경우에만 O(1) 대상 이관을 수행한다 (SCAN 없음)."""
        clean_sid = _normalize_id(raw_session_id)
        clean_uid = _normalize_id(raw_user_id)
        if not clean_sid and not clean_uid:
            return True

        if (
            isinstance(raw_session_id, str)
            and clean_sid
            and raw_session_id != clean_sid
        ):
            migrated = await self._migrate_single_session_alias(
                raw_session_id,
                clean_sid,
                expected_owner=clean_uid,
                raw_user_id=raw_user_id if isinstance(raw_user_id, str) else "",
            )
            if not migrated:
                return False

        if isinstance(raw_user_id, str) and clean_uid and raw_user_id != clean_uid:
            await self._migrate_user_zset_alias(raw_user_id, clean_uid)
        return True

    async def _require_legacy_migrated(
        self,
        raw_session_id: Optional[str],
        raw_user_id: Optional[str],
    ) -> None:
        """레거시 별칭 이관 중 소유권 충돌이나 미증명 비소유 데이터가 감지되면 fail-closed 예외를 발생시킨다."""
        if not await self._migrate_legacy_padded_ids(raw_session_id, raw_user_id):
            raise ValueError("Session owner mismatch during migration.")

    async def migrate_legacy_padded_aliases(self) -> int:
        """오프라인/예약 작업 전용: Redis 전체 키스페이스를 cursor=0까지 SCAN하여 패딩된 레거시 별칭을 일괄 이관한다."""
        await self._ensure_connected("migrate_legacy_padded_aliases")
        scan_fn = getattr(self._redis, "scan", None)
        if not callable(scan_fn):
            return 0

        session_prefixes = (
            _HISTORY_DEDUP_PREFIX,
            _HISTORY_PREFIX,
            _SESSION_META_PREFIX,
            _FEEDBACK_PREFIX,
        )
        session_aliases: Dict[str, str] = {}
        user_aliases: Dict[str, str] = {}
        clear_marker_keys: Dict[str, str] = {}
        type_fn = getattr(self._redis, "type", None)
        cursor: Any = 0
        while True:
            res = scan_fn(cursor, match="chat:*", count=_LEGACY_SCAN_COUNT)
            if inspect.isawaitable(res):
                res = await res
            if not isinstance(res, tuple) or len(res) != 2:
                break
            next_cursor, keys = res
            for raw_key in keys or ():
                key_str = _decode_str(raw_key)
                if _STAGING_KEY_RE.match(key_str):
                    continue
                if key_str.startswith(_SESSION_CLEAR_GEN_PREFIX):
                    clean_sid = _normalize_id(key_str[len(_SESSION_CLEAR_GEN_PREFIX) :])
                    if clean_sid:
                        clear_marker_keys[clean_sid] = key_str
                    continue
                if key_str.startswith(_HISTORY_DEDUP_PREFIX):
                    key_type = ""
                    if callable(type_fn):
                        t_raw = type_fn(key_str)
                        if inspect.isawaitable(t_raw):
                            t_raw = await t_raw
                        key_type = _decode_str(t_raw)
                    # dedup:으로 시작하는 세션 ID의 list 키와 실제 dedup set 키를 타입으로 정확히 구분
                    resolved_prefix = (
                        _HISTORY_PREFIX if key_type == "list" else _HISTORY_DEDUP_PREFIX
                    )
                    suffix = key_str[len(resolved_prefix) :]
                    clean_suffix = _normalize_id(suffix)
                    if clean_suffix and suffix != clean_suffix:
                        session_aliases.setdefault(suffix, clean_suffix)
                    continue
                matched_session = False
                for prefix in session_prefixes:
                    if key_str.startswith(prefix):
                        suffix = key_str[len(prefix) :]
                        clean_suffix = _normalize_id(suffix)
                        if clean_suffix and suffix != clean_suffix:
                            session_aliases.setdefault(suffix, clean_suffix)
                        matched_session = True
                        break
                if not matched_session and key_str.startswith(_USER_SESSIONS_PREFIX):
                    suffix = key_str[len(_USER_SESSIONS_PREFIX) :]
                    clean_suffix = _normalize_id(suffix)
                    if clean_suffix and suffix != clean_suffix:
                        user_aliases.setdefault(suffix, clean_suffix)
            if int(next_cursor) == 0:
                break
            cursor = next_cursor

        migrated_count = 0
        for raw_sid, clean_sid in session_aliases.items():
            try:
                if await self._migrate_single_session_alias(raw_sid, clean_sid):
                    migrated_count += 1
            except (ValueError, TypeError, KeyError, RuntimeError) as e:
                log_agent_error(
                    logger,
                    "Skipped corrupt or conflicting legacy session alias during batch scan.",
                    e,
                    extra_metadata=build_meta(
                        {"session_id_hash": mask_pii_id(clean_sid)}
                    ),
                    level="warning",
                )
        # SCAN is weakly consistent and older writers may still create aliases;
        # retain tombstones persistently so missed aliases cannot be restored.
        for clean_sid, marker_key in clear_marker_keys.items():
            try:
                marker_value = _decode_str(await self._redis.get(marker_key) or "")
                if marker_value and not re.fullmatch(r"-?\d+", marker_value):
                    normalized = int(
                        await self._redis.eval(
                            _ATOMIC_NORMALIZE_CLEAR_MARKER_LUA,
                            2,
                            marker_key,
                            self._clear_compat_key(clean_sid),
                            marker_value,
                        )
                    )
                    if normalized == -4:
                        raise TypeError("Clear marker has an unexpected Redis type.")
                # SCAN is weakly consistent while older writers remain active;
                # keep tombstones persistent so a missed alias cannot be restored.
                await self._redis.persist(marker_key)
                await self._redis.persist(self._clear_compat_key(clean_sid))
            except (redis.exceptions.RedisError, OSError, TypeError, ValueError):
                logger.warning(
                    "Could not normalize or retain a clear marker.",
                    extra={"session_id_hash": mask_pii_id(clean_sid)},
                )

        for raw_uid, clean_uid in user_aliases.items():
            try:
                await self._migrate_user_zset_alias(raw_uid, clean_uid)
                migrated_count += 1
            except (ValueError, TypeError, KeyError, RuntimeError) as e:
                log_agent_error(
                    logger,
                    "Skipped corrupt or conflicting legacy user ZSET alias during batch scan.",
                    e,
                    extra_metadata=build_meta({"user_id_hash": mask_pii_id(clean_uid)}),
                    level="warning",
                )
        return migrated_count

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

        Lua 내부에서 최신 메타데이터(예: 동시 rename된 name, 최신 소유자) 및 최신 ZSET 점수를 보존한 채 병합하며,
        ZSET 키 소유자 불일치 시 최신 소유자로 재시도하고 손상 메타데이터·타임스탬프는 거부합니다.
        """
        clean_session_id = _normalize_id(session_id)
        if not clean_session_id:
            raise ValueError("session_id is required.")

        await self._require_legacy_migrated(session_id, user_id)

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
                _validate_meta_timestamps(existing)

            user_sessions_key = (
                self._user_sessions_key(expected_owner)
                if expected_owner
                else self._user_sessions_key("__none__")
            )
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
                )
            )
            _raise_for_lua_status(
                res,
                wrong_owner_message="Session owner mismatch during touch.",
            )
            if res != -1:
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
            await self._require_legacy_migrated(session_id, user_id)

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
            await self._require_legacy_migrated(None, user_id)

            user_sessions_key = self._user_sessions_key(clean_user_id)
            # str() 캐스팅: decode_responses 설정 변경에 방어적으로 str 보장
            raw_ids = await self._redis.zrevrange(user_sessions_key, 0, -1)
            if not raw_ids:
                return []

            migrated_any_member = False
            for r in raw_ids:
                raw_sid = _decode_str(r)
                clean_sid = _normalize_id(raw_sid)
                if clean_sid and raw_sid != clean_sid:
                    migrated_ok = await self._migrate_single_session_alias(
                        raw_sid, clean_sid, expected_owner=clean_user_id
                    )
                    if migrated_ok:
                        migrated_any_member = True
                        await self._redis.eval(
                            _ATOMIC_ZSET_PROMOTE_MAX_LUA,
                            2,
                            user_sessions_key,
                            self._session_meta_key(clean_sid),
                            raw_sid,
                            clean_sid,
                            str(self.ttl),
                            clean_user_id,
                        )
            if migrated_any_member:
                raw_ids = await self._redis.zrevrange(user_sessions_key, 0, -1)

            sids: List[str] = []
            seen_sids: set[str] = set()
            for r in raw_ids:
                clean_sid = _normalize_id(_decode_str(r))
                if clean_sid and clean_sid not in seen_sids:
                    seen_sids.add(clean_sid)
                    sids.append(clean_sid)
            if not sids:
                return []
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
            if not await self._migrate_legacy_padded_ids(session_id, None):
                return False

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
            await self._require_legacy_migrated(session_id, user_id)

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
            existing_meta = await self._get_session_meta(clean_session_id)
            if isinstance(existing_meta, dict):
                _validate_meta_timestamps(existing_meta)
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
                )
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
            await self._require_legacy_migrated(session_id, None)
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
                {"session_id_hash": mask_pii_id(clean_session_id)},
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
            await self._require_legacy_migrated(session_id, None)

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
        """세션 소유권을 원자적으로 검증하거나 신규·비소유 레거시 세션의 소유권을 fail-closed로 선점합니다."""
        clean_session_id = _normalize_id(session_id)
        clean_user_id = _normalize_id(user_id)
        if not clean_session_id or not clean_user_id:
            return False
        await self._ensure_connected("verify_session_owner")
        if not await self._migrate_legacy_padded_ids(session_id, user_id):
            return False
        now = _now_utc()
        now_iso = now.isoformat()
        initial_meta = {
            "session_id": clean_session_id,
            "user_id": clean_user_id,
            "created_at": now_iso,
            "last_active_at": now_iso,
            "last_active_ts": now.timestamp(),
            "ephemeral_claim": True,
        }
        claimed_raw = int(
            await self._redis.eval(
                _ATOMIC_CLAIM_SESSION_OWNER_LUA,
                3,
                self._session_meta_key(clean_session_id),
                self._user_sessions_key(clean_user_id),
                self._history_key(clean_session_id),
                clean_user_id,
                json.dumps(initial_meta, ensure_ascii=False),
                str(self.ttl),
                clean_session_id,
                str(now.timestamp()),
                now_iso,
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
        if not await self._migrate_legacy_padded_ids(session_id, user_id):
            return False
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
        await self._require_legacy_migrated(session_id, None)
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
            await self._require_legacy_migrated(session_id, user_id)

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
                    7,
                    self._history_key(clean_session_id),
                    self._dedup_key(clean_session_id),
                    self._session_meta_key(clean_session_id),
                    explicit_zset_key,
                    meta_zset_key,
                    self._clear_gen_key(clean_session_id),
                    self._clear_compat_key(clean_session_id),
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
        clean_session_id = _normalize_id(session_id)
        clean_message_id = _normalize_id(message_id)
        if not clean_session_id or not clean_message_id or not rating:
            raise ValueError(
                "session_id, message_id, rating are required for feedback."
            )

        try:
            await self._ensure_connected("save_feedback")
            await self._require_legacy_migrated(session_id, None)
            key = self._feedback_key(clean_session_id)
            meta = {
                "rating": rating,
                "text": feedback_text,
                "timestamp": _now_utc().isoformat(),
            }
            await self._redis.hset(
                key, clean_message_id, json.dumps(meta, ensure_ascii=False)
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
                    "session_id_hash": mask_pii_id(clean_session_id),
                    "message_id_hash": mask_pii_id(clean_message_id),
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
        clean_session_id = _normalize_id(session_id)
        if not clean_session_id:
            raise ValueError("session_id is required to get session feedback.")

        try:
            await self._ensure_connected("get_session_feedback")
            await self._require_legacy_migrated(session_id, None)
            key = self._feedback_key(clean_session_id)
            feedback_hash = await self._redis.hgetall(key)

            def _parse_timestamp(ts: Any) -> float:
                if isinstance(ts, (int, float)) and not isinstance(ts, bool):
                    return float(ts)
                if isinstance(ts, str):
                    ts_str = ts.strip()
                    try:
                        # ISO 8601 parsing fallback (UTC)
                        return _parse_iso_epoch_utc(ts_str)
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
                {"session_id_hash": mask_pii_id(clean_session_id)},
                e,
            )


def get_chat_history_service() -> ChatHistoryService:
    return ChatHistoryService()
