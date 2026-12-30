# -*- coding: utf-8 -*-
"""抽屉工具热度追踪（Auto-Pin by Heat）。

按「近 N 天滑窗」记录每个会话里隐藏工具被 ``toolbox_search`` 命中与被 ``toolbox_call``
调用的次数，持久化到插件数据目录的 JSON；窗口外记录自动清理，会话与工具数量都有上限，
读写异常全部安全降级。落盘只用不可逆的会话哈希，不写明文 UMO。
"""

from __future__ import annotations

import threading
import time
from collections import OrderedDict
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Iterable

try:
    from .storage import hash_umo, read_json_safe, write_json_atomic
except ImportError:  # pragma: no cover - 顶层直接导入兼容
    from storage import (  # type: ignore[no-redef]
        hash_umo,
        read_json_safe,
        write_json_atomic,
    )


DEFAULT_WINDOW_DAYS = 7
DEFAULT_THRESHOLD = 3
DEFAULT_TTL_MINUTES = 120
DEFAULT_MAX_SESSIONS = 200
DEFAULT_MAX_TOOLS_PER_SESSION = 200
DEFAULT_MIN_SAVE_INTERVAL = 5.0


def _day_key(ts: float) -> str:
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d")


class HeatTracker:
    """抽屉工具热度追踪器。"""

    def __init__(
        self,
        path: Any,
        *,
        window_days: int = DEFAULT_WINDOW_DAYS,
        threshold: int = DEFAULT_THRESHOLD,
        ttl_minutes: int = DEFAULT_TTL_MINUTES,
        max_sessions: int = DEFAULT_MAX_SESSIONS,
        max_tools_per_session: int = DEFAULT_MAX_TOOLS_PER_SESSION,
        min_save_interval: float = DEFAULT_MIN_SAVE_INTERVAL,
    ) -> None:
        self.path = Path(path)
        self.window_days = max(1, int(window_days))
        self.threshold = max(1, int(threshold))
        self.ttl_minutes = max(0, int(ttl_minutes))
        self.max_sessions = max(1, int(max_sessions))
        self.max_tools_per_session = max(1, int(max_tools_per_session))
        self.min_save_interval = max(0.0, float(min_save_interval))
        self._lock = threading.RLock()
        # umo_key -> tool -> {"search": {day: n}, "call": {day: n}}
        self._sessions: "OrderedDict[str, dict[str, dict[str, dict[str, int]]]]" = (
            OrderedDict()
        )
        # umo_key -> tool -> expires_at（0 表示永久）
        self._auto_pins: dict[str, dict[str, float]] = {}
        self._dirty = False
        self._last_save = 0.0
        self.loaded = False
        self.last_error = ""

    # ------------------------------------------------------------------
    # 配置
    # ------------------------------------------------------------------

    def configure(
        self,
        *,
        window_days: int | None = None,
        threshold: int | None = None,
        ttl_minutes: int | None = None,
    ) -> None:
        """热更新阈值类配置；窗口天数变化时立即清理过期记录。"""
        with self._lock:
            if window_days is not None:
                self.window_days = max(1, int(window_days))
            if threshold is not None:
                self.threshold = max(1, int(threshold))
            if ttl_minutes is not None:
                self.ttl_minutes = max(0, int(ttl_minutes))
            self.prune()

    # ------------------------------------------------------------------
    # 内部工具
    # ------------------------------------------------------------------

    def _window_day_keys(self, now: float) -> set[str]:
        base = datetime.fromtimestamp(now)
        return {
            (base - timedelta(days=offset)).strftime("%Y-%m-%d")
            for offset in range(max(1, self.window_days))
        }

    def _session_bucket(
        self, umo_key: str, tool: str
    ) -> dict[str, dict[str, int]]:
        session = self._sessions.get(umo_key)
        if session is None:
            session = OrderedDict()
            self._sessions[umo_key] = session
        while len(session) > self.max_tools_per_session:
            session.popitem(last=False)
        bucket = session.get(tool)
        if bucket is None:
            bucket = {"search": {}, "call": {}}
            session[tool] = bucket
        session.move_to_end(tool)
        self._sessions.move_to_end(umo_key)
        while len(self._sessions) > self.max_sessions:
            self._sessions.popitem(last=False)
        return bucket

    @staticmethod
    def _bump(bucket: dict[str, dict[str, int]], kind: str, day: str) -> None:
        days = bucket.setdefault(kind, {})
        days[day] = int(days.get(day, 0)) + 1

    @staticmethod
    def _count(bucket: dict[str, dict[str, int]], kind: str, days: set[str]) -> int:
        total = 0
        for day, value in (bucket.get(kind) or {}).items():
            if day in days:
                try:
                    total += int(value)
                except (TypeError, ValueError):
                    continue
        return total

    # ------------------------------------------------------------------
    # 记录
    # ------------------------------------------------------------------

    def record_search(
        self, umo: str, names: Iterable[str], now: float | None = None
    ) -> None:
        """记录一次 ``toolbox_search`` 命中的工具名。"""
        ts = time.time() if now is None else float(now)
        day = _day_key(ts)
        key = hash_umo(umo)
        with self._lock:
            for name in names or []:
                tool = str(name or "").strip()
                if not tool:
                    continue
                bucket = self._session_bucket(key, tool)
                self._bump(bucket, "search", day)
            self._dirty = True
            self.prune(now=ts)
            self.save()

    def record_call(self, umo: str, name: str, now: float | None = None) -> int:
        """记录一次 ``toolbox_call`` 调用，返回该工具在窗口内的累计调用次数。"""
        tool = str(name or "").strip()
        if not tool:
            return 0
        ts = time.time() if now is None else float(now)
        day = _day_key(ts)
        key = hash_umo(umo)
        with self._lock:
            bucket = self._session_bucket(key, tool)
            self._bump(bucket, "call", day)
            self._dirty = True
            self.prune(now=ts)
            self.save()
            return self._count(bucket, "call", self._window_day_keys(ts))

    # ------------------------------------------------------------------
    # 查询
    # ------------------------------------------------------------------

    def counts(self, umo: str, now: float | None = None) -> dict[str, dict[str, int]]:
        """返回某会话窗口内每个工具的 ``{"calls": n, "searches": n}``。"""
        ts = time.time() if now is None else float(now)
        days = self._window_day_keys(ts)
        key = hash_umo(umo)
        out: dict[str, dict[str, int]] = {}
        with self._lock:
            session = self._sessions.get(key) or {}
            for tool, bucket in session.items():
                calls = self._count(bucket, "call", days)
                searches = self._count(bucket, "search", days)
                if calls or searches:
                    out[tool] = {"calls": calls, "searches": searches}
        return out

    def window_calls(self, umo: str, name: str, now: float | None = None) -> int:
        ts = time.time() if now is None else float(now)
        days = self._window_day_keys(ts)
        with self._lock:
            bucket = (self._sessions.get(hash_umo(umo)) or {}).get(str(name or "")) or {}
            return self._count(bucket, "call", days)

    def top_tools(
        self, limit: int = 10, now: float | None = None
    ) -> list[dict[str, Any]]:
        """跨会话聚合热门抽屉工具排行（按调用次数降序）。"""
        ts = time.time() if now is None else float(now)
        days = self._window_day_keys(ts)
        aggregated: dict[str, dict[str, int]] = {}
        pinned_names: set[str] = set()
        with self._lock:
            for umo_key, session in self._sessions.items():
                for tool, bucket in session.items():
                    calls = self._count(bucket, "call", days)
                    searches = self._count(bucket, "search", days)
                    if not calls and not searches:
                        continue
                    item = aggregated.setdefault(tool, {"calls": 0, "searches": 0})
                    item["calls"] += calls
                    item["searches"] += searches
                for tool, expires_at in (self._auto_pins.get(umo_key) or {}).items():
                    if self._pin_alive(expires_at, ts):
                        pinned_names.add(tool)
        rows = [
            {
                "name": name,
                "calls": int(item["calls"]),
                "searches": int(item["searches"]),
                "auto_pinned": name in pinned_names,
            }
            for name, item in aggregated.items()
        ]
        rows.sort(key=lambda r: (-r["calls"], -r["searches"], r["name"]))
        count = max(0, int(limit))
        return rows[:count]

    # ------------------------------------------------------------------
    # 自动置顶状态
    # ------------------------------------------------------------------

    @staticmethod
    def _pin_alive(expires_at: Any, now: float) -> bool:
        try:
            value = float(expires_at)
        except (TypeError, ValueError):
            return False
        return value <= 0 or value > now

    def is_auto_pinned(self, umo: str, name: str, now: float | None = None) -> bool:
        ts = time.time() if now is None else float(now)
        tool = str(name or "")
        with self._lock:
            pins = self._auto_pins.get(hash_umo(umo)) or {}
            if tool not in pins:
                return False
            return self._pin_alive(pins[tool], ts)

    def mark_auto_pinned(
        self, umo: str, name: str, expires_at: float | None, now: float | None = None
    ) -> None:
        ts = time.time() if now is None else float(now)
        with self._lock:
            pins = self._auto_pins.setdefault(hash_umo(umo), {})
            pins[str(name or "")] = float(expires_at or 0.0)
            self._dirty = True
            self.prune(now=ts)
            self.save()

    def clear_auto_pin(self, umo: str, name: str) -> None:
        with self._lock:
            pins = self._auto_pins.get(hash_umo(umo))
            if pins and str(name or "") in pins:
                pins.pop(str(name or ""), None)
                if not pins:
                    self._auto_pins.pop(hash_umo(umo), None)
                self._dirty = True
                self.save()

    # ------------------------------------------------------------------
    # 清理与持久化
    # ------------------------------------------------------------------

    def prune(self, now: float | None = None) -> None:
        """清理窗口外的日桶、空工具、空会话与过期的自动置顶标记。"""
        ts = time.time() if now is None else float(now)
        days = self._window_day_keys(ts)
        changed = False
        with self._lock:
            for umo_key in list(self._sessions.keys()):
                session = self._sessions[umo_key]
                for tool in list(session.keys()):
                    bucket = session[tool]
                    for kind in ("search", "call"):
                        buckets = bucket.get(kind) or {}
                        for day in list(buckets.keys()):
                            if day not in days:
                                buckets.pop(day, None)
                                changed = True
                    if not (bucket.get("search") or bucket.get("call")):
                        session.pop(tool, None)
                        changed = True
                if not session:
                    self._sessions.pop(umo_key, None)
                    changed = True
            for umo_key in list(self._auto_pins.keys()):
                pins = self._auto_pins[umo_key]
                for tool in list(pins.keys()):
                    if not self._pin_alive(pins[tool], ts):
                        pins.pop(tool, None)
                        changed = True
                if not pins:
                    self._auto_pins.pop(umo_key, None)
                    changed = True
            if changed:
                self._dirty = True

    def load(self) -> None:
        """从磁盘回载；文件缺失/损坏时保持空状态，绝不抛异常。"""
        data = read_json_safe(self.path, default=None)
        with self._lock:
            self._sessions = OrderedDict()
            self._auto_pins = {}
            if isinstance(data, dict):
                sessions = data.get("sessions")
                if isinstance(sessions, dict):
                    for umo_key, session in sessions.items():
                        if not isinstance(umo_key, str) or not isinstance(session, dict):
                            continue
                        clean_session: "OrderedDict[str, dict[str, dict[str, int]]]" = (
                            OrderedDict()
                        )
                        for tool, bucket in session.items():
                            if not isinstance(tool, str) or not isinstance(bucket, dict):
                                continue
                            clean_bucket: dict[str, dict[str, int]] = {}
                            for kind in ("search", "call"):
                                raw_days = bucket.get(kind)
                                if not isinstance(raw_days, dict):
                                    continue
                                clean_days: dict[str, int] = {}
                                for day, value in raw_days.items():
                                    try:
                                        count = int(value)
                                    except (TypeError, ValueError):
                                        continue
                                    if count > 0 and isinstance(day, str):
                                        clean_days[day] = count
                                if clean_days:
                                    clean_bucket[kind] = clean_days
                            if clean_bucket:
                                clean_session[tool] = clean_bucket
                        if clean_session:
                            self._sessions[umo_key] = clean_session
                pins = data.get("auto_pins")
                if isinstance(pins, dict):
                    for umo_key, tools in pins.items():
                        if not isinstance(umo_key, str) or not isinstance(tools, dict):
                            continue
                        clean_pins: dict[str, float] = {}
                        for tool, expires in tools.items():
                            try:
                                clean_pins[str(tool)] = float(expires)
                            except (TypeError, ValueError):
                                continue
                        if clean_pins:
                            self._auto_pins[umo_key] = clean_pins
                while len(self._sessions) > self.max_sessions:
                    self._sessions.popitem(last=False)
            self._dirty = False
            self.loaded = True
            self.prune()
            self._dirty = False

    def save(self, force: bool = False) -> bool:
        """落盘（默认带最小写盘间隔节流）；失败只记录 ``last_error``。"""
        with self._lock:
            if not self._dirty and not force:
                return True
            now = time.monotonic()
            if not force and self.min_save_interval > 0:
                if now - self._last_save < self.min_save_interval:
                    return True
            payload = {
                "version": 1,
                "updated_at": int(time.time()),
                "sessions": {
                    umo_key: {
                        tool: {
                            kind: dict(days)
                            for kind, days in bucket.items()
                            if days
                        }
                        for tool, bucket in session.items()
                    }
                    for umo_key, session in self._sessions.items()
                },
                "auto_pins": {
                    umo_key: dict(pins) for umo_key, pins in self._auto_pins.items() if pins
                },
            }
            ok = write_json_atomic(self.path, payload)
            if ok:
                self._dirty = False
                self._last_save = now
            else:
                self.last_error = "写入热度数据失败（已降级为仅内存记录）"
            return ok

    def clear(self) -> None:
        with self._lock:
            self._sessions = OrderedDict()
            self._auto_pins = {}
            self._dirty = True
            self.save(force=True)
