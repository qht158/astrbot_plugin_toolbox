# -*- coding: utf-8 -*-
"""v2.1.0 精修回归测试：归属修复、框架关键工具保护、journal 统计口径、SQLite 安全兜底、
面板当前窗口对齐、提示词稳定性、检索结果瘦身、换窗空窗保护与权限收敛。"""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

# 测试期间把 AstrBot 根目录与插件数据目录指向自动清理的临时目录，
# 避免在插件仓库或真实数据目录生成配置 / 状态文件。
_TMP_ROOT = tempfile.TemporaryDirectory(prefix="astrbot_toolbox_v21_test_")
os.environ["ASTRBOT_ROOT"] = _TMP_ROOT.name
os.environ.setdefault("TOOLBOX_DATA_DIR", os.path.join(_TMP_ROOT.name, "plugin_data"))
PLUGIN_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLUGIN_DIR))

import core
import discovery
import window_core

try:
    import main as plugin_main
except ImportError:  # pragma: no cover - 无 AstrBot 运行时的降级跳过
    plugin_main = None


def make_meta(name: str, category: str = "code_ops", **kwargs) -> core.ToolMeta:
    params = kwargs.pop("parameters", {"type": "object", "properties": {}})
    return core.ToolMeta(
        name=name,
        description=kwargs.pop("description", "说明"),
        parameters=params,
        bytes_size=kwargs.pop("bytes_size", 100),
        category=category,
        **kwargs,
    )


class FakeResourceRef:
    """模拟 AstrBot 的 ResourceRef。"""

    def __init__(self, source: str, source_id: str, name: str = ""):
        self.source = source
        self.source_id = source_id
        self.name = name


class FakeRawTool:
    """模拟原始工具对象（可能是 MCPTool，也可能是插件工具）。"""

    def __init__(self, name: str, description: str = "d", **extra):
        self.name = name
        self.description = description
        self.parameters = {"type": "object", "properties": {}}
        for key, value in extra.items():
            setattr(self, key, value)


class GuardedLikeTool:
    """模拟 _PermissionGuardedTool：不镜像 mcp_server_name，但保留 resource_ref 与 _wrapped。"""

    def __init__(self, wrapped: FakeRawTool, ref: FakeResourceRef | None = None):
        self.name = wrapped.name
        self.description = wrapped.description
        self.parameters = wrapped.parameters
        self.handler_module_path = getattr(wrapped, "handler_module_path", None)
        self.active = True
        self._wrapped = wrapped
        if ref is not None:
            self.resource_ref = ref


