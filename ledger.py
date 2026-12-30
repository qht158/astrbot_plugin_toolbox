# -*- coding: utf-8 -*-
"""累计省 Token 账单（Savings Ledger）。

每轮实际瘦身时累计请求轮次、原始 Schema 估算 Token、实际挂载 Token、省下 Token、
``toolbox_search`` 次数与注入估算 Token、``toolbox_call`` 次数；按天聚合后以 JSONL 持久化
（保留最近 N 天，首行 meta 记录全量累计），读写异常全部安全降级。
"""

from __future__ import annotations

import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

try:
    from .storage import read_jsonl, rewrite_jsonl
except ImportError:  # pragma: no cover - 顶层直接导入兼容
    from storage import read_jsonl, rewrite_jsonl  # type: ignore[no-redef]


DEFAULT_KEEP_DAYS = 30
DEFAULT_MIN_WRITE_INTERVAL = 5.0
#: 与插件既有口径保持一致：按 UTF-8 字节数 / 3 粗估 token
BYTES_PER_TOKEN = 3

_COUNTER_KEYS = (
    "turns",
    "original_bytes",
    "visible_bytes",
    "saved_bytes",
    "saved_tokens",
    "search_calls",
    "search_injected_bytes",
    "search_injected_tokens",
    "call_calls",
    "dry_run_turns",
)


def _empty_counters() -> dict[str, int]:
    return {key: 0 for key in _COUNTER_KEYS}


def _tokens(num_bytes: Any) -> int:
    try:
        return max(int(num_bytes), 0) // BYTES_PER_TOKEN
    except (TypeError, ValueError):
        return 0


def _day_key(ts: float) -> str:
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d")


def _merge(target: dict[str, int], delta: dict[str, Any]) -> None:
    for key in _COUNTER_KEYS:
        try:
            value = int(delta.get(key, 0) or 0)
        except (TypeError, ValueError):
            continue
        target[key] = int(target.get(key, 0)) + value


