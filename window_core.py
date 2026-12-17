# -*- coding: utf-8 -*-
"""自动无感开新窗核心判定、历史清洗与只读数据库观测（纯标准库）。"""

from __future__ import annotations

import os
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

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


def extract_clean_recent_turns(
    history_messages: list[Any],
    carry_turns: int = 4,
    max_chars_per_msg: int = 1200,
) -> list[dict[str, str]]:
    """提取严格 user/assistant 交替的最近 N 轮干净对话。"""
    if not isinstance(history_messages, list) or carry_turns <= 0:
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

    if not cleaned:
        return []

    selected = cleaned[-(carry_turns * 2) :]
    while selected and selected[0]["role"] != "user":
        selected.pop(0)
    if max_chars_per_msg > 0:
        suffix = "...[已截断]"
        for msg in selected:
            if len(msg["content"]) > max_chars_per_msg:
                cut = max(max_chars_per_msg - len(suffix), 0)
                msg["content"] = msg["content"][:cut] + suffix
    return selected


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
        if isinstance(effective_whitelist, str):
            items = effective_whitelist.replace("\r", "\n").replace(",", "\n").split("\n")
        elif isinstance(effective_whitelist, (list, tuple, set)):
            items = [str(x) for x in effective_whitelist]
        else:
            items = []
        whitelist = {item.strip() for item in items if item and item.strip()}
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


def query_conversation_stats_sync(
    db_path: str, cid: str
) -> tuple[ConversationStats | None, str | None]:
    """以只读 URI 查询单个会话元数据与事件统计，返回 (stats, platform_id)。"""
    if not db_path or not os.path.exists(db_path):
        return None, None
    uri = Path(db_path).resolve().as_uri() + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=2)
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
        event_count, total_bytes = conn.execute(
            "SELECT COUNT(*), COALESCE(SUM(LENGTH(payload)), 0) "
            "FROM conversation_events WHERE conversation_ref = ?",
            (ref_id,),
        ).fetchone()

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
                event_count=int(event_count or 0),
                total_bytes=int(total_bytes or 0),
                age_days=age_days,
                idle_minutes=idle_minutes,
                persona_id=persona_id or None,
                umo=str(umo_val or ""),
                platform_id=platform_id or None,
            ),
            platform_id or None,
        )
    finally:
        conn.close()


def list_recent_conversations_sync(
    db_path: str, limit: int = 25
) -> list[ConversationStats]:
    """只读查询每个会话（umo / user_id）最近更新的当前窗口统计，供可视化面板展示。"""
    if not db_path or not os.path.exists(db_path):
        return []
    uri = Path(db_path).resolve().as_uri() + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=2)
    try:
        umo_col = _detect_umo_column(conn)
        if not umo_col:
            return []
        rows = conn.execute(
            f"""
            SELECT c.id, c.conversation_id, c.created_at, c.updated_at,
                   c.persona_id, c.platform_id, c.{umo_col},
                   COUNT(e.conversation_ref) AS event_count,
                   COALESCE(SUM(LENGTH(e.payload)), 0) AS total_bytes
            FROM conversations_v3 c
            LEFT JOIN conversation_events e ON e.conversation_ref = c.id
            WHERE c.id IN (
                SELECT MAX(id) FROM conversations_v3 GROUP BY {umo_col}
            )
            GROUP BY c.id
            ORDER BY c.updated_at DESC
            LIMIT ?
            """,
            (max(1, min(int(limit), 100)),),
        ).fetchall()
        now = datetime.now(timezone.utc)
        items: list[ConversationStats] = []
        for row in rows:
            (
                _ref_id,
                cid,
                created_raw,
                updated_raw,
                persona_id,
                platform_id,
                user_id,
                event_count,
                total_bytes,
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
            items.append(
                ConversationStats(
                    conversation_id=str(cid or ""),
                    event_count=int(event_count or 0),
                    total_bytes=int(total_bytes or 0),
                    age_days=age_days,
                    idle_minutes=idle_minutes,
                    persona_id=persona_id or None,
                    umo=str(user_id or ""),
                    platform_id=platform_id or None,
                )
            )
        return items
    except sqlite3.Error:
        return []
    finally:
        conn.close()
