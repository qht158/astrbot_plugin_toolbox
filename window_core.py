# -*- coding: utf-8 -*-
"""自动无感开新窗核心判定、历史清洗与只读数据库观测（纯标准库）。"""

from __future__ import annotations

import json
import os
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

try:
    from .core import parse_umo_list
except ImportError:  # pragma: no cover - 顶层直接导入兼容
    from core import parse_umo_list  # type: ignore[no-redef]

# AstrBot v4 事件日志中真正代表「一条对话消息」的事件类型
MESSAGE_EVENT_TYPE = "message.appended"

DEFAULT_WINDOW_CONFIG: dict[str, Any] = {
    "enabled": True,
    "scope_mode": "inherit",
    "whitelist_umos": "",
    "max_events": 600,
    "max_size_mb": 4.0,
    "max_age_days": 7.0,
    "min_idle_minutes": 30.0,
    "enable_hard_limit": True,
    "hard_multiplier": 2.0,
    "carry_recent_turns": 4,
    "max_chars_per_carried_msg": 1200,
    "notify_user": False,
    "debug_log": False,
    "allow_empty_rollover": False,
    # v2.2.0：换窗摘要继承（默认关闭，升级后零行为变化）
    "summary_enabled": False,
    "summary_provider_id": "",
    "summary_max_chars": 300,
}


@dataclass
class ConversationStats:
    """单个会话窗口的统计快照。"""

    conversation_id: str
    event_count: int
    total_bytes: int
    age_days: float
    idle_minutes: float
    persona_id: str | None = None
    umo: str = ""
    platform_id: str | None = None


def _as_float(value: Any, default: float = 0.0) -> float:
    try:
        if value is None or isinstance(value, bool):
            return default
        return float(value)
    except (TypeError, ValueError):
        return default


def _as_int(value: Any, default: int = 0) -> int:
    try:
        if value is None or isinstance(value, bool):
            return default
        return int(value)
    except (TypeError, ValueError):
        return default


def parse_utc(value: Any) -> datetime | None:
    """把数据库中的 UTC 时间（字符串或时间戳）统一解析为带时区的 UTC datetime。"""
    if value is None:
        return None
    if isinstance(value, datetime):
        return (
            value.replace(tzinfo=timezone.utc)
            if value.tzinfo is None
            else value.astimezone(timezone.utc)
        )
    if isinstance(value, (int, float)):
        try:
            return datetime.fromtimestamp(value, tz=timezone.utc)
        except (OSError, OverflowError, ValueError):
            return None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        if text.isdigit():
            try:
                return datetime.fromtimestamp(int(text), tz=timezone.utc)
            except (OSError, OverflowError, ValueError):
                return None
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(text)
        except ValueError:
            return None
        return (
            dt.replace(tzinfo=timezone.utc)
            if dt.tzinfo is None
            else dt.astimezone(timezone.utc)
        )
    return None


def resolve_window_config(root_cfg: dict[str, Any] | None) -> dict[str, Any]:
    """从插件根配置中提取并补全自动开新窗子配置。"""
    merged = dict(DEFAULT_WINDOW_CONFIG)
    if isinstance(root_cfg, dict):
        sub = root_cfg.get("auto_new_window")
        if isinstance(sub, dict):
            for key, val in sub.items():
                if val is not None:
                    merged[key] = val
    return merged


def evaluate_rollover(stats: ConversationStats, cfg: dict[str, Any]) -> tuple[bool, str]:
    """按硬上限优先、软阈值等待空闲的规则判断是否切换新窗口。"""
    if not cfg or not cfg.get("enabled", True):
        return False, ""

    max_events = _as_int(cfg.get("max_events", 600))
    max_size_mb = _as_float(cfg.get("max_size_mb", 4.0))
    max_age_days = _as_float(cfg.get("max_age_days", 7.0))
    min_idle_minutes = max(_as_float(cfg.get("min_idle_minutes", 30.0)), 0.0)
    hard_multiplier = max(_as_float(cfg.get("hard_multiplier", 2.0), 2.0), 1.1)

    if cfg.get("enable_hard_limit", True):
        if max_events > 0 and stats.event_count >= int(max_events * hard_multiplier):
            return True, "hard_max_events"
        if max_size_mb > 0 and stats.total_bytes >= int(
            max_size_mb * 1024 * 1024 * hard_multiplier
        ):
            return True, "hard_max_size"

    reasons: list[str] = []
    if max_events > 0 and stats.event_count >= max_events:
        reasons.append("max_events")
    if max_size_mb > 0 and stats.total_bytes >= int(max_size_mb * 1024 * 1024):
        reasons.append("max_size_mb")
    if max_age_days > 0 and stats.age_days >= max_age_days:
        reasons.append("max_age_days")

    if not reasons:
        return False, ""
    if stats.idle_minutes >= min_idle_minutes:
        return True, ",".join(reasons)
    return False, "waiting_idle:" + ",".join(reasons)


