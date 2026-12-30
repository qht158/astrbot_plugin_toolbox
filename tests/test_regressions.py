# -*- coding: utf-8 -*-
"""审计修复回归测试：状态一致性、边界判断、配置解析与模板安全。"""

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
_TMP_ROOT = tempfile.TemporaryDirectory(prefix="astrbot_toolbox_test_")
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


class FakeStar:
    def __init__(self, name: str, display_name: str = "", activated: bool = True):
        self.name = name
        self.display_name = display_name or name
        self.module_path = f"data.plugins.{name}.main"
        self.root_dir_name = name
        self.version = "1.0.0"
        self.desc = ""
        self.activated = activated
        self.reserved = False


class FakeTool:
    def __init__(self, name: str, description: str = "", **extra):
        self.name = name
        self.description = description
        self.parameters = {"type": "object", "properties": {}}
        for key, value in extra.items():
            setattr(self, key, value)


class FakeConfig(dict):
    def __init__(self, data: dict, schema: dict | None = None):
        super().__init__(data)
        self.schema = schema
        self.save_count = 0

    def save_config(self) -> None:
        self.save_count += 1


def make_tool(name: str, category: str = "code_ops") -> core.ToolMeta:
    return core.ToolMeta(
        name=name,
        description="说明",
        parameters={"type": "object", "properties": {}},
        bytes_size=100,
        category=category,
    )


class TestUmoWhitelistParsing(unittest.TestCase):
    def test_shared_parser_supports_chinese_separators(self):
        raw = "umoA、umoB；umoC，umoD\numoE"
        self.assertEqual(
            core.parse_umo_list(raw), ["umoA", "umoB", "umoC", "umoD", "umoE"]
        )
        root_cfg = {"scope_mode": "whitelist", "whitelist_umos": raw}
        for umo in ("umoA", "umoB", "umoC", "umoD", "umoE"):
            self.assertTrue(core.should_handle_session(umo, root_cfg))
        self.assertFalse(core.should_handle_session("umoX", root_cfg))

    def test_window_module_reuses_same_whitelist_rules(self):
        root_cfg = {
            "scope_mode": "whitelist",
            "whitelist_umos": "umoA、umoB；umoC，umoD",
        }
        wcfg = {"scope_mode": "inherit", "whitelist_umos": ""}
        for umo in ("umoA", "umoB", "umoC", "umoD"):
            self.assertTrue(
                window_core.should_handle_window_session(umo, True, wcfg, root_cfg)
            )
            self.assertTrue(core.should_handle_session(umo, root_cfg))
        self.assertFalse(
            window_core.should_handle_window_session("umoX", True, wcfg, root_cfg)
        )

        independent = {
            "scope_mode": "whitelist",
            "whitelist_umos": "u1、u2；u3，u4",
        }
        self.assertTrue(window_core.should_handle_window_session("u3", True, independent))
        self.assertFalse(window_core.should_handle_window_session("u5", True, independent))