class TestToolOriginFixes(unittest.TestCase):
    """P0-1：MCP 归属不再被权限包装器误判为内置工具。"""

    def test_resource_ref_mcp_wins(self):
        raw = FakeRawTool("mcp__github__create_issue", mcp_server_name="github")
        guarded = GuardedLikeTool(raw, FakeResourceRef("mcp", "github"))
        self.assertEqual(
            discovery.resolve_tool_origin(guarded),
            ("mcp", "mcp:github", "github", "MCP · github"),
        )

    def test_raw_mcp_server_name_still_supported(self):
        raw = FakeRawTool("mcp__github__create_issue", mcp_server_name="github")
        self.assertEqual(discovery.resolve_tool_origin(raw)[1], "mcp:github")

    def test_wrapper_without_resource_ref_unwraps(self):
        raw = FakeRawTool("mcp__notion__search", mcp_server_name="notion")
        guarded = GuardedLikeTool(raw, ref=None)
        self.assertEqual(discovery.resolve_tool_origin(guarded)[1], "mcp:notion")

    def test_plugin_tool_still_resolves_via_module(self):
        star = SimpleNamespace(
            name="weather_plugin",
            display_name="天气插件",
            module_path="data.plugins.weather_plugin.main",
            root_dir_name="weather_plugin",
            reserved=False,
            plugin_id="pid-weather",
        )
        raw = FakeRawTool(
            "get_weather", handler_module_path="data.plugins.weather_plugin.main"
        )
        guarded = GuardedLikeTool(raw, FakeResourceRef("plugin", "pid-weather"))
        origin = discovery.resolve_tool_origin(
            guarded, stars=[star], star_map={"data.plugins.weather_plugin.main": star}
        )
        self.assertEqual(origin[0], "plugin")
        self.assertEqual(origin[1], "plugin:weather_plugin")

    def test_plugin_resource_ref_fallback_when_module_unknown(self):
        star = SimpleNamespace(
            name="late_plugin",
            display_name="后加载插件",
            module_path="",
            root_dir_name="",
            reserved=False,
            plugin_id="pid-late",
        )
        raw = FakeRawTool("late_tool")
        guarded = GuardedLikeTool(raw, FakeResourceRef("plugin", "pid-late"))
        origin = discovery.resolve_tool_origin(guarded, stars=[star], star_map={})
        self.assertEqual(origin[1], "plugin:late_plugin")

    def test_tool_to_meta_on_guarded_mcp_tool(self):
        raw = FakeRawTool("mcp__github__create_issue", mcp_server_name="github")
        guarded = GuardedLikeTool(raw, FakeResourceRef("mcp", "github"))
        meta = discovery.tool_to_meta(guarded, stars=[], star_map={})
        self.assertEqual(meta.origin_type, "mcp")
        self.assertEqual(meta.origin_id, "mcp:github")

    def test_get_star_registries_accepts_overrides(self):
        star = SimpleNamespace(name="x", module_path="data.plugins.x.main")
        stars, smap = discovery.get_star_registries([star], None)
        self.assertEqual(stars, [star])
        self.assertEqual(smap, {"data.plugins.x.main": star})


class TestFrameworkCriticalTools(unittest.TestCase):
    """P0-2：框架关键工具永远常驻。"""

    def test_read_tool_visible_by_default(self):
        vis, reason = core.explain_tool_visibility(
            make_meta("astrbot_file_read_tool"), config={}
        )
        self.assertTrue(vis)
        self.assertEqual(reason, "framework")

    def test_read_tool_visible_even_with_hidden_wildcard(self):
        cfg = {
            "enabled": True,
            "min_tools_to_activate": 1,
            "always_hidden_patterns": "*",
            "always_visible_patterns": "",
            "always_hidden_sources": ["plugin:whatever"],
        }
        vis, reason = core.explain_tool_visibility(
            make_meta("astrbot_file_read_tool"), config=cfg
        )
        self.assertTrue(vis)
        self.assertEqual(reason, "framework")

    def test_send_message_tool_protected(self):
        self.assertIn("send_message_to_user", core.FRAMEWORK_CRITICAL_TOOL_NAMES)
        vis, _ = core.explain_tool_visibility(
            make_meta("send_message_to_user"), config={"always_visible_patterns": ""}
        )
        self.assertTrue(vis)

    def test_partition_keeps_framework_tools_visible(self):
        tools = [
            make_meta("astrbot_file_read_tool"),
            make_meta("bulk_a"),
            make_meta("bulk_b"),
        ]
        cfg = {"enabled": True, "min_tools_to_activate": 1, "always_visible_patterns": ""}
        visible, hidden = core.partition_tools(tools, config=cfg)
        self.assertIn("astrbot_file_read_tool", [t.name for t in visible])
        self.assertEqual([t.name for t in hidden], ["bulk_a", "bulk_b"])

    def test_meta_tools_keep_meta_reason(self):
        vis, reason = core.explain_tool_visibility(
            make_meta("toolbox_search"), config={}
        )
        self.assertTrue(vis)
        self.assertEqual(reason, "meta")

    def test_ordinary_tool_still_hidden_by_default(self):
        vis, reason = core.explain_tool_visibility(make_meta("bulk_a"), config={})
        self.assertFalse(vis)
        self.assertEqual(reason, "default")


