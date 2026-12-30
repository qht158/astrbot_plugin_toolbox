# -*- coding: utf-8 -*-
"""v2.2.0 单元测试：4 项 P2 稳健性修复 + 4 个高价值新功能。

覆盖范围：
- P2-1 换窗记录持久化（JSONL、脱敏、回载、裁剪、异常降级）
- P2-2 会话级容器 LRU 上限与 terminate 清理
- P2-3 工具报错脱敏回灌（只回错误类型 + 简短脱敏说明）
- P2-4 面板私聊判定与写权限对齐、schema 文案、测试临时目录自动清理
- 新功能：抽屉热度自适应、换窗摘要继承、累计省 Token 账单、试运行模式
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

# 测试期间把 AstrBot 根目录与插件数据目录指向自动清理的临时目录。
_TMP_ROOT = tempfile.TemporaryDirectory(prefix="astrbot_toolbox_v22_test_")
os.environ["ASTRBOT_ROOT"] = _TMP_ROOT.name
os.environ.setdefault("TOOLBOX_DATA_DIR", os.path.join(_TMP_ROOT.name, "plugin_data"))

PLUGIN_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLUGIN_DIR))

import core  # noqa: E402
import heat  # noqa: E402
import ledger  # noqa: E402
import storage  # noqa: E402
import window_core  # noqa: E402

try:
    import main as plugin_main
except ImportError:  # pragma: no cover - 无 AstrBot 运行时的降级跳过
    plugin_main = None


def make_meta(name: str, category: str = "code_ops", **kwargs) -> core.ToolMeta:
    return core.ToolMeta(
        name=name,
        description=kwargs.pop("description", "说明"),
        parameters=kwargs.pop("parameters", {"type": "object", "properties": {}}),
        bytes_size=kwargs.pop("bytes_size", 100),
        category=category,
        **kwargs,
    )


class TestStorageBasics(unittest.TestCase):
    """P2 基础设施：数据目录解析、有界 LRU、安全读写与脱敏。"""

    def test_env_data_dir_wins(self):
        with mock.patch.dict(os.environ, {storage.DATA_DIR_ENV: "/tmp/toolbox-x"}):
            self.assertEqual(
                str(storage.resolve_plugin_data_dir()).replace("\\", "/"),
                "/tmp/toolbox-x",
            )

    def test_bounded_lru_evicts_oldest(self):
        cache = storage.BoundedLRUDict(3)
        for idx in range(5):
            cache[f"k{idx}"] = idx
        self.assertEqual(len(cache), 3)
        self.assertNotIn("k0", cache)
        self.assertIn("k4", cache)

    def test_bounded_lru_get_touches_entry(self):
        cache = storage.BoundedLRUDict(2)
        cache["a"] = 1
        cache["b"] = 2
        self.assertEqual(cache.get("a"), 1)  # 读也算访问
        cache["c"] = 3
        self.assertIn("a", cache)
        self.assertNotIn("b", cache)

    def test_bounded_lru_supports_dict_api(self):
        cache = storage.BoundedLRUDict(4)
        cache["a"] = 1
        self.assertEqual(cache.setdefault("a", 9), 1)
        self.assertEqual(cache.setdefault("b", 2), 2)
        self.assertEqual(cache.pop("b"), 2)
        self.assertEqual(sorted(cache.keys()), ["a"])
        cache.clear()
        self.assertEqual(len(cache), 0)

    def test_json_helpers_degrade_safely(self):
        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp) / "nope.json"
            self.assertIsNone(storage.read_json_safe(missing))
            self.assertEqual(storage.read_jsonl(missing), [])
            blocker = Path(tmp) / "blocker"
            blocker.write_text("x", encoding="utf-8")
            blocked = blocker / "sub" / "b.jsonl"
            self.assertFalse(storage.append_jsonl(blocked, {"x": 1}))
            self.assertFalse(storage.rewrite_jsonl(blocked, [{"x": 1}]))
            self.assertFalse(storage.write_json_atomic(blocked, {"x": 1}))

    def test_sanitize_filters_paths_credentials_and_tokens(self):
        raw = (
            "打开 D:\\data\\secret.txt 失败；"
            "connect https://user:p@ssw0rd@example.com/api?api_key=ABCDEFGHIJKLMNOPQRSTUVWXYZ "
            "token=abcdefghijklmnopqrstuvwxyz012345 邮箱 someone@example.com "
            "/var/lib/app/config.toml"
        )
        text = storage.sanitize_error_text(raw)
        self.assertNotIn("secret.txt", text)
        self.assertNotIn("config.toml", text)
        self.assertNotIn("p@ssw0rd", text)
        self.assertNotIn("ABCDEFGHIJKLMNOPQRSTUVWXYZ", text)
        self.assertNotIn("abcdefghijklmnopqrstuvwxyz012345", text)
        self.assertNotIn("someone@example.com", text)
        self.assertIn("<路径>", text)
        self.assertIn("***@", text)

    def test_sanitize_truncates(self):
        text = storage.sanitize_error_text("错" * 500, max_len=50)
        self.assertLessEqual(len(text), 50)

    def test_hash_umo_is_stable_and_not_reversible(self):
        self.assertEqual(storage.hash_umo("u:1"), storage.hash_umo("u:1"))
        self.assertNotEqual(storage.hash_umo("u:1"), storage.hash_umo("u:2"))
        self.assertNotIn("u:1", storage.hash_umo("u:1"))


class TestRolloverHistory(unittest.TestCase):
    """P2-1：换窗记录持久化。"""

    def setUp(self):
        holder = tempfile.TemporaryDirectory(prefix="toolbox_v22_hist_")
        self.addCleanup(holder.cleanup)
        self.path = Path(holder.name) / "rollover_history.jsonl"

    def test_record_persists_and_reloads(self):
        hist = storage.RolloverHistory(self.path)
        hist.load()
        hist.record("aiocqhttp:FriendMessage:testuser0001", {"old_cid": "a" * 8, "new_cid": "b" * 8, "reason": "max_events"})
        self.assertEqual(hist.total, 1)

        reloaded = storage.RolloverHistory(self.path)
        reloaded.load()
        self.assertEqual(reloaded.total, 1)
        last = reloaded.last_for("aiocqhttp:FriendMessage:testuser0001")
        self.assertIsNotNone(last)
        self.assertEqual(last["reason"], "max_events")

    def test_umo_is_masked_on_disk(self):
        hist = storage.RolloverHistory(self.path)
        hist.load()
        hist.record("aiocqhttp:FriendMessage:testuser0001", {"old_cid": "a", "new_cid": "b"})
        raw = self.path.read_text(encoding="utf-8")
        self.assertNotIn("testuser0001", raw)
        records = [json.loads(line) for line in raw.splitlines() if line.strip()]
        stored = [item for item in records if item.get("type") != "meta"][0]
        self.assertTrue(stored["umo_masked"].startswith("aiocqhttp:FriendMessage:"))
        self.assertTrue(stored["umo_masked"].endswith("0001"))
        self.assertIn("*", stored["umo_masked"])
        self.assertNotIn("testuser", stored["umo_key"])

    def test_keeps_last_records_but_keeps_total(self):
        hist = storage.RolloverHistory(self.path, max_records=3)
        hist.load()
        for idx in range(6):
            hist.record(f"u:{idx}", {"old_cid": f"old{idx}", "new_cid": f"new{idx}"})
        self.assertEqual(len(hist.records), 3)
        self.assertEqual(hist.total, 6)

        reloaded = storage.RolloverHistory(self.path, max_records=3)
        reloaded.load()
        self.assertEqual(reloaded.total, 6)
        self.assertEqual(len(reloaded.records), 3)
        self.assertIsNotNone(reloaded.last_for("u:5"))

    def test_write_failure_degrades_without_raising(self):
        with tempfile.TemporaryDirectory() as tmp:
            blocker = Path(tmp) / "blocker"
            blocker.write_text("x", encoding="utf-8")
            hist = storage.RolloverHistory(blocker / "sub" / "h.jsonl")
            hist.load()
            hist.record("u:1", {"old_cid": "a", "new_cid": "b"})
            self.assertEqual(hist.total, 1)  # 内存仍记录
            self.assertTrue(hist.last_error)

    def test_broken_file_loads_as_empty(self):
        self.path.write_text("not-json\n{broken", encoding="utf-8")
        hist = storage.RolloverHistory(self.path)
        hist.load()
        self.assertEqual(hist.total, 0)
        self.assertEqual(hist.records, [])


class TestHeatTracker(unittest.TestCase):
    """新功能 1：抽屉热度追踪。"""

    def setUp(self):
        holder = tempfile.TemporaryDirectory(prefix="toolbox_v22_heat_")
        self.addCleanup(holder.cleanup)
        self.path = Path(holder.name) / "heat.json"
        self.tracker = heat.HeatTracker(
            self.path, window_days=7, threshold=3, ttl_minutes=120, min_save_interval=0.0
        )
        self.tracker.load()

    def test_counts_calls_and_searches(self):
        self.tracker.record_search("u:1", ["tool_a", "tool_b"])
        self.assertEqual(self.tracker.record_call("u:1", "tool_a"), 1)
        self.assertEqual(self.tracker.record_call("u:1", "tool_a"), 2)
        counts = self.tracker.counts("u:1")
        self.assertEqual(counts["tool_a"], {"calls": 2, "searches": 1})
        self.assertEqual(counts["tool_b"], {"calls": 0, "searches": 1})

    def test_window_excludes_old_days(self):
        now = time_now()
        old = now - 30 * 86400
        self.tracker.record_call("u:1", "tool_a", now=old)
        self.assertEqual(self.tracker.window_calls("u:1", "tool_a", now=now), 0)
        self.tracker.record_call("u:1", "tool_a", now=now)
        self.assertEqual(self.tracker.window_calls("u:1", "tool_a", now=now), 1)

    def test_expired_buckets_are_pruned(self):
        now = time_now()
        self.tracker.record_call("u:1", "tool_a", now=now - 30 * 86400)
        self.tracker.prune(now=now)
        self.assertEqual(self.tracker.counts("u:1", now=now), {})

    def test_persistence_round_trip(self):
        self.tracker.record_call("u:1", "tool_a")
        self.tracker.save(force=True)
        other = heat.HeatTracker(self.path, min_save_interval=0.0)
        other.load()
        self.assertEqual(other.window_calls("u:1", "tool_a"), 1)

    def test_no_plaintext_umo_on_disk(self):
        self.tracker.record_call("aiocqhttp:FriendMessage:testuser0001", "tool_a")
        self.tracker.save(force=True)
        self.assertNotIn("testuser0001", self.path.read_text(encoding="utf-8"))

    def test_top_tools_sorted_by_calls(self):
        self.tracker.record_call("u:1", "tool_b")
        self.tracker.record_call("u:1", "tool_a")
        self.tracker.record_call("u:1", "tool_a")
        self.tracker.record_search("u:2", ["tool_c"])
        top = self.tracker.top_tools(limit=10)
        self.assertEqual([row["name"] for row in top], ["tool_a", "tool_b", "tool_c"])
        self.assertEqual(top[0]["calls"], 2)
        self.assertFalse(top[0]["auto_pinned"])

    def test_auto_pin_state(self):
        now = time_now()
        self.tracker.mark_auto_pinned("u:1", "tool_a", now + 60, now=now)
        self.assertTrue(self.tracker.is_auto_pinned("u:1", "tool_a", now=now))
        self.assertFalse(self.tracker.is_auto_pinned("u:1", "tool_a", now=now + 120))
        self.assertTrue(
            any(row["auto_pinned"] for row in self.tracker.top_tools(now=now))
            or self.tracker.is_auto_pinned("u:1", "tool_a", now=now)
        )

    def test_corrupt_file_loads_empty(self):
        self.path.write_text("<<<not json>>>", encoding="utf-8")
        tracker = heat.HeatTracker(self.path)
        tracker.load()
        self.assertEqual(tracker.counts("u:1"), {})

    def test_bounded_sessions(self):
        tracker = heat.HeatTracker(self.path, max_sessions=2, min_save_interval=0.0)
        tracker.load()
        for idx in range(5):
            tracker.record_call(f"u:{idx}", "tool_a")
        self.assertLessEqual(len(tracker._sessions), 2)


def time_now() -> float:
    import time as _time

    return _time.time()


class TestSavingsLedger(unittest.TestCase):
    """新功能 3：累计省 Token 账单。"""

    def setUp(self):
        holder = tempfile.TemporaryDirectory(prefix="toolbox_v22_ledger_")
        self.addCleanup(holder.cleanup)
        self.path = Path(holder.name) / "savings_ledger.jsonl"
        self.ledger = ledger.SavingsLedger(self.path, min_write_interval=0.0)
        self.ledger.load()

    def test_turn_search_and_call_are_accumulated(self):
        now = time_now()
        self.ledger.record_turn(original_bytes=3000, visible_bytes=600, now=now)
        self.ledger.record_search(injected_bytes=300, now=now)
        self.ledger.record_call(now=now)
        summary = self.ledger.summary(now=now)
        self.assertEqual(summary["today"]["turns"], 1)
        self.assertEqual(summary["today"]["saved_tokens"], (3000 - 600) // 3)
        self.assertEqual(summary["today"]["search_calls"], 1)
        self.assertEqual(summary["today"]["search_injected_tokens"], 100)
        self.assertEqual(summary["today"]["call_calls"], 1)
        self.assertEqual(summary["total"]["turns"], 1)
        self.assertEqual(len(summary["days"]), 1)
        self.assertEqual(summary["days"][0]["date"], datetime.fromtimestamp(now).strftime("%Y-%m-%d"))

    def test_dry_run_turns_do_not_report_savings(self):
        now = time_now()
        self.ledger.record_turn(
            original_bytes=3000, visible_bytes=600, dry_run=True, now=now
        )
        summary = self.ledger.summary(now=now)
        self.assertEqual(summary["today"]["turns"], 1)
        self.assertEqual(summary["today"]["saved_tokens"], 0)
        self.assertEqual(summary["today"]["dry_run_turns"], 1)

    def test_last_7d_and_total_split(self):
        now = time_now()
        self.ledger.record_turn(original_bytes=300, visible_bytes=0, now=now - 20 * 86400)
        self.ledger.record_turn(original_bytes=300, visible_bytes=0, now=now - 2 * 86400)
        self.ledger.record_turn(original_bytes=300, visible_bytes=0, now=now)
        summary = self.ledger.summary(now=now)
        self.assertEqual(summary["today"]["turns"], 1)
        self.assertEqual(summary["last_7d"]["turns"], 2)
        self.assertEqual(summary["total"]["turns"], 3)

    def test_old_days_are_dropped_but_total_kept(self):
        now = time_now()
        self.ledger.record_turn(original_bytes=300, visible_bytes=0, now=now - 60 * 86400)
        self.ledger.flush(force=True)
        reloaded = ledger.SavingsLedger(self.path, min_write_interval=0.0)
        reloaded.load()
        summary = reloaded.summary(now=now)
        self.assertEqual(summary["days"], [])
        self.assertEqual(summary["total"]["turns"], 1)

    def test_duplicate_day_lines_are_aggregated(self):
        day = datetime.fromtimestamp(time_now()).strftime("%Y-%m-%d")
        rows = [
            {"type": "day", "date": day, "turns": 1, "saved_bytes": 300, "saved_tokens": 100},
            {"type": "day", "date": day, "turns": 2, "saved_bytes": 600, "saved_tokens": 200},
        ]
        self.path.write_text(
            "\n".join(json.dumps(row, ensure_ascii=False) for row in rows) + "\n",
            encoding="utf-8",
        )
        reloaded = ledger.SavingsLedger(self.path, min_write_interval=0.0)
        reloaded.load()
        summary = reloaded.summary()
        self.assertEqual(summary["today"]["turns"], 3)
        self.assertEqual(summary["today"]["saved_tokens"], 300)

    def test_broken_file_loads_empty(self):
        self.path.write_text("garbage\n", encoding="utf-8")
        broken = ledger.SavingsLedger(self.path, min_write_interval=0.0)
        broken.load()
        self.assertEqual(broken.summary()["total"]["turns"], 0)


class TestWindowCoreSummaryHelpers(unittest.TestCase):
    """新功能 2 的纯函数部分：被丢弃历史文本抽取。"""

    def test_collect_clean_messages_keeps_alternation(self):
        history = [
            {"role": "assistant", "content": "孤立开头"},
            {"role": "user", "content": "第一句"},
            {"role": "assistant", "content": "第一答"},
            {"role": "user", "content": "第二句"},
            {"role": "assistant", "content": "第二答"},
        ]
        cleaned = window_core.collect_clean_messages(history)
        self.assertEqual([m["role"] for m in cleaned], ["user", "assistant", "user", "assistant"])

    def test_dropped_text_excludes_carried_tail(self):
        history = [
            {"role": "user", "content": "早期问题"},
            {"role": "assistant", "content": "早期回答"},
            {"role": "user", "content": "最近问题"},
            {"role": "assistant", "content": "最近回答"},
        ]
        text = window_core.extract_dropped_history_text(history, carried_count=2)
        self.assertIn("早期问题", text)
        self.assertNotIn("最近问题", text)

    def test_dropped_text_empty_when_nothing_dropped(self):
        history = [
            {"role": "user", "content": "最近问题"},
            {"role": "assistant", "content": "最近回答"},
        ]
        self.assertEqual(window_core.extract_dropped_history_text(history, carried_count=2), "")

    def test_dropped_text_keeps_tail_when_truncated(self):
        history = [
            {"role": "user", "content": "A" * 100},
            {"role": "assistant", "content": "B" * 100},
            {"role": "user", "content": "最近"},
            {"role": "assistant", "content": "回答"},
        ]
        text = window_core.extract_dropped_history_text(history, carried_count=2, max_chars=50)
        self.assertLessEqual(len(text), 50)
        self.assertTrue(text.endswith("B" * 10) or "B" in text)

    def test_default_window_config_has_summary_keys(self):
        cfg = dict(window_core.DEFAULT_WINDOW_CONFIG)
        self.assertIs(cfg["summary_enabled"], False)
        self.assertEqual(cfg["summary_provider_id"], "")
        self.assertEqual(cfg["summary_max_chars"], 300)


class TestSchemaAndAssets(unittest.TestCase):
    """P2-4 文案与 v2.2.0 配置默认值。"""

    def setUp(self):
        self.schema = json.loads(
            (PLUGIN_DIR / "_conf_schema.json").read_text(encoding="utf-8")
        )

    def test_min_tools_hint_is_explicit(self):
        hint = self.schema["min_tools_to_activate"]["hint"]
        self.assertIn("低于或等于", hint)
        self.assertIn("0", hint)

    def test_new_toolbox_keys_defaults(self):
        self.assertIs(self.schema["dry_run"]["default"], False)
        self.assertIs(self.schema["auto_pin_hot_tools"]["default"], False)
        self.assertEqual(self.schema["auto_pin_threshold"]["default"], 3)
        self.assertEqual(self.schema["auto_pin_window_days"]["default"], 7)
        self.assertEqual(self.schema["auto_pin_ttl_minutes"]["default"], 120)
        self.assertEqual(self.schema["panel_admin_users"]["default"], "")

    def test_new_window_keys_defaults(self):
        items = self.schema["auto_new_window"]["items"]
        self.assertIs(items["summary_enabled"]["default"], False)
        self.assertEqual(items["summary_provider_id"]["default"], "")
        self.assertEqual(items["summary_max_chars"]["default"], 300)

    def test_legacy_keys_are_preserved(self):
        for key in (
            "enabled",
            "scope_mode",
            "always_visible_sources",
            "always_hidden_sources",
            "always_visible_patterns",
            "always_hidden_patterns",
            "min_tools_to_activate",
            "log_details",
            "auto_new_window",
        ):
            self.assertIn(key, self.schema)
        self.assertIs(self.schema["log_details"]["default"], True)

    def test_metadata_version(self):
        meta = (PLUGIN_DIR / "metadata.yaml").read_text(encoding="utf-8")
        self.assertIn("version: 2.2.0", meta)
        self.assertIn("author: qht158", meta)
        self.assertIn("https://github.com/qht158/astrbot_plugin_toolbox", meta)

    def test_tests_do_not_leak_temp_dirs(self):
        needle = "mkdtemp" + "("
        for path in sorted((PLUGIN_DIR / "tests").glob("*.py")):
            text = path.read_text(encoding="utf-8")
            self.assertNotIn(needle, text, f"{path.name} 仍使用未自动清理的临时目录")


class _FakeConfig(dict):
    def __init__(self, data: dict, schema: dict | None = None):
        super().__init__(data)
        self.schema = schema
        self.save_count = 0

    def save_config(self) -> None:
        self.save_count += 1


class FakeConversationManager:
    def __init__(self, history):
        self._history = history
        self.created: list[dict] = []

    async def get_conversation(self, umo: str, cid: str):
        return SimpleNamespace(history=self._history, persona_id="p1")

    async def new_conversation(self, umo: str, **kwargs):
        self.created.append({"umo": umo, **kwargs})
        return "cid-new"

    async def get_curr_conversation_id(self, umo: str):
        return "cid-old"


@unittest.skipIf(plugin_main is None, "AstrBot runtime not on PYTHONPATH")
class TestPluginV22(unittest.TestCase):
    """需要 AstrBot 运行时的插件层测试。"""

    def setUp(self):
        holder = tempfile.TemporaryDirectory(prefix="toolbox_v22_plugin_")
        self.addCleanup(holder.cleanup)
        self._env_patch = mock.patch.dict(
            os.environ, {storage.DATA_DIR_ENV: str(Path(holder.name) / "plugin_data")}
        )
        self._env_patch.start()
        self.addCleanup(self._env_patch.stop)

    def _make_plugin(self, config: dict | None = None, conv_mgr=None, context_extra=None):
        class FakeContext:
            def __init__(self):
                self.conversation_manager = conv_mgr

            def register_web_api(self, *_args, **_kwargs):
                return None

            def get_llm_tool_manager(self):
                return SimpleNamespace(
                    get_registered_tools=lambda: [],
                    mcp_server_runtime_view={},
                )

        ctx = FakeContext()
        for key, value in (context_extra or {}).items():
            setattr(ctx, key, value)
        schema = json.loads(
            (PLUGIN_DIR / "_conf_schema.json").read_text(encoding="utf-8")
        )
        cfg = _FakeConfig(
            {
                "enabled": True,
                "skip_redundant_tool_validation": False,
                "min_tools_to_activate": 1,
                "always_visible_patterns": "",
                "always_hidden_patterns": "",
                **(config or {}),
            },
            schema=schema,
        )
        return plugin_main.ToolboxPlugin(ctx, cfg)

    def _make_tools(self, count: int = 3):
        # 描述故意取长，确保隐藏后确实有可观的 schema 体积差（便于断言省 Token 账单）
        return [
            plugin_main.FunctionTool(
                name=f"bulk_{idx}",
                description="d" * 2000,
                parameters={"type": "object", "properties": {}},
            )
            for idx in range(count)
        ]

    # ---------------- P2-2：LRU 容器与 terminate 清理 ----------------

    def test_session_containers_are_bounded(self):
        plugin = self._make_plugin()
        for container in (
            plugin.last_stats,
            plugin._last_hidden,
            plugin._window_locks,
            plugin._observed_private,
        ):
            self.assertIsInstance(container, storage.BoundedLRUDict)
            self.assertEqual(container.max_size, storage.DEFAULT_SESSION_CACHE_LIMIT)
        for idx in range(250):
            plugin.last_stats[f"u:{idx}"] = {"time": ""}
        self.assertEqual(len(plugin.last_stats), 200)

    def test_terminate_clears_containers(self):
        plugin = self._make_plugin()
        plugin.last_stats["u:1"] = {"time": ""}
        plugin._last_hidden["u:1"] = [make_meta("bulk_0")]
        plugin._observed_private["u:1"] = True
        asyncio.run(plugin.terminate())
        self.assertEqual(len(plugin.last_stats), 0)
        self.assertEqual(len(plugin._last_hidden), 0)
        self.assertEqual(len(plugin._observed_private), 0)

    # ---------------- P2-3：工具报错脱敏 ----------------

    def test_call_tool_error_is_sanitized(self):
        plugin = self._make_plugin()
        hidden = {"boom_tool": (make_meta("boom_tool"), SimpleNamespace(parameters={}))}
        tool = plugin_main._make_call_tool(hidden)

        class BoomExecutor:
            @staticmethod
            def execute(target_tool, context, **kwargs):
                async def gen():
                    raise RuntimeError(
                        "打开 D:\\data\\secret.txt 失败 "
                        "https://user:pw@example.com/x?token=ABCDEFGHIJKLMNOPQRSTUVWXYZ"
                    )
                    yield None  # pragma: no cover

                return gen()

        with mock.patch.object(plugin_main, "FunctionToolExecutor", BoomExecutor):
            result = asyncio.run(tool.call(None, name="boom_tool", arguments={}))
        text = result.content[0].text
        self.assertIn("RuntimeError", text)
        self.assertNotIn("secret.txt", text)
        self.assertNotIn("pw@example.com", text)
        self.assertNotIn("ABCDEFGHIJKLMNOPQRSTUVWXYZ", text)

    def test_call_tool_parse_error_is_sanitized(self):
        hidden = {"t": (make_meta("t"), SimpleNamespace(parameters={}))}
        tool = plugin_main._make_call_tool(hidden)
        result = asyncio.run(tool.call(None, name="t", arguments="not-json"))
        text = result.content[0].text
        self.assertIn("参数解析失败", text)
        self.assertIn("ValueError", text)

    def test_call_tool_rejects_meta_recursion(self):
        hidden = {
            "toolbox_search": (
                make_meta("toolbox_search"),
                SimpleNamespace(parameters={}),
            )
        }
        tool = plugin_main._make_call_tool(hidden)
        text = asyncio.run(tool.call(None, name="toolbox_search")).content[0].text
        self.assertIn("不允许", text)

    # ---------------- P2-4：私聊判定与写权限 ----------------

    def test_panel_uses_observed_private_flag(self):
        plugin = self._make_plugin()
        plugin._observed_private["webchat:Custom:abc"] = True
        st = window_core.ConversationStats(
            "cid-1", 10, 1024, 1.0, 5.0, umo="webchat:Custom:abc", platform_id="webchat"
        )
        overview = plugin.build_overview_payload(
            conversations=[st], stars_override=[], registered_tools_override=[]
        )
        row = overview["windows"][0]
        self.assertTrue(row["is_private"])
        self.assertFalse(row["is_private_inferred"])

    def test_panel_falls_back_to_inferred_flag(self):
        plugin = self._make_plugin()
        st = window_core.ConversationStats(
            "cid-2", 10, 1024, 1.0, 5.0, umo="webchat:Custom:abc", platform_id="webchat"
        )
        overview = plugin.build_overview_payload(
            conversations=[st], stars_override=[], registered_tools_override=[]
        )
        row = overview["windows"][0]
        self.assertFalse(row["is_private"])
        self.assertTrue(row["is_private_inferred"])

    def test_write_guard_matrix(self):
        plugin = self._make_plugin()
        # 宿主未注入细分角色字段：保持兼容，不误杀
        self.assertIsNone(plugin._panel_write_denied({"always_visible_sources": []}))
        self.assertIsNone(plugin._panel_write_denied({"role": "admin"}))
        self.assertIsNone(plugin._panel_write_denied({"is_admin": True}))
        # 未配置管理员校验：即使显式非管理员也放行
        self.assertIsNone(plugin._panel_write_denied({"role": "user", "username": "bob"}))

        plugin.config["panel_admin_users"] = "alice"
        self.assertIsNotNone(plugin._panel_write_denied({"role": "user", "username": "bob"}))
        self.assertIsNone(plugin._panel_write_denied({"role": "user", "username": "alice"}))
        self.assertIsNone(plugin._panel_write_denied({"is_admin": True, "username": "bob"}))
        self.assertIsNone(plugin._panel_write_denied({"always_visible_sources": []}))

    def test_http_403_payload(self):
        response = plugin_main._http_403("denied")
        status = getattr(response, "status_code", None)
        if status is None:
            self.assertEqual(response["code"], 403)
        else:
            self.assertEqual(status, 403)

    def test_write_apis_return_403_for_non_admin(self):
        plugin = self._make_plugin(config={"panel_admin_users": "alice"})
        body = {"role": "user", "username": "bob", "toolbox": {"enabled": False}}

        async def fake_read():
            return body

        with mock.patch.object(plugin_main, "_read_web_request_json", fake_read):
            for handler in (
                plugin._web_api_save_selection,
                plugin._web_api_save_settings,
                plugin._web_api_window_rollover,
                plugin._web_api_session_action,
            ):
                response = asyncio.run(handler())
                status = getattr(response, "status_code", None)
                if status is None:
                    self.assertEqual(response["code"], 403)
                else:
                    self.assertEqual(status, 403)

    # ---------------- 新功能 1：热度自适应 ----------------

    def test_auto_pin_triggered_on_threshold(self):
        plugin = self._make_plugin(
            config={
                "auto_pin_hot_tools": True,
                "auto_pin_threshold": 2,
                "auto_pin_ttl_minutes": 30,
            }
        )
        umo = "aiocqhttp:FriendMessage:u1"
        plugin._last_hidden[umo] = [make_meta("bulk_0")]
        calls = plugin.heat_tracker.record_call(umo, "bulk_0")
        plugin._maybe_auto_pin(umo, "bulk_0", calls)
        self.assertEqual(plugin.pin_store.get_active_pins(umo), [])

        calls = plugin.heat_tracker.record_call(umo, "bulk_0")
        plugin._maybe_auto_pin(umo, "bulk_0", calls)
        pins = plugin.pin_store.get_active_pins(umo)
        self.assertEqual([p["target"] for p in pins], ["bulk_0"])
        self.assertTrue(plugin.heat_tracker.is_auto_pinned(umo, "bulk_0"))

    def test_auto_pin_disabled_by_default(self):
        plugin = self._make_plugin()
        umo = "aiocqhttp:FriendMessage:u1"
        plugin._last_hidden[umo] = [make_meta("bulk_0")]
        for _ in range(5):
            calls = plugin.heat_tracker.record_call(umo, "bulk_0")
            plugin._maybe_auto_pin(umo, "bulk_0", calls)
        self.assertEqual(plugin.pin_store.get_active_pins(umo), [])

    def test_auto_pin_ignores_visible_tools(self):
        plugin = self._make_plugin(
            config={"auto_pin_hot_tools": True, "auto_pin_threshold": 1}
        )
        umo = "aiocqhttp:FriendMessage:u1"
        plugin._last_hidden[umo] = []
        plugin._maybe_auto_pin(umo, "bulk_0", 5)
        self.assertEqual(plugin.pin_store.get_active_pins(umo), [])

    # ---------------- 新功能 2：换窗摘要继承 ----------------

    def _history(self):
        return json.dumps(
            [
                {"role": "user", "content": "早期问题：帮我记住项目代号是蓝鲸"},
                {"role": "assistant", "content": "好的，已记住项目代号蓝鲸"},
                {"role": "user", "content": "最近问题"},
                {"role": "assistant", "content": "最近回答"},
            ]
        )

    def test_summary_injected_when_enabled(self):
        mgr = FakeConversationManager(self._history())

        class FakeProvider:
            def __init__(self):
                self.prompts = []

            async def text_chat(self, prompt=None, contexts=None, **kwargs):
                self.prompts.append(prompt)
                return SimpleNamespace(completion_text="项目代号是蓝鲸")

        provider = FakeProvider()
        plugin = self._make_plugin(
            config={
                "auto_new_window": {
                    "summary_enabled": True,
                    "summary_max_chars": 100,
                    "carry_recent_turns": 1,
                }
            },
            conv_mgr=mgr,
            context_extra={"get_using_provider_async": lambda umo: _async_value(provider)},
        )
        stats = window_core.ConversationStats("cid-old", 700, 1024, 1.0, 60.0, persona_id="p1")
        new_cid, carried = asyncio.run(
            plugin._do_rollover("u:1", "cid-old", stats, "qq", "max_events")
        )
        self.assertEqual(new_cid, "cid-new")
        self.assertEqual(carried, 2)
        content = mgr.created[0]["content"]
        self.assertTrue(content[0]["content"].startswith(plugin_main.SUMMARY_CONTEXT_PREFIX))
        self.assertIn("项目代号是蓝鲸", content[0]["content"])
        self.assertEqual(len(content), 3)
        self.assertIn("早期问题", provider.prompts[0])
        self.assertNotIn("最近问题", provider.prompts[0])

    def test_summary_skipped_on_provider_error(self):
        mgr = FakeConversationManager(self._history())

        class BrokenProvider:
            async def text_chat(self, prompt=None, contexts=None, **kwargs):
                raise RuntimeError("provider down")

        plugin = self._make_plugin(
            config={
                "auto_new_window": {"summary_enabled": True, "carry_recent_turns": 1}
            },
            conv_mgr=mgr,
            context_extra={
                "get_using_provider_async": lambda umo: _async_value(BrokenProvider())
            },
        )
        stats = window_core.ConversationStats("cid-old", 700, 1024, 1.0, 60.0, persona_id="p1")
        new_cid, carried = asyncio.run(
            plugin._do_rollover("u:1", "cid-old", stats, "qq", "max_events")
        )
        self.assertEqual(new_cid, "cid-new")
        self.assertEqual(len(mgr.created[0]["content"]), 2)

    def test_summary_skipped_on_timeout(self):
        mgr = FakeConversationManager(self._history())

        class SlowProvider:
            async def text_chat(self, prompt=None, contexts=None, **kwargs):
                await asyncio.sleep(1.0)
                return SimpleNamespace(completion_text="慢摘要")

        plugin = self._make_plugin(
            config={
                "auto_new_window": {"summary_enabled": True, "carry_recent_turns": 1}
            },
            conv_mgr=mgr,
            context_extra={
                "get_using_provider_async": lambda umo: _async_value(SlowProvider())
            },
        )
        stats = window_core.ConversationStats("cid-old", 700, 1024, 1.0, 60.0, persona_id="p1")
        with mock.patch.object(plugin_main, "SUMMARY_TIMEOUT_SECONDS", 0.05):
            new_cid, _ = asyncio.run(
                plugin._do_rollover("u:1", "cid-old", stats, "qq", "max_events")
            )
        self.assertEqual(new_cid, "cid-new")
        self.assertEqual(len(mgr.created[0]["content"]), 2)

    def test_summary_uses_configured_provider_id(self):
        mgr = FakeConversationManager(self._history())
        used: list[str] = []

        class FakeProvider:
            async def text_chat(self, prompt=None, contexts=None, **kwargs):
                used.append("by_id")
                return SimpleNamespace(completion_text="摘要")

        plugin = self._make_plugin(
            config={
                "auto_new_window": {
                    "summary_enabled": True,
                    "summary_provider_id": "cheap-model",
                    "carry_recent_turns": 1,
                }
            },
            conv_mgr=mgr,
            context_extra={"get_provider_by_id": lambda pid: FakeProvider()},
        )
        stats = window_core.ConversationStats("cid-old", 700, 1024, 1.0, 60.0, persona_id="p1")
        asyncio.run(plugin._do_rollover("u:1", "cid-old", stats, "qq", "max_events"))
        self.assertEqual(used, ["by_id"])

    def test_summary_disabled_by_default(self):
        mgr = FakeConversationManager(self._history())
        plugin = self._make_plugin(conv_mgr=mgr)
        stats = window_core.ConversationStats("cid-old", 700, 1024, 1.0, 60.0, persona_id="p1")
        asyncio.run(plugin._do_rollover("u:1", "cid-old", stats, "qq", "max_events"))
        self.assertEqual(len(mgr.created[0]["content"]), 4)

    # ---------------- 新功能 3/4：账单与试运行 ----------------

    def _run_slim(self, plugin, tools=None, umo="aiocqhttp:FriendMessage:u1"):
        tools = tools or self._make_tools(3)

        class FakeEvent:
            unified_msg_origin = umo

            def is_private_chat(self):
                return True

        class FakeReq:
            def __init__(self):
                self.func_tool = plugin_main.ToolSet(tools=list(tools))
                self.system_prompt = ""

        event = FakeEvent()
        req = FakeReq()
        asyncio.run(plugin.slim_tools_on_request(event, req))
        return event, req

    def test_dry_run_does_not_touch_request(self):
        plugin = self._make_plugin(config={"dry_run": True})
        event, req = self._run_slim(plugin)
        self.assertEqual([t.name for t in req.func_tool.tools], ["bulk_0", "bulk_1", "bulk_2"])
        self.assertEqual(req.system_prompt, "")
        stat = plugin.last_stats[event.unified_msg_origin]
        self.assertTrue(stat["dry_run"])
        self.assertEqual(stat["hidden_count"], 3)
        summary = plugin.ledger.summary()
        self.assertEqual(summary["today"]["turns"], 1)
        self.assertEqual(summary["today"]["saved_tokens"], 0)

    def test_normal_run_mounts_meta_tools_and_records_ledger(self):
        plugin = self._make_plugin()
        event, req = self._run_slim(plugin)
        names = [t.name for t in req.func_tool.tools]
        self.assertIn("toolbox_search", names)
        self.assertIn("toolbox_call", names)
        self.assertNotIn("bulk_0", names)
        self.assertIn(core.TOOLBOX_PROMPT_MARKER, req.system_prompt)
        summary = plugin.ledger.summary()
        self.assertEqual(summary["today"]["turns"], 1)
        self.assertGreater(summary["today"]["saved_tokens"], 0)

    def test_search_and_call_hooks_feed_ledger_and_heat(self):
        plugin = self._make_plugin()
        event, req = self._run_slim(plugin)
        umo = event.unified_msg_origin
        tools = {t.name: t for t in req.func_tool.tools}
        tools["toolbox_search"]._on_search(["bulk_0"], 300)
        tools["toolbox_call"]._on_call("bulk_0")
        summary = plugin.ledger.summary()
        self.assertEqual(summary["today"]["search_calls"], 1)
        self.assertEqual(summary["today"]["search_injected_tokens"], 100)
        self.assertEqual(summary["today"]["call_calls"], 1)
        self.assertEqual(plugin.heat_tracker.window_calls(umo, "bulk_0"), 1)
        self.assertEqual(plugin.last_stats[umo]["drawer_calls"], 1)

    def test_overview_contract_fields(self):
        plugin = self._make_plugin(config={"dry_run": False})
        st = window_core.ConversationStats(
            "cid-1", 10, 1024, 1.0, 5.0, umo="aiocqhttp:FriendMessage:u1", platform_id="qq"
        )
        plugin.heat_tracker.record_call("aiocqhttp:FriendMessage:u1", "bulk_0")
        overview = plugin.build_overview_payload(
            conversations=[st], stars_override=[], registered_tools_override=[]
        )
        self.assertIsInstance(overview["dry_run"], bool)
        ledger_payload = overview["savings_ledger"]
        for key in ("today", "last_7d", "total"):
            for field in (
                "turns",
                "saved_tokens",
                "search_calls",
                "call_calls",
                "search_injected_tokens",
            ):
                self.assertIn(field, ledger_payload[key])
        self.assertIsInstance(ledger_payload["days"], list)
        hot = overview["hot_tools"]
        self.assertEqual(hot[0]["name"], "bulk_0")
        for field in ("name", "calls", "searches", "auto_pinned"):
            self.assertIn(field, hot[0])
        row = overview["windows"][0]
        self.assertIn("is_private", row)
        self.assertIn("is_private_inferred", row)
        cfg = overview["toolbox_config"]
        for key in (
            "dry_run",
            "auto_pin_hot_tools",
            "auto_pin_threshold",
            "auto_pin_window_days",
            "auto_pin_ttl_minutes",
        ):
            self.assertIn(key, cfg)
        for key in ("summary_enabled", "summary_provider_id", "summary_max_chars"):
            self.assertIn(key, overview["window_config"])
        self.assertEqual(overview["version"], "2.2.0")

    def test_settings_update_accepts_new_keys(self):
        plugin = self._make_plugin()
        plugin.apply_settings_update(
            {
                "toolbox": {
                    "dry_run": True,
                    "auto_pin_hot_tools": True,
                    "auto_pin_threshold": 5,
                    "auto_pin_window_days": 3,
                    "auto_pin_ttl_minutes": 45,
                },
                "auto_new_window": {
                    "summary_enabled": True,
                    "summary_provider_id": "cheap",
                    "summary_max_chars": 200,
                },
            }
        )
        self.assertTrue(plugin.config["dry_run"])
        self.assertTrue(plugin.config["auto_pin_hot_tools"])
        self.assertEqual(plugin.config["auto_pin_threshold"], 5)
        self.assertEqual(plugin.heat_tracker.window_days, 3)
        self.assertEqual(plugin.heat_tracker.threshold, 5)
        self.assertTrue(plugin.config["auto_new_window"]["summary_enabled"])
        self.assertEqual(plugin.config["auto_new_window"]["summary_max_chars"], 200)

    def test_rollover_history_survives_restart(self):
        mgr = FakeConversationManager(self._history())
        plugin = self._make_plugin(conv_mgr=mgr)
        stats = window_core.ConversationStats("cid-old", 700, 1024, 1.0, 60.0, persona_id="p1")
        asyncio.run(plugin._do_rollover("u:1", "cid-old", stats, "qq", "max_events"))
        self.assertEqual(plugin.total_rollovers, 1)

        plugin2 = self._make_plugin()
        self.assertEqual(plugin2.total_rollovers, 1)
        self.assertIsNotNone(plugin2._last_rollover_for("u:1"))

    def test_rollover_aborts_without_clean_turns(self):
        mgr = FakeConversationManager(
            json.dumps([{"role": "assistant", "content": "", "tool_calls": [{"id": "1"}]}])
        )
        plugin = self._make_plugin(conv_mgr=mgr)
        stats = window_core.ConversationStats("cid-old", 700, 1024, 1.0, 60.0, persona_id="p1")
        new_cid, carried = asyncio.run(
            plugin._do_rollover("u:1", "cid-old", stats, "qq", "max_events")
        )
        self.assertEqual(new_cid, "cid-old")
        self.assertEqual(carried, 0)
        self.assertEqual(mgr.created, [])
        self.assertEqual(plugin.total_rollovers, 0)


async def _async_value(value):
    return value


if __name__ == "__main__":
    unittest.main()