class SavingsLedger:
    """按天聚合的省 Token 账单。"""

    def __init__(
        self,
        path: Any,
        *,
        keep_days: int = DEFAULT_KEEP_DAYS,
        min_write_interval: float = DEFAULT_MIN_WRITE_INTERVAL,
    ) -> None:
        self.path = Path(path)
        self.keep_days = max(1, int(keep_days))
        self.min_write_interval = max(0.0, float(min_write_interval))
        self._lock = threading.RLock()
        self._days: dict[str, dict[str, int]] = {}
        self._all_time: dict[str, int] = _empty_counters()
        self._dirty = False
        self._last_write = 0.0
        self.loaded = False
        self.last_error = ""

    # ------------------------------------------------------------------
    # 记录
    # ------------------------------------------------------------------

    def _bucket(self, day: str) -> dict[str, int]:
        bucket = self._days.get(day)
        if bucket is None:
            bucket = _empty_counters()
            self._days[day] = bucket
        return bucket

    def record_turn(
        self,
        *,
        original_bytes: int = 0,
        visible_bytes: int = 0,
        saved_bytes: int | None = None,
        dry_run: bool = False,
        now: float | None = None,
    ) -> None:
        """记录一轮瘦身。

        ``dry_run=True``（试运行）只统计轮次，不计入任何「省下」金额，避免虚报账单。
        """
        ts = time.time() if now is None else float(now)
        day = _day_key(ts)
        original = max(int(original_bytes or 0), 0)
        visible = max(int(visible_bytes or 0), 0)
        saved = (
            max(original - visible, 0) if saved_bytes is None else max(int(saved_bytes), 0)
        )
        delta = _empty_counters()
        delta["turns"] = 1
        delta["original_bytes"] = original
        delta["visible_bytes"] = visible
        if dry_run:
            delta["dry_run_turns"] = 1
            delta["original_bytes"] = 0
            delta["visible_bytes"] = 0
        else:
            delta["saved_bytes"] = saved
            delta["saved_tokens"] = _tokens(saved)
        with self._lock:
            _merge(self._bucket(day), delta)
            _merge(self._all_time, delta)
            self._dirty = True
            self._prune_locked(ts)
            self.flush()

    def record_search(self, injected_bytes: int = 0, now: float | None = None) -> None:
        """记录一次 ``toolbox_search`` 及其注入结果的估算字节数。"""
        ts = time.time() if now is None else float(now)
        day = _day_key(ts)
        injected = max(int(injected_bytes or 0), 0)
        delta = _empty_counters()
        delta["search_calls"] = 1
        delta["search_injected_bytes"] = injected
        delta["search_injected_tokens"] = _tokens(injected)
        with self._lock:
            _merge(self._bucket(day), delta)
            _merge(self._all_time, delta)
            self._dirty = True
            self.flush()

    def record_call(self, now: float | None = None) -> None:
        """记录一次 ``toolbox_call`` 调用。"""
        ts = time.time() if now is None else float(now)
        day = _day_key(ts)
        delta = _empty_counters()
        delta["call_calls"] = 1
        with self._lock:
            _merge(self._bucket(day), delta)
            _merge(self._all_time, delta)
            self._dirty = True
            self.flush()

    # ------------------------------------------------------------------
    # 查询
    # ------------------------------------------------------------------

    @staticmethod
    def _public_counters(counters: dict[str, int]) -> dict[str, int]:
        return {
            "turns": int(counters.get("turns", 0)),
            "saved_tokens": int(counters.get("saved_tokens", 0)),
            "search_calls": int(counters.get("search_calls", 0)),
            "call_calls": int(counters.get("call_calls", 0)),
            "search_injected_tokens": int(counters.get("search_injected_tokens", 0)),
            "saved_bytes": int(counters.get("saved_bytes", 0)),
            "original_bytes": int(counters.get("original_bytes", 0)),
            "visible_bytes": int(counters.get("visible_bytes", 0)),
            "search_injected_bytes": int(counters.get("search_injected_bytes", 0)),
            "dry_run_turns": int(counters.get("dry_run_turns", 0)),
        }

    def summary(self, now: float | None = None) -> dict[str, Any]:
        """返回「今日 / 近 7 天 / 累计」账单汇总与按天明细。"""
        ts = time.time() if now is None else float(now)
        today = _day_key(ts)
        recent_days = {
            (datetime.fromtimestamp(ts) - timedelta(days=offset)).strftime("%Y-%m-%d")
            for offset in range(7)
        }
        with self._lock:
            today_counters = dict(self._days.get(today) or _empty_counters())
            week = _empty_counters()
            for day, counters in self._days.items():
                if day in recent_days:
                    _merge(week, counters)
            total = dict(self._all_time)
            days = [
                {
                    "date": day,
                    "turns": int(counters.get("turns", 0)),
                    "saved_tokens": int(counters.get("saved_tokens", 0)),
                    "search_calls": int(counters.get("search_calls", 0)),
                    "call_calls": int(counters.get("call_calls", 0)),
                    "search_injected_tokens": int(
                        counters.get("search_injected_tokens", 0)
                    ),
                }
                for day, counters in sorted(self._days.items(), reverse=True)
            ]
        return {
            "today": self._public_counters(today_counters),
            "last_7d": self._public_counters(week),
            "total": self._public_counters(total),
            "days": days,
            "keep_days": self.keep_days,
        }

    # ------------------------------------------------------------------
    # 持久化
    # ------------------------------------------------------------------

    def _prune_locked(self, now: float) -> None:
        base = datetime.fromtimestamp(now)
        keep = {
            (base - timedelta(days=offset)).strftime("%Y-%m-%d")
            for offset in range(self.keep_days)
        }
        for day in list(self._days.keys()):
            if day not in keep:
                self._days.pop(day, None)
                self._dirty = True

    def load(self) -> None:
        """回载账单；同一天的多行会聚合求和（去重），文件损坏时安全降级。"""
        with self._lock:
            self._days = {}
            self._all_time = _empty_counters()
            for item in read_jsonl(self.path):
                kind = item.get("type")
                if kind == "meta":
                    totals = item.get("totals")
                    if isinstance(totals, dict):
                        _merge(self._all_time, totals)
                    continue
                day = item.get("date")
                if kind == "day" and isinstance(day, str) and day:
                    bucket = self._bucket(day)
                    _merge(bucket, item)
            if not any(self._all_time.values()):
                for counters in self._days.values():
                    _merge(self._all_time, counters)
            self._prune_locked(time.time())
            self._dirty = False
            self.loaded = True

    def flush(self, force: bool = False) -> bool:
        """落盘（默认节流）；失败只记录 ``last_error``，不影响内存统计。"""
        with self._lock:
            if not self._dirty and not force:
                return True
            now = time.monotonic()
            if (
                not force
                and self.min_write_interval > 0
                and now - self._last_write < self.min_write_interval
            ):
                return True
            lines: list[dict[str, Any]] = [
                {"type": "meta", "totals": dict(self._all_time)}
            ]
            for day, counters in sorted(self._days.items()):
                row: dict[str, Any] = {"type": "day", "date": day}
                row.update({key: int(counters.get(key, 0)) for key in _COUNTER_KEYS})
                lines.append(row)
            ok = rewrite_jsonl(self.path, lines)
            if ok:
                self._dirty = False
                self._last_write = now
            else:
                self.last_error = "写入省 Token 账单失败（已降级为仅内存统计）"
            return ok

    def clear(self) -> None:
        with self._lock:
            self._days = {}
            self._all_time = _empty_counters()
            self._dirty = True
            self.flush(force=True)