def _extract_text_content(content: Any) -> str:
    """仅保留可见文本，剔除思考、图片、工具调用等非文本块。"""
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""

    parts: list[str] = []
    for block in content:
        if isinstance(block, str):
            parts.append(block)
        elif isinstance(block, dict) and block.get("type") == "text":
            text = block.get("text")
            if isinstance(text, str):
                parts.append(text)
    return "".join(parts)


def collect_clean_messages(history_messages: list[Any]) -> list[dict[str, str]]:
    """清洗出严格 user/assistant 交替的完整对话序列（不裁剪轮数、不截断长度）。"""
    if not isinstance(history_messages, list):
        return []

    cleaned: list[dict[str, str]] = []
    for item in history_messages:
        if not isinstance(item, dict):
            continue
        msg = item.get("message") if isinstance(item.get("message"), dict) else item
        role = msg.get("role")
        if role not in ("user", "assistant"):
            continue
        if msg.get("tool_calls"):
            continue
        text = _extract_text_content(msg.get("content"))
        if not text or not text.strip():
            continue
        if cleaned and cleaned[-1]["role"] == role:
            cleaned[-1]["content"] += "\n" + text
        else:
            cleaned.append({"role": role, "content": text})

    while cleaned and cleaned[0]["role"] != "user":
        cleaned.pop(0)
    while cleaned and cleaned[-1]["role"] != "assistant":
        cleaned.pop()
    return cleaned


def extract_clean_recent_turns(
    history_messages: list[Any],
    carry_turns: int = 4,
    max_chars_per_msg: int = 1200,
) -> list[dict[str, str]]:
    """提取严格 user/assistant 交替的最近 N 轮干净对话。"""
    if not isinstance(history_messages, list) or carry_turns <= 0:
        return []

    cleaned = collect_clean_messages(history_messages)
    if not cleaned:
        return []

    selected = [dict(msg) for msg in cleaned[-(carry_turns * 2) :]]
    while selected and selected[0]["role"] != "user":
        selected.pop(0)
    if max_chars_per_msg > 0:
        suffix = "...[已截断]"
        for msg in selected:
            if len(msg["content"]) > max_chars_per_msg:
                cut = max(max_chars_per_msg - len(suffix), 0)
                msg["content"] = msg["content"][:cut] + suffix
    return selected


def extract_dropped_history_text(
    history_messages: list[Any],
    carried_count: int = 0,
    max_chars: int = 4000,
) -> str:
    """抽取换窗时将被丢弃的早期对话纯文本（排除已携带的最近 ``carried_count`` 条）。

    供「换窗摘要继承」使用：只取可见文本，不含工具调用；超长时保留更靠近当前的部分。
    """
    cleaned = collect_clean_messages(history_messages)
    count = max(0, int(carried_count))
    if count:
        dropped = cleaned[:-count] if count < len(cleaned) else []
    else:
        dropped = list(cleaned)
    if not dropped:
        return ""

    labels = {"user": "用户", "assistant": "助手"}
    lines = [
        f"{labels.get(msg['role'], msg['role'])}：{msg['content']}" for msg in dropped
    ]
    text = "\n".join(lines).strip()
    if max_chars > 0 and len(text) > max_chars:
        text = text[-max_chars:]
    return text


def should_handle_window_session(
    umo: str,
    is_private: bool,
    window_cfg: dict[str, Any],
    root_cfg: dict[str, Any] | None = None,
) -> bool:
    """判断会话是否启用自动开新窗；支持 inherit 继承工具箱生效范围。"""
    if not umo or not isinstance(umo, str):
        return False
    cfg = window_cfg or {}
    mode = cfg.get("scope_mode", "inherit")
    effective_whitelist = cfg.get("whitelist_umos", "")
    if mode == "inherit":
        parent = root_cfg or {}
        mode = parent.get("scope_mode", "all")
        effective_whitelist = parent.get("whitelist_umos", "")

    if mode == "all":
        return True
    if mode == "private_only":
        return bool(is_private)
    if mode == "whitelist":
        whitelist = set(parse_umo_list(effective_whitelist))
        return umo in whitelist
    return False