def _create_conv_table(conn: sqlite3.Connection, umo_col: str = "umo") -> None:
    conn.execute(
        "CREATE TABLE conversations_v3 ("
        "id INTEGER PRIMARY KEY, conversation_id TEXT, created_at TEXT, "
        f"updated_at TEXT, persona_id TEXT, platform_id TEXT, {umo_col} TEXT)"
    )


def _create_events_table(conn: sqlite3.Connection, with_type: bool = True) -> None:
    if with_type:
        conn.execute(
            "CREATE TABLE conversation_events ("
            "conversation_ref INTEGER, seq INTEGER, type TEXT, payload TEXT)"
        )
    else:
        conn.execute(
            "CREATE TABLE conversation_events ("
            "conversation_ref INTEGER, seq INTEGER, payload TEXT)"
        )


def _create_preferences_table(conn: sqlite3.Connection) -> None:
    conn.execute(
        "CREATE TABLE preferences ("
        "id INTEGER PRIMARY KEY, scope TEXT, scope_id TEXT, key TEXT, value TEXT)"
    )


def _iso(delta_minutes: float = 0.0, delta_days: float = 0.0) -> str:
    return (
        datetime.now(timezone.utc) + timedelta(minutes=delta_minutes, days=delta_days)
    ).isoformat()


class TestJournalAwareStats(unittest.TestCase):
    """P0-3 / P0-4：只统计真实消息，且任何 SQLite 异常都安全降级。"""

    def _tmp_dir(self, prefix: str) -> str:
        holder = tempfile.TemporaryDirectory(prefix=prefix)
        self.addCleanup(holder.cleanup)
        return holder.name

    def _build(self, with_type: bool = True) -> str:
        tmp = self._tmp_dir("toolbox_v21_db_")
        db_path = Path(tmp) / "data_v4.db"
        conn = sqlite3.connect(str(db_path))
        _create_conv_table(conn)
        _create_events_table(conn, with_type=with_type)
        conn.execute(
            "INSERT INTO conversations_v3 VALUES (1, 'cid-a', ?, ?, 'p1', 'qq', 'u:1')",
            (_iso(delta_days=-2), _iso(delta_minutes=-45)),
        )
        if with_type:
            rows = [
                (1, 1, "turn.started", "x" * 50),
                (1, 2, "message.appended", "中文"),
                (1, 3, "message.appended", "abc"),
                (1, 4, "turn.finished", "y" * 50),
                (1, 5, "context.rebased", "z" * 5000),
            ]
            conn.executemany(
                "INSERT INTO conversation_events VALUES (?, ?, ?, ?)", rows
            )
        else:
            conn.executemany(
                "INSERT INTO conversation_events VALUES (?, ?, ?)",
                [(1, 1, "中文"), (1, 2, "abc")],
            )
        conn.commit()
        conn.close()
        return str(db_path)

    def test_only_message_events_are_counted(self):
        db_path = self._build(with_type=True)
        stats, platform_id = window_core.query_conversation_stats_sync(db_path, "cid-a")
        self.assertIsNotNone(stats)
        self.assertEqual(platform_id, "qq")
        self.assertEqual(stats.event_count, 2)
        self.assertEqual(stats.total_bytes, 9)  # 中文 6 字节 + abc 3 字节

    def test_legacy_db_without_type_column_keeps_old_behavior(self):
        db_path = self._build(with_type=False)
        stats, _ = window_core.query_conversation_stats_sync(db_path, "cid-a")
        self.assertIsNotNone(stats)
        self.assertEqual(stats.event_count, 2)
        self.assertEqual(stats.total_bytes, 9)

    def test_min_events_for_bytes_skips_payload_scan(self):
        db_path = self._build(with_type=True)
        stats, _ = window_core.query_conversation_stats_sync(
            db_path, "cid-a", min_events_for_bytes=100
        )
        self.assertIsNotNone(stats)
        self.assertEqual(stats.event_count, 2)
        self.assertEqual(stats.total_bytes, 0)

    def test_min_events_for_bytes_computes_when_reached(self):
        db_path = self._build(with_type=True)
        stats, _ = window_core.query_conversation_stats_sync(
            db_path, "cid-a", min_events_for_bytes=2
        )
        self.assertEqual(stats.total_bytes, 9)

    def test_missing_column_returns_none_without_raising(self):
        tmp = self._tmp_dir("toolbox_v21_db_")
        db_path = Path(tmp) / "broken.db"
        conn = sqlite3.connect(str(db_path))
        conn.execute(
            "CREATE TABLE conversations_v3 (id INTEGER PRIMARY KEY, conversation_id TEXT)"
        )
        _create_events_table(conn)
        conn.commit()
        conn.close()
        self.assertEqual(
            window_core.query_conversation_stats_sync(str(db_path), "cid-a"),
            (None, None),
        )

    def test_missing_events_table_returns_none_without_raising(self):
        tmp = self._tmp_dir("toolbox_v21_db_")
        db_path = Path(tmp) / "no_events.db"
        conn = sqlite3.connect(str(db_path))
        _create_conv_table(conn)
        conn.execute(
            "INSERT INTO conversations_v3 VALUES (1, 'cid-a', ?, ?, 'p1', 'qq', 'u:1')",
            (_iso(), _iso()),
        )
        conn.commit()
        conn.close()
        self.assertEqual(
            window_core.query_conversation_stats_sync(str(db_path), "cid-a"),
            (None, None),
        )

    def test_locked_database_returns_none_without_raising(self):
        original_connect = window_core.sqlite3.connect

        def boom(*_args, **_kwargs):
            raise sqlite3.OperationalError("database is locked")

        window_core.sqlite3.connect = boom
        try:
            self.assertEqual(
                window_core.query_conversation_stats_sync("whatever.db", "cid-a"),
                (None, None),
            )
            self.assertEqual(
                window_core.list_recent_conversations_sync("whatever.db"), []
            )
        finally:
            window_core.sqlite3.connect = original_connect

    def test_unknown_cid_returns_none(self):
        db_path = self._build()
        self.assertEqual(
            window_core.query_conversation_stats_sync(db_path, "cid-missing"),
            (None, None),
        )