class TestUtf8ByteStats(unittest.TestCase):
    def test_chinese_payload_counts_utf8_bytes(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "test_utf8.db"
            conn = sqlite3.connect(str(db_path))
            conn.execute(
                "CREATE TABLE conversations_v3 ("
                "id INTEGER PRIMARY KEY, conversation_id TEXT, created_at TEXT, "
                "updated_at TEXT, persona_id TEXT, platform_id TEXT, umo TEXT)"
            )
            conn.execute(
                "CREATE TABLE conversation_events ("
                "conversation_ref INTEGER, seq INTEGER, payload TEXT)"
            )
            now = datetime.now(timezone.utc)
            created = (now - timedelta(days=1)).isoformat()
            updated = (now - timedelta(minutes=10)).isoformat()
            conn.execute(
                "INSERT INTO conversations_v3 VALUES (1, 'cid-cn-1', ?, ?, 'p1', 'qq', 'u:cn')",
                (created, updated),
            )
            conn.execute("INSERT INTO conversation_events VALUES (1, 1, '中文')")
            conn.execute("INSERT INTO conversation_events VALUES (1, 2, 'abc')")
            conn.commit()
            conn.close()

            st, _ = window_core.query_conversation_stats_sync(str(db_path), "cid-cn-1")
            self.assertIsNotNone(st)
            self.assertEqual(st.event_count, 2)
            self.assertEqual(st.total_bytes, 9)  # '中文' = 6 字节，'abc' = 3 字节

            recent = window_core.list_recent_conversations_sync(str(db_path), limit=10)
            self.assertEqual(len(recent), 1)
            self.assertEqual(recent[0].total_bytes, 9)


class TestDiscoveryGhostSources(unittest.TestCase):
    def test_unregistered_observed_plugin_and_mcp_are_dropped(self):
        st_real = FakeStar("real_plugin", "真实插件")
        ghost_plugin = core.ToolMeta(
            name="ghost_tool",
            category="other",
            origin_type="plugin",
            origin_id="plugin:ghost_plugin",
            origin_name="ghost_plugin",
            origin_label="幽灵插件",
        )
        ghost_mcp = core.ToolMeta(
            name="ghost_mcp_tool",
            category="other",
            origin_type="mcp",
            origin_id="mcp:ghost_server",
            origin_name="ghost_server",
            origin_label="MCP · ghost_server",
        )
        real_dyn = core.ToolMeta(
            name="real_dyn_tool",
            category="other",
            origin_type="plugin",
            origin_id="plugin:real_plugin",
            origin_name="real_plugin",
            origin_label="真实插件",
        )
        sources, all_tools = discovery.discover_local_sources(
            stars_override=[st_real],
            registered_tools_override=[],
            mcp_servers_override=["real_mcp"],
            observed_tools={
                "ghost_tool": ghost_plugin,
                "ghost_mcp_tool": ghost_mcp,
                "real_dyn_tool": real_dyn,
            },
        )
        source_ids = [s.source_id for s in sources]
        tool_names = [t.name for t in all_tools]
        self.assertNotIn("plugin:ghost_plugin", source_ids)
        self.assertNotIn("mcp:ghost_server", source_ids)
        self.assertNotIn("ghost_tool", tool_names)
        self.assertNotIn("ghost_mcp_tool", tool_names)
        self.assertIn("plugin:real_plugin", source_ids)
        self.assertEqual(tool_names, ["real_dyn_tool"])


class TestInvalidCategorySearch(unittest.TestCase):
    def test_invalid_category_returns_empty_with_hints(self):
        tools = [
            make_tool("git_status", "code_ops"),
            make_tool("memory_add", "memory"),
        ]
        res = core.search_hidden_tools(tools, category="不存在的分类")
        self.assertEqual(res["matches"], [])
        self.assertEqual(res["invalid_category"], "不存在的分类")
        self.assertIn("未识别分类", res["error"])
        available = {item["category"] for item in res["available_categories"]}
        self.assertIn("code_ops", available)
        self.assertIn("memory", available)

        valid = core.search_hidden_tools(tools, category="代码")
        self.assertEqual([m["name"] for m in valid["matches"]], ["git_status"])


@unittest.skipUnless((PLUGIN_DIR / "data" / "t2i_templates").is_dir(), "t2i_templates not bundled")
class TestWindowScopeAndTemplates(unittest.TestCase):
    def test_t2i_templates_sanitize_marked_output(self):
        for name in (
            "base.html",
            "astrbot_powershell.html",
            "astrbot_vitepress.html",
        ):
            text = (PLUGIN_DIR / "data" / "t2i_templates" / name).read_text(encoding="utf-8")
            self.assertIn("function sanitizeRenderedHtml", text, name)
            self.assertIn("sanitizeRenderedHtml(marked.parse(source))", text, name)
            self.assertNotIn("contentElement.innerHTML = marked.parse(source);", text, name)
            self.assertIn('name.startsWith("on")', text, name)


@unittest.skipIf(plugin_main is None, "AstrBot runtime not on PYTHONPATH")
class TestPluginStateConsistency(unittest.TestCase):
    def _make_plugin(self, config: dict | None = None, tools: list | None = None):
        registered = list(tools or [])

        class FakeContext:
            def __init__(self):
                self.conversation_manager = None

            def register_web_api(self, *_args, **_kwargs):
                return None

            def get_llm_tool_manager(self):
                return SimpleNamespace(
                    get_registered_tools=lambda: list(registered),
                    mcp_server_runtime_view={},
                )

        # 每个用例使用独立的插件数据目录，避免换窗历史 / 账单跨用例串扰
        holder = tempfile.TemporaryDirectory(prefix="toolbox_reg_plugin_")
        self.addCleanup(holder.cleanup)
        os.environ["TOOLBOX_DATA_DIR"] = holder.name

        schema = json.loads((PLUGIN_DIR / "_conf_schema.json").read_text(encoding="utf-8"))
        cfg = FakeConfig(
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
        return plugin_main.ToolboxPlugin(FakeContext(), cfg), registered

    def test_slim_resets_stats_when_hidden_set_becomes_empty(self):
        def make_fn(name: str):
            return plugin_main.FunctionTool(
                name=name,
                description="",
                parameters={"type": "object", "properties": {}},
            )

        tools = [make_fn(f"bulk_{i}") for i in range(3)]
        plugin, _ = self._make_plugin(tools=tools)

        class FakeEvent:
            unified_msg_origin = "aiocqhttp:FriendMessage:100001"

        class FakeReq:
            def __init__(self):
                self.func_tool = plugin_main.ToolSet(
                    tools=[make_fn(f"bulk_{i}") for i in range(3)]
                )
                self.system_prompt = ""

        event = FakeEvent()
        req = FakeReq()
        asyncio.run(plugin.slim_tools_on_request(event, req))
        umo = event.unified_msg_origin
        self.assertIn(umo, plugin.last_stats)
        self.assertEqual(plugin.last_stats[umo]["hidden_count"], 3)
        self.assertIn(umo, plugin._last_hidden)

        plugin.pin_store.set_full_mode(umo, True)
        req2 = FakeReq()
        asyncio.run(plugin.slim_tools_on_request(event, req2))
        self.assertNotIn(umo, plugin._last_hidden)
        self.assertNotIn(umo, plugin.last_stats)

        overview = plugin.build_overview_payload(
            stars_override=[], registered_tools_override=tools
        )
        self.assertEqual(overview["session_stats"], [])

    def test_tools_list_recomputes_after_config_change(self):
        tools = [FakeTool("bulk_a"), FakeTool("bulk_b")]
        plugin, _ = self._make_plugin(tools=tools)
        plugin.refresh_discovered_sources(
            stars_override=[], registered_tools_override=tools
        )

        class FakeEvent:
            unified_msg_origin = "aiocqhttp:FriendMessage:100001"

            def plain_result(self, text):
                return text

        async def collect(category=""):
            return [item async for item in plugin.tools_list(FakeEvent(), category)]

        first = asyncio.run(collect())
        self.assertTrue(any("收纳 2 个工具" in str(item) for item in first), first)

        plugin.config["always_visible_patterns"] = "bulk_*"
        second = asyncio.run(collect())
        self.assertEqual(second, ["📭 当前没有隐藏在抽屉里的工具。"])

    def test_session_commands_clear_cached_stats(self):
        tools = [FakeTool("bulk_a"), FakeTool("bulk_b")]
        plugin, _ = self._make_plugin(tools=tools)
        umo = "aiocqhttp:FriendMessage:100001"
        plugin._last_hidden[umo] = [make_tool("bulk_a")]
        plugin.last_stats[umo] = {"hidden_count": 1}

        class FakeEvent:
            unified_msg_origin = umo

            def plain_result(self, text):
                return text

        async def collect(gen):
            return [item async for item in gen]

        first = asyncio.run(collect(plugin.tools_full(FakeEvent())))
        self.assertTrue(first)
        self.assertNotIn(umo, plugin._last_hidden)
        self.assertNotIn(umo, plugin.last_stats)

    def test_dashboard_marks_out_of_scope_window(self):
        plugin, _ = self._make_plugin(
            {
                "scope_mode": "whitelist",
                "whitelist_umos": "aiocqhttp:FriendMessage:u1",
            }
        )
        in_scope = window_core.ConversationStats(
            "cid-in-scope", 650, 1024, 1.0, 45.0,
            umo="aiocqhttp:FriendMessage:u1", platform_id="qq",
        )
        outside = window_core.ConversationStats(
            "cid-out-side", 650, 1024, 1.0, 45.0,
            umo="aiocqhttp:FriendMessage:u2", platform_id="qq",
        )
        overview = plugin.build_overview_payload(
            conversations=[in_scope, outside],
            stars_override=[],
            registered_tools_override=[],
        )
        rows = {row["umo"]: row for row in overview["windows"]}
        self.assertTrue(rows["aiocqhttp:FriendMessage:u1"]["should_rollover"])
        self.assertFalse(rows["aiocqhttp:FriendMessage:u2"]["should_rollover"])
        self.assertEqual(rows["aiocqhttp:FriendMessage:u2"]["status_reason"], "out_of_scope")

    def test_overview_uses_cache_until_rescan(self):
        t1 = FakeTool("demo_ping")
        plugin, registered = self._make_plugin(tools=[t1])
        first = plugin.build_overview_payload(rescan=True)
        self.assertEqual(first["summary"]["total_tools"], 1)
        first_scan_time = plugin._last_scan_time

        registered.append(FakeTool("demo_echo"))
        second = plugin.build_overview_payload(rescan=False)
        self.assertEqual(second["summary"]["total_tools"], 1)
        self.assertEqual(plugin._last_scan_time, first_scan_time)

        third = plugin.build_overview_payload(rescan=True)
        self.assertEqual(third["summary"]["total_tools"], 2)


if __name__ == "__main__":
    unittest.main()