def resolve_db_path(conversation_manager: Any) -> str:
    """优先从 conversation_manager.db 解析 SQLite 路径，回退到 data/data_v4.db。"""
    db_obj = getattr(conversation_manager, "db", None)
    candidates: list[Any] = []
    if db_obj is not None:
        candidates.extend(
            [
                getattr(db_obj, "db_path", None),
                getattr(db_obj, "database", None),
                getattr(db_obj, "db_file", None),
            ]
        )
        engine = getattr(db_obj, "engine", None)
        url = getattr(engine, "url", None) if engine is not None else None
        if url is not None:
            candidates.append(getattr(url, "database", None))

    for candidate in candidates:
        if isinstance(candidate, (str, os.PathLike)) and str(candidate).strip():
            path = str(candidate)
            if path != ":memory:" and os.path.exists(path):
                return path

    try:
        from astrbot.core.utils.astrbot_path import get_astrbot_data_path

        fallback = Path(get_astrbot_data_path()) / "data_v4.db"
        if fallback.exists():
            return str(fallback)
    except Exception:
        pass
    return os.path.join("data", "data_v4.db")


def _detect_umo_column(conn: sqlite3.Connection) -> str | None:
    """自动识别 conversations_v3 中的会话标识列名（AstrBot v4 为 umo，兼容 user_id）。"""
    cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(conversations_v3)").fetchall()}
    if "umo" in cols:
        return "umo"
    if "user_id" in cols:
        return "user_id"
    return None


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    try:
        row = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type IN ('table', 'view') AND name = ?",
            (name,),
        ).fetchone()
    except sqlite3.Error:
        return False
    return row is not None