class TestPanelWindowAlignment(unittest.TestCase):
    """P0-5：面板当前窗口与框架真实选中项一致，并排除子代理会话。"""

    def _tmp_dir(self, prefix: str) -> str:
        holder = tempfile.TemporaryDirectory(prefix=prefix)
        self.addCleanup(holder.cleanup)
        return holder.name

    def _build(self, with_preferences: bool = True) -> str:
        tmp = self._tmp_dir("toolbox_v21_panel_")
        db_path = Path(tmp) / "data_v4.db"
        conn = sqlite3.connect(str(db_path))
        _create_conv_table(conn)
        _create_events_table(conn)
        if with_preferences:
            _create_preferences_table(conn)
        conn.executemany(
            "INSERT INTO conversations_v3 VALUES (?, ?, ?, ?, ?, ?, ?)",
            [
                (1, "cid-old", _iso(delta_days=-5), _iso(delta_minutes=-120), "p1", "qq", "u:1"),
                (2, "cid-new", _iso(delta_days=-1), _iso(delta_minutes=-5), "p1", "qq", "u:1"),
                (3, "cid-sub", _iso(delta_days=-1), _iso(delta_minutes=-3), "p1", "qq", "u:2"),
            ],
        )
        conn.executemany(
            "INSERT INTO conversation_events VALUES (?, ?, ?, ?)",
            [
                (1, 1, "message.appended", "old"),
                (2, 1, "message.appended", "new"),
                (3, 1, "turn.started", "ignored"),
            ],
        )
        if with_preferences:
            conn.executemany(
                "INSERT INTO preferences (scope, scope_id, key, value) VALUES (?, ?, ?, ?)",
                [
                    ("umo", "u:1", "sel_conv_id", json.dumps("cid-old")),
                    (
                        "subagent_session",
                        "u:2",
                        "runtime",
                        json.dumps({"runtime": "astrbot", "conversation_id": "cid-sub"}),
                    ),
                ],
            )
        conn.commit()
        conn.close()
        return str(db_path)

    def test_selected_conversation_wins_over_max_id(self):
        db_path = self._build()
        rows = window_core.list_recent_conversations_sync(db_path, limit=10)
        umo_rows = {r.umo: r for r in rows}
        self.assertIn("u:1", umo_rows)
        self.assertEqual(umo_rows["u:1"].conversation_id, "cid-old")

    def test_subagent_sessions_are_excluded(self):
        db_path = self._build()
        rows = window_core.list_recent_conversations_sync(db_path, limit=10)
        self.assertNotIn("cid-sub", [r.conversation_id for r in rows])

    def test_falls_back_to_max_id_without_preferences(self):
        db_path = self._build(with_preferences=False)
        rows = window_core.list_recent_conversations_sync(db_path, limit=10)
        umo_rows = {r.umo: r for r in rows}
        self.assertEqual(umo_rows["u:1"].conversation_id, "cid-new")
        self.assertIn("u:2", umo_rows)

    def test_counts_only_message_events(self):
        db_path = self._build()
        rows = {r.umo: r for r in window_core.list_recent_conversations_sync(db_path)}
        self.assertEqual(rows["u:1"].event_count, 1)
        self.assertEqual(rows["u:1"].total_bytes, 3)

    def test_broken_db_returns_empty_list(self):
        tmp = self._tmp_dir("toolbox_v21_panel_")
        db_path = Path(tmp) / "broken.db"
        conn = sqlite3.connect(str(db_path))
        conn.execute("CREATE TABLE unrelated (id INTEGER)")
        conn.commit()
        conn.close()
        self.assertEqual(window_core.list_recent_conversations_sync(str(db_path)), [])


class TestPromptNoteStability(unittest.TestCase):
    """P1-1：注入文案不再随抽屉数量变化，保护前缀缓存。"""

    def test_note_identical_for_different_hidden_sets(self):
        small = [make_meta("pc_click", "device_ctrl")]
        big = [
            make_meta("pc_click", "device_ctrl"),
            make_meta("memory_search", "memory"),
            make_meta("git_status", "code_ops"),
            make_meta("manga_read", "media_music"),
        ]
        self.assertEqual(
            core.build_toolbox_prompt_note(small), core.build_toolbox_prompt_note(big)
        )

    def test_note_has_no_dynamic_counts(self):
        note = core.build_toolbox_prompt_note(
            [make_meta(f"bulk_{i}") for i in range(37)]
        )
        self.assertIn(core.TOOLBOX_PROMPT_MARKER, note)
        self.assertFalse(any(ch.isdigit() for ch in note), note)

    def test_note_is_order_independent(self):
        a = make_meta("pc_click", "device_ctrl")
        b = make_meta("memory_search", "memory")
        self.assertEqual(
            core.build_toolbox_prompt_note([a, b]),
            core.build_toolbox_prompt_note([b, a]),
        )

    def test_empty_hidden_returns_empty_note(self):
        self.assertEqual(core.build_toolbox_prompt_note([]), "")

    def test_pinned_line_is_sorted(self):
        note = core.build_toolbox_prompt_note(
            [make_meta("bulk_a")], pinned_targets=["z_tool", "a_tool"]
        )
        self.assertIn("a_tool、z_tool", note)