def _column_exists(conn: sqlite3.Connection, table: str, column: str) -> bool:
    try:
        cols = {str(r[1]) for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    except sqlite3.Error:
        return False
    return column in cols


def _event_type_clause(conn: sqlite3.Connection, alias: str = "") -> str:
    """只统计真实消息事件（message.appended）。

    AstrBot v4 的 conversation_events 是事件日志，一轮对话至少写入 turn.started /
    message.appended / turn.finished 四行，上下文压缩还会写入整段快照的 context.rebased。
    把它们全部计入「事件数/体积」会让阈值提前触发，因此这里按 type 过滤；
    旧库没有 type 列时保持原有全量口径，避免升级后统计突变。
    """
    prefix = f"{alias}." if alias else ""
    if _column_exists(conn, "conversation_events", "type"):
        return f" AND {prefix}type = '{MESSAGE_EVENT_TYPE}'"
    return ""


def _json_scalar(value: Any) -> str:
    """从 preferences.value（JSON 文本或已解码对象）里取出标量字符串。"""
    if isinstance(value, dict):
        return str(value.get("conversation_id") or "")
    if isinstance(value, (int, float)):
        return str(value)
    text = str(value or "").strip()
    if not text:
        return ""
    try:
        data = json.loads(text)
    except (TypeError, ValueError):
        return text
    if isinstance(data, str):
        return data
    if isinstance(data, dict):
        return str(data.get("conversation_id") or "")
    return text


def _read_selected_conversations(conn: sqlite3.Connection) -> dict[str, str]:
    """读取会话当前真实选中的窗口（preferences: scope='umo', key='sel_conv_id'）。"""
    if not _table_exists(conn, "preferences"):
        return {}
    try:
        rows = conn.execute(
            "SELECT scope_id, value FROM preferences "
            "WHERE scope = 'umo' AND key = 'sel_conv_id'"
        ).fetchall()
    except sqlite3.Error:
        return {}
    out: dict[str, str] = {}
    for scope_id, value in rows:
        cid = _json_scalar(value)
        if scope_id and cid:
            out[str(scope_id)] = cid
    return out


def _read_subagent_conversations(conn: sqlite3.Connection) -> set[tuple[str, str]]:
    """读取注册给子代理的会话（框架用 main_conversation_filter 排除的那批）。"""
    if not _table_exists(conn, "preferences"):
        return set()
    try:
        rows = conn.execute(
            "SELECT scope_id, value FROM preferences WHERE scope = 'subagent_session'"
        ).fetchall()
    except sqlite3.Error:
        return set()
    out: set[tuple[str, str]] = set()
    for scope_id, value in rows:
        cid = _json_scalar(value)
        if scope_id and cid:
            out.add((str(scope_id), cid))
    return out


def query_conversation_stats_sync(
    db_path: str, cid: str, min_events_for_bytes: int = 0
) -> tuple[ConversationStats | None, str | None]:
    """以只读 URI 查询单个会话元数据与事件统计，返回 (stats, platform_id)。

    v2.1.0 改动：
    - 只统计真实消息事件（``message.appended``），不再把 turn.started / turn.finished /
      context.rebased 计入事件数与体积；
    - 先做廉价的 COUNT，只有事件数达到 ``min_events_for_bytes`` 才去扫 payload 求体积；
    - 任何 ``sqlite3.Error``（锁库、缺列、表不存在）都安全降级为 ``(None, None)``，
      不再向调用方抛异常。
    """
    if not db_path or not os.path.exists(db_path):
        return None, None
    uri = Path(db_path).resolve().as_uri() + "?mode=ro"
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=2)
    except sqlite3.Error:
        return None, None
    try:
        umo_col = _detect_umo_column(conn)
        umo_expr = umo_col if umo_col else "''"
        row = conn.execute(
            f"SELECT id, created_at, updated_at, persona_id, platform_id, {umo_expr} "
            "FROM conversations_v3 WHERE conversation_id = ?",
            (cid,),
        ).fetchone()
        if not row:
            return None, None
        ref_id, created_raw, updated_raw, persona_id, platform_id, umo_val = row
        type_clause = _event_type_clause(conn)
        event_count = int(
            conn.execute(
                "SELECT COUNT(*) FROM conversation_events "
                f"WHERE conversation_ref = ?{type_clause}",
                (ref_id,),
            ).fetchone()[0]
            or 0
        )
        total_bytes = 0
        if min_events_for_bytes <= 0 or event_count >= int(min_events_for_bytes):
            total_bytes = int(
                conn.execute(
                    "SELECT COALESCE(SUM(LENGTH(CAST(payload AS BLOB))), 0) "
                    f"FROM conversation_events WHERE conversation_ref = ?{type_clause}",
                    (ref_id,),
                ).fetchone()[0]
                or 0
            )

        now = datetime.now(timezone.utc)
        created_at = parse_utc(created_raw)
        updated_at = parse_utc(updated_raw)
        age_days = (
            max((now - created_at).total_seconds(), 0.0) / 86400.0
            if created_at is not None
            else 0.0
        )
        idle_minutes = (
            max((now - updated_at).total_seconds(), 0.0) / 60.0
            if updated_at is not None
            else 0.0
        )
        return (
            ConversationStats(
                conversation_id=cid,
                event_count=event_count,
                total_bytes=total_bytes,
                age_days=age_days,
                idle_minutes=idle_minutes,
                persona_id=persona_id or None,
                umo=str(umo_val or ""),
                platform_id=platform_id or None,
            ),
            platform_id or None,
        )
    except sqlite3.Error:
        return None, None
    finally:
        conn.close()


def list_recent_conversations_sync(
    db_path: str, limit: int = 25, min_events_for_bytes: int = 0
) -> list[ConversationStats]:
    """只读查询每个会话当前窗口的统计，供可视化面板展示。

    v2.1.0 改动：
    - 「当前窗口」优先读 ``preferences(scope='umo', key='sel_conv_id')``，与框架真实选中的
      窗口以及面板「立即切窗」的对象严格一致；读不到时才回退到 ``MAX(id)``；
    - 排除注册给子代理的会话（框架 ``main_conversation_filter()`` 的同一口径）；
    - 事件数与体积只统计 ``message.appended``；
    - 先 GROUP BY 数行数，只有达到 ``min_events_for_bytes`` 的窗口才去扫 payload 求体积；
    - 任何 ``sqlite3.Error`` 安全降级为空列表。
    """
    if not db_path or not os.path.exists(db_path):
        return []
    uri = Path(db_path).resolve().as_uri() + "?mode=ro"
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=2)
    except sqlite3.Error:
        return []
    try:
        umo_col = _detect_umo_column(conn)
        if not umo_col:
            return []
        limit = max(1, min(int(limit), 100))
        rows = conn.execute(
            f"""
            SELECT c.id, c.conversation_id, c.created_at, c.updated_at,
                   c.persona_id, c.platform_id, c.{umo_col}
            FROM conversations_v3 c
            WHERE c.id IN (
                SELECT MAX(id) FROM conversations_v3 GROUP BY {umo_col}
            )
            ORDER BY c.updated_at DESC
            LIMIT ?
            """,
            (limit * 2,),
        ).fetchall()

        candidates: dict[str, tuple] = {}
        for row in rows:
            candidates[str(row[6] or "")] = row

        selected = _read_selected_conversations(conn)
        overrides = [
            cid
            for umo, cid in selected.items()
            if umo in candidates and str(candidates[umo][1] or "") != cid
        ]
        if overrides:
            placeholders = ",".join("?" * len(overrides))
            extra_rows = conn.execute(
                f"""
                SELECT id, conversation_id, created_at, updated_at,
                       persona_id, platform_id, {umo_col}
                FROM conversations_v3
                WHERE conversation_id IN ({placeholders})
                """,
                overrides,
            ).fetchall()
            for row in extra_rows:
                umo_key = str(row[6] or "")
                if umo_key in candidates:
                    candidates[umo_key] = row

        subagent_pairs = _read_subagent_conversations(conn)
        if subagent_pairs:
            candidates = {
                umo: row
                for umo, row in candidates.items()
                if (umo, str(row[1] or "")) not in subagent_pairs
            }

        ref_ids = [int(row[0]) for row in candidates.values() if row[0] is not None]
        counts: dict[int, int] = {}
        sizes: dict[int, int] = {}
        if ref_ids:
            type_clause = _event_type_clause(conn, alias="e")
            placeholders = ",".join("?" * len(ref_ids))
            for ref, cnt in conn.execute(
                f"SELECT e.conversation_ref, COUNT(*) FROM conversation_events e "
                f"WHERE e.conversation_ref IN ({placeholders}){type_clause} "
                "GROUP BY e.conversation_ref",
                ref_ids,
            ).fetchall():
                counts[int(ref)] = int(cnt or 0)

            need_bytes = [
                ref
                for ref in ref_ids
                if min_events_for_bytes <= 0
                or counts.get(ref, 0) >= int(min_events_for_bytes)
            ]
            if need_bytes:
                placeholders = ",".join("?" * len(need_bytes))
                for ref, size in conn.execute(
                    "SELECT e.conversation_ref, "
                    "COALESCE(SUM(LENGTH(CAST(e.payload AS BLOB))), 0) "
                    f"FROM conversation_events e "
                    f"WHERE e.conversation_ref IN ({placeholders}){type_clause} "
                    "GROUP BY e.conversation_ref",
                    need_bytes,
                ).fetchall():
                    sizes[int(ref)] = int(size or 0)

        now = datetime.now(timezone.utc)
        sortable: list[tuple[datetime, int, ConversationStats]] = []
        for row in candidates.values():
            (
                ref_id,
                cid,
                created_raw,
                updated_raw,
                persona_id,
                platform_id,
                user_id,
            ) = row
            created_at = parse_utc(created_raw)
            updated_at = parse_utc(updated_raw)
            age_days = (
                max((now - created_at).total_seconds(), 0.0) / 86400.0
                if created_at is not None
                else 0.0
            )
            idle_minutes = (
                max((now - updated_at).total_seconds(), 0.0) / 60.0
                if updated_at is not None
                else 0.0
            )
            sortable.append(
                (
                    updated_at or datetime.min.replace(tzinfo=timezone.utc),
                    int(ref_id or 0),
                    ConversationStats(
                        conversation_id=str(cid or ""),
                        event_count=counts.get(int(ref_id or 0), 0),
                        total_bytes=sizes.get(int(ref_id or 0), 0),
                        age_days=age_days,
                        idle_minutes=idle_minutes,
                        persona_id=persona_id or None,
                        umo=str(user_id or ""),
                        platform_id=platform_id or None,
                    ),
                )
            )
        sortable.sort(key=lambda item: (item[0], item[1]), reverse=True)
        return [item[2] for item in sortable[:limit]]
    except sqlite3.Error:
        return []
    finally:
        conn.close()