class TestSearchResultSlimming(unittest.TestCase):
    """P1-2：检索结果默认精简，full_schema 才返回完整定义。"""

    def _tools(self):
        params = {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "x" * 300,
                    "examples": ["a", "b"],
                },
                "limit": {"type": "integer", "default": 10},
                "tags": {
                    "type": "array",
                    "items": {
                        "type": "string",
                        "description": "y" * 200,
                        "enum": ["a", "b"],
                    },
                },
            },
            "required": ["query"],
            "additionalProperties": False,
        }
        return [make_meta("gh_search", "search_web", parameters=params, description="d" * 300)]

    def test_default_returns_compact_schema(self):
        res = core.search_hidden_tools(self._tools(), query="gh_search")
        self.assertEqual(res["schema_mode"], "compact")
        match = res["matches"][0]
        self.assertIn("parameters", match)
        params = match["parameters"]
        self.assertEqual(params["required"], ["query"])
        self.assertNotIn("additionalProperties", params)
        self.assertNotIn("examples", params["properties"]["query"])
        self.assertLessEqual(len(params["properties"]["query"]["description"]), 80)
        self.assertEqual(params["properties"]["tags"]["items"], {"type": "string"})
        self.assertLessEqual(len(match["description"]), 120)

    def test_full_schema_returns_original(self):
        original = self._tools()[0].parameters
        res = core.search_hidden_tools(
            self._tools(), query="gh_search", full_schema=True
        )
        self.assertEqual(res["schema_mode"], "full")
        self.assertEqual(res["matches"][0]["parameters"], original)

    def test_compact_is_smaller_than_full(self):
        compact = core.search_hidden_tools(self._tools(), query="gh_search")
        full = core.search_hidden_tools(
            self._tools(), query="gh_search", full_schema=True
        )
        self.assertLess(
            len(json.dumps(compact["matches"], ensure_ascii=False)),
            len(json.dumps(full["matches"], ensure_ascii=False)),
        )

    def test_limit_is_respected(self):
        tools = [make_meta(f"gh_tool_{i}", "search_web") for i in range(8)]
        res = core.search_hidden_tools(tools, query="gh_tool", limit=3)
        self.assertEqual(len(res["matches"]), 3)

    def test_index_mode_unchanged(self):
        res = core.search_hidden_tools(self._tools())
        self.assertEqual(res["mode"], "index")
        self.assertEqual(res["matches"], [])


class TestMaskUmo(unittest.TestCase):
    """P1-7：日志脱敏。"""

    def test_masks_middle_digits(self):
        self.assertEqual(
            core.mask_umo("aiocqhttp:FriendMessage:123456789"),
            "aiocqhttp:FriendMessage:*****6789",
        )

    def test_short_tail_unchanged(self):
        self.assertEqual(core.mask_umo("aiocqhttp:FriendMessage:12"), "aiocqhttp:FriendMessage:12")

    def test_non_standard_umo_unchanged(self):
        self.assertEqual(core.mask_umo("webchat"), "webchat")
        self.assertEqual(core.mask_umo(""), "")


class FakeConversationManager:
    def __init__(self, history: str):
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
class TestPluginLevelFixes(unittest.TestCase):
    """需要 AstrBot 运行时的插件层回归。"""

    def _make_plugin(self, config: dict | None = None, conv_mgr=None):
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

        # 每个用例使用独立的插件数据目录，避免换窗历史 / 账单跨用例串扰
        holder = tempfile.TemporaryDirectory(prefix="toolbox_v21_plugin_")
        self.addCleanup(holder.cleanup)
        os.environ["TOOLBOX_DATA_DIR"] = holder.name
        schema = json.loads((PLUGIN_DIR / "_conf_schema.json").read_text(encoding="utf-8"))
        config_obj = _FakeConfig(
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
        return plugin_main.ToolboxPlugin(FakeContext(), config_obj)

    def test_rollover_skipped_when_no_clean_turns(self):
        history = json.dumps(
            [{"role": "assistant", "content": "", "tool_calls": [{"id": "1"}]}]
        )
        mgr = FakeConversationManager(history)
        plugin = self._make_plugin(conv_mgr=mgr)
        stats = window_core.ConversationStats("cid-old", 700, 1024, 1.0, 60.0, persona_id="p1")
        new_cid, carried = asyncio.run(
            plugin._do_rollover("u:1", "cid-old", stats, "qq", "max_events")
        )
        self.assertEqual(new_cid, "cid-old")
        self.assertEqual(carried, 0)
        self.assertEqual(mgr.created, [])
        self.assertEqual(plugin.total_rollovers, 0)

    def test_rollover_allowed_when_configured(self):
        history = json.dumps(
            [{"role": "assistant", "content": "", "tool_calls": [{"id": "1"}]}]
        )
        mgr = FakeConversationManager(history)
        plugin = self._make_plugin(
            config={"auto_new_window": {"allow_empty_rollover": True}}, conv_mgr=mgr
        )
        stats = window_core.ConversationStats("cid-old", 700, 1024, 1.0, 60.0, persona_id="p1")
        new_cid, carried = asyncio.run(
            plugin._do_rollover("u:1", "cid-old", stats, "qq", "max_events")
        )
        self.assertEqual(new_cid, "cid-new")
        self.assertEqual(carried, 0)
        self.assertEqual(len(mgr.created), 1)

    def test_rollover_carries_clean_turns(self):
        history = json.dumps(
            [
                {"role": "user", "content": "你好"},
                {"role": "assistant", "content": "在的"},
            ]
        )
        mgr = FakeConversationManager(history)
        plugin = self._make_plugin(conv_mgr=mgr)
        stats = window_core.ConversationStats("cid-old", 700, 1024, 1.0, 60.0, persona_id="p1")
        new_cid, carried = asyncio.run(
            plugin._do_rollover("u:1", "cid-old", stats, "qq", "max_events")
        )
        self.assertEqual(new_cid, "cid-new")
        self.assertEqual(carried, 2)
        self.assertEqual(mgr.created[0]["persona_id"], "p1")

    def test_read_web_request_json_raises_without_context(self):
        with self.assertRaises(RuntimeError):
            asyncio.run(plugin_main._read_web_request_json())

    def test_empty_payload_is_rejected(self):
        plugin = self._make_plugin()
        with self.assertRaises(ValueError):
            plugin.apply_selection_update({})
        with self.assertRaises(ValueError):
            plugin.apply_settings_update({})

    def test_search_tool_passes_full_schema_flag(self):
        hidden = {
            "gh_search": make_meta(
                "gh_search",
                "search_web",
                parameters={
                    "type": "object",
                    "properties": {"q": {"type": "string", "description": "z" * 200}},
                    "required": ["q"],
                },
            )
        }
        tool = plugin_main._make_search_tool(hidden, default_limit=5)
        compact = json.loads(
            asyncio.run(tool.call(None, query="gh_search")).content[0].text
        )
        self.assertEqual(compact["schema_mode"], "compact")
        full = json.loads(
            asyncio.run(tool.call(None, query="gh_search", full_schema=True)).content[0].text
        )
        self.assertEqual(full["schema_mode"], "full")
        self.assertEqual(
            full["matches"][0]["parameters"]["properties"]["q"]["description"],
            "z" * 200,
        )

    def test_group_non_admin_is_denied(self):
        plugin = self._make_plugin()

        class GroupEvent:
            def is_private_chat(self):
                return False

            def is_admin(self):
                return False

        class AdminGroupEvent(GroupEvent):
            def is_admin(self):
                return True

        class PrivateEvent(GroupEvent):
            def is_private_chat(self):
                return True

        self.assertIsNotNone(plugin._deny_group_non_admin(GroupEvent()))
        self.assertIsNone(plugin._deny_group_non_admin(AdminGroupEvent()))
        self.assertIsNone(plugin._deny_group_non_admin(PrivateEvent()))

    def test_min_events_for_bytes_derives_from_threshold(self):
        self.assertEqual(plugin_main.ToolboxPlugin._min_events_for_bytes({}), 30)
        self.assertEqual(
            plugin_main.ToolboxPlugin._min_events_for_bytes({"max_events": 100}), 5
        )
        self.assertEqual(
            plugin_main.ToolboxPlugin._min_events_for_bytes({"max_events": 0}), 0
        )


class _FakeConfig(dict):
    def __init__(self, data: dict, schema: dict | None = None):
        super().__init__(data)
        self.schema = schema
        self.save_count = 0

    def save_config(self) -> None:
        self.save_count += 1


if __name__ == "__main__":
    unittest.main()
