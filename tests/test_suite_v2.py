# -*- coding: utf-8 -*-
"""v2.0 综合测试：本地插件/MCP 自动扫描、自动开新窗模块、WebUI 后端接口与资源规范校验。"""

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

import discovery
import window_core


class FakeStar:
    def __init__(
        self,
        name: str,
        display_name: str = "",
        module_path: str = "",
        root_dir_name: str = "",
        version: str = "1.0.0",
        desc: str = "",
        activated: bool = True,
        reserved: bool = False,
    ):
        self.name = name
        self.display_name = display_name
        self.module_path = module_path or f"data.plugins.{name}.main"
        self.root_dir_name = root_dir_name or name
        self.version = version
        self.desc = desc
        self.activated = activated
        self.reserved = reserved


class FakeTool:
    def __init__(
        self,
        name: str,
        description: str = "",
        handler_module_path: str | None = None,
        mcp_server_name: str | None = None,
        parameters: dict | None = None,
    ):
        self.name = name
        self.description = description
        self.handler_module_path = handler_module_path
        if mcp_server_name is not None:
            self.mcp_server_name = mcp_server_name
        self.parameters = parameters or {"type": "object", "properties": {}}


class FakeConfig(dict):
    def __init__(self, data: dict, schema: dict | None = None):
        super().__init__(data)
        self.schema = schema
        self.save_count = 0

    def save_config(self) -> None:
        self.save_count += 1


class TestDiscoveryAndDynamicSchema(unittest.TestCase):
    def test_discover_plugins_mcp_and_observed_tools(self):
        st_weather = FakeStar("weather_plugin", "天气查询插件", desc="查实时天气")
        st_self = FakeStar("astrbot_plugin_toolbox", "按需工具箱")
        st_dyn = FakeStar("dynamic_plugin", "动态注入插件", desc="请求期挂载工具")

        t_weather = FakeTool(
            "get_weather",
            "查询天气",
            handler_module_path="data.plugins.weather_plugin.main",
        )
        t_mcp = FakeTool(
            "gh_create_issue",
            "创建 Issue",
            mcp_server_name="github",
        )
        obs_dyn = discovery.ToolMeta(
            name="dyn_secret_tool",
            description="动态工具",
            category="other",
            origin_type="plugin",
            origin_id="plugin:dynamic_plugin",
            origin_name="dynamic_plugin",
            origin_label="动态注入插件",
            bytes_size=300,
        )

        sources, all_tools = discovery.discover_local_sources(
            stars_override=[st_weather, st_self, st_dyn],
            registered_tools_override=[t_weather, t_mcp],
            mcp_servers_override=["github", "empty_mcp"],
            observed_tools={"dyn_secret_tool": obs_dyn},
        )

        source_ids = [s.source_id for s in sources]
        self.assertNotIn("plugin:astrbot_plugin_toolbox", source_ids)
        self.assertIn("plugin:weather_plugin", source_ids)
        self.assertIn("plugin:dynamic_plugin", source_ids)
        self.assertIn("mcp:github", source_ids)
        self.assertIn("mcp:empty_mcp", source_ids)
        self.assertEqual(len(all_tools), 3)

        # 验证动态 Schema 选项回写
        schema = json.loads((PLUGIN_DIR / "_conf_schema.json").read_text(encoding="utf-8"))
        cfg = FakeConfig({}, schema=schema)
        self.assertTrue(discovery.sync_dynamic_schema_options(cfg, sources))
        vis_opts = cfg.schema["always_visible_sources"]["options"]
        vis_labels = cfg.schema["always_visible_sources"]["labels"]
        self.assertEqual(len(vis_opts), len(vis_labels))
        self.assertIn("plugin:weather_plugin", vis_opts)
        self.assertIn("mcp:github", vis_opts)

    def test_inactive_plugins_and_mcp_are_filtered_by_default(self):
        st_on = FakeStar("active_plug", "已启用插件", activated=True)
        st_off = FakeStar("disabled_plug", "未启用插件", activated=False)

        t_on = FakeTool(
            "active_tool",
            "启用工具",
            handler_module_path="data.plugins.active_plug.main",
        )
        t_off_reg = FakeTool(
            "disabled_reg_tool",
            "停用残留注册工具",
            handler_module_path="data.plugins.disabled_plug.main",
        )
        obs_off = discovery.ToolMeta(
            name="disabled_dyn_tool",
            description="停用残留动态工具",
            category="other",
            origin_type="plugin",
            origin_id="plugin:disabled_plug",
            origin_name="disabled_plug",
            origin_label="未启用插件",
            bytes_size=200,
        )

        class FakeToolMgr:
            mcp_server_runtime_view = {"mcp_on": {"active": True}, "mcp_off": {"active": False}}

            def load_mcp_config(self):
                return {
                    "mcpServers": {
                        "mcp_on": {"active": True},
                        "mcp_off": {"active": False},
                    }
                }

            def get_registered_tools(self):
                return [t_on, t_off_reg]

        fake_ctx = SimpleNamespace(get_llm_tool_manager=lambda: FakeToolMgr())

        sources, all_tools = discovery.discover_local_sources(
            fake_ctx,
            stars_override=[st_on, st_off],
            observed_tools={"disabled_dyn_tool": obs_off},
        )
        sids = [s.source_id for s in sources]
        tnames = [t.name for t in all_tools]
        self.assertIn("plugin:active_plug", sids)
        self.assertIn("mcp:mcp_on", sids)
        self.assertNotIn("plugin:disabled_plug", sids)
        self.assertNotIn("mcp:mcp_off", sids)
        self.assertEqual(tnames, ["active_tool"])

        # 显式 include_inactive=True 时仍可查询
        sources_all, _ = discovery.discover_local_sources(
            fake_ctx,
            stars_override=[st_on, st_off],
            include_inactive=True,
        )
        self.assertIn("plugin:disabled_plug", [s.source_id for s in sources_all])
        self.assertIn("mcp:mcp_off", [s.source_id for s in sources_all])


class TestWindowCoreAndSQLite(unittest.TestCase):
    def test_rollover_rules(self):
        cfg = dict(window_core.DEFAULT_WINDOW_CONFIG)
        # 未超阈值
        st_ok = window_core.ConversationStats("cid1", 100, 1024 * 1024, 1.0, 5.0)
        self.assertEqual(window_core.evaluate_rollover(st_ok, cfg), (False, ""))

        # 达软阈值但未空闲
        st_wait = window_core.ConversationStats("cid2", 650, 1024 * 1024, 1.0, 5.0)
        should, reason = window_core.evaluate_rollover(st_wait, cfg)
        self.assertFalse(should)
        self.assertTrue(reason.startswith("waiting_idle:"))

        # 达软阈值且已空闲
        st_soft = window_core.ConversationStats("cid3", 650, 1024 * 1024, 1.0, 45.0)
        self.assertEqual(window_core.evaluate_rollover(st_soft, cfg), (True, "max_events"))

        # 达硬上限无视空闲
        st_hard = window_core.ConversationStats("cid4", 1200, 1024 * 1024, 1.0, 0.5)
        self.assertEqual(window_core.evaluate_rollover(st_hard, cfg), (True, "hard_max_events"))

    def test_inherit_scope_mode(self):
        root_cfg = {"scope_mode": "whitelist", "whitelist_umos": "u1, u2"}
        wcfg = {"scope_mode": "inherit", "whitelist_umos": ""}
        self.assertTrue(window_core.should_handle_window_session("u1", True, wcfg, root_cfg))
        self.assertFalse(window_core.should_handle_window_session("u3", True, wcfg, root_cfg))

        wcfg_priv = {"scope_mode": "private_only"}
        self.assertTrue(window_core.should_handle_window_session("u3", True, wcfg_priv, root_cfg))
        self.assertFalse(window_core.should_handle_window_session("g1", False, wcfg_priv, root_cfg))

    def test_extract_clean_recent_turns(self):
        history = [
            {"role": "assistant", "content": "孤立开头"},
            {"role": "user", "content": "你好"},
            {"role": "assistant", "content": "", "tool_calls": [{"id": "1"}]},
            {"role": "assistant", "content": [{"type": "text", "text": "你好呀"}]},
            {"role": "user", "content": "A" * 50},
            {"role": "assistant", "content": "收到"},
            {"role": "user", "content": "末尾未回复"},
        ]
        turns = window_core.extract_clean_recent_turns(history, carry_turns=2, max_chars_per_msg=20)
        self.assertEqual(len(turns), 4)
        self.assertEqual(turns[0]["role"], "user")
        self.assertEqual(turns[-1]["role"], "assistant")
        self.assertTrue(turns[2]["content"].endswith("...[已截断]"))

    def test_sqlite_readonly_queries(self):
        for col_name in ("umo", "user_id"):
            with tempfile.TemporaryDirectory() as tmp:
                db_path = Path(tmp) / f"test_v4_{col_name}.db"
                conn = sqlite3.connect(str(db_path))
                conn.execute(
                    "CREATE TABLE conversations_v3 ("
                    "id INTEGER PRIMARY KEY, conversation_id TEXT, created_at TEXT, "
                    f"updated_at TEXT, persona_id TEXT, platform_id TEXT, {col_name} TEXT)"
                )
                conn.execute(
                    "CREATE TABLE conversation_events ("
                    "conversation_ref INTEGER, seq INTEGER, payload TEXT)"
                )
                now = datetime.now(timezone.utc)
                created = (now - timedelta(days=2)).isoformat()
                updated = (now - timedelta(minutes=45)).isoformat()
                conn.execute(
                    "INSERT INTO conversations_v3 VALUES (1, 'cid-abc-1234', ?, ?, 'p1', 'qq', 'u:100')",
                    (created, updated),
                )
                conn.execute("INSERT INTO conversation_events VALUES (1, 1, 'hello')")
                conn.execute("INSERT INTO conversation_events VALUES (1, 2, 'world!')")
                conn.commit()
                conn.close()

                st, plat = window_core.query_conversation_stats_sync(str(db_path), "cid-abc-1234")
                self.assertIsNotNone(st)
                self.assertEqual(plat, "qq")
                self.assertEqual(st.umo, "u:100")
                self.assertEqual(st.event_count, 2)
                self.assertEqual(st.total_bytes, 11)
                self.assertGreater(st.idle_minutes, 40)

                recent = window_core.list_recent_conversations_sync(str(db_path), limit=10)
                self.assertEqual(len(recent), 1)
                self.assertEqual(recent[0].umo, "u:100")


class TestPluginIntegrationAndAssets(unittest.TestCase):
    def test_schema_metadata_and_view_html_valid(self):
        schema_path = PLUGIN_DIR / "_conf_schema.json"
        schema = json.loads(schema_path.read_text(encoding="utf-8"))
        for key in (
            "enabled",
            "scope_mode",
            "always_visible_sources",
            "always_hidden_sources",
            "always_visible_patterns",
            "always_hidden_patterns",
            "auto_new_window",
        ):
            self.assertIn(key, schema)
        self.assertEqual(schema["auto_new_window"]["type"], "object")
        self.assertIn("max_events", schema["auto_new_window"]["items"])

        meta_text = (PLUGIN_DIR / "metadata.yaml").read_text(encoding="utf-8")
        self.assertIn("version: 2.2.0", meta_text)
        self.assertIn("author: qht158", meta_text)
        self.assertIn("name: dashboard", meta_text)
        self.assertIn("target: plugin_page", meta_text)

        html_path = PLUGIN_DIR / "views" / "dashboard" / "index.html"
        self.assertTrue(html_path.is_file())
        html = html_path.read_text(encoding="utf-8")
        self.assertIn('/api/plugin/page/bridge-sdk.js', html)
        self.assertIn('bridge.apiGet("overview"', html)
        self.assertIn('bridge.apiPost("save_selection"', html)
        self.assertIn('bridge.apiPost("save_settings"', html)
        self.assertIn('bridge.apiPost("window_rollover"', html)
        self.assertIn(".source-grid", html)
        self.assertIn("grid-column: 1 / -1", html)
        self.assertIn("no-tools-group", html)
        self.assertIn("s.activated !== false", html)
        self.assertIn("winAdapterPills", html)
        self.assertIn(".win-grid", html)
        self.assertIn("details.win-group", html)

    def test_plugin_backend_apis_when_astrbot_installed(self):
        try:
            import main as plugin_main
        except ImportError:
            self.skipTest("AstrBot runtime not on PYTHONPATH")

        registered_routes = []

        class FakeContext:
            def __init__(self):
                self.conversation_manager = None

            def register_web_api(self, route, handler, methods, desc):
                registered_routes.append((route, methods))

            def get_llm_tool_manager(self):
                return SimpleNamespace(get_registered_tools=lambda: [], mcp_server_runtime_view={})

        schema = json.loads((PLUGIN_DIR / "_conf_schema.json").read_text(encoding="utf-8"))
        # 独立插件数据目录，避免持久化状态跨用例串扰
        holder = tempfile.TemporaryDirectory(prefix="toolbox_v2_plugin_")
        self.addCleanup(holder.cleanup)
        os.environ["TOOLBOX_DATA_DIR"] = holder.name
        cfg = FakeConfig({"enabled": True, "skip_redundant_tool_validation": False}, schema=schema)
        plugin = plugin_main.ToolboxPlugin(FakeContext(), cfg)

        route_map = {r: m for r, m in registered_routes}
        self.assertEqual(route_map["/astrbot_plugin_toolbox/overview"], ["GET"])
        self.assertEqual(route_map["/astrbot_plugin_toolbox/rescan"], ["POST"])
        self.assertEqual(route_map["/astrbot_plugin_toolbox/save_selection"], ["POST"])
        self.assertEqual(route_map["/astrbot_plugin_toolbox/save_settings"], ["POST"])
        self.assertEqual(route_map["/astrbot_plugin_toolbox/window_rollover"], ["POST"])
        self.assertEqual(route_map["/astrbot_plugin_toolbox/session_action"], ["POST"])

        st_demo = FakeStar("demo_plug", "示例插件")
        t_demo = FakeTool("demo_ping", "测试工具", handler_module_path="data.plugins.demo_plug.main")
        sample_convs = [
            window_core.ConversationStats(
                conversation_id="cid-11112222",
                event_count=50,
                total_bytes=102400,
                age_days=1.2,
                idle_minutes=15.0,
                umo="qq_bot:FriendMessage:100001",
                platform_id="qq_bot",
            ),
            window_core.ConversationStats(
                conversation_id="cid-33334444",
                event_count=120,
                total_bytes=204800,
                age_days=2.5,
                idle_minutes=40.0,
                umo="tg_bot:GroupMessage:group_42",
                platform_id="unknown",
            ),
        ]
        overview = plugin.build_overview_payload(
            conversations=sample_convs,
            stars_override=[st_demo],
            registered_tools_override=[t_demo],
        )
        self.assertEqual(overview["summary"]["plugin_count"], 1)
        self.assertEqual(overview["summary"]["total_tools"], 1)
        self.assertEqual(len(overview["windows"]), 2)
        self.assertEqual(overview["windows"][0]["adapter"], "qq_bot")
        self.assertEqual(overview["windows"][0]["chat_type"], "private")
        self.assertEqual(overview["windows"][0]["target_id"], "100001")
        self.assertEqual(overview["windows"][1]["adapter"], "tg_bot")
        self.assertEqual(overview["windows"][1]["chat_type"], "group")
        self.assertEqual(overview["windows"][1]["target_id"], "group_42")

        updated = plugin.apply_selection_update(
            {
                "always_visible_sources": ["plugin:demo_plug"],
                "always_hidden_sources": [],
                "always_visible_patterns": ["custom_tool"],
                "always_hidden_patterns": [],
            }
        )
        self.assertEqual(cfg["always_visible_sources"], ["plugin:demo_plug"])
        self.assertEqual(cfg["always_visible_patterns"], "custom_tool")
        self.assertEqual(cfg.save_count, 1)
        self.assertEqual(updated["toolbox_config"]["always_visible_sources"], ["plugin:demo_plug"])

        plugin.apply_settings_update(
            {
                "toolbox": {"min_tools_to_activate": 20, "skip_redundant_tool_validation": True},
                "auto_new_window": {"enabled": False, "max_events": 800, "carry_recent_turns": 6},
            }
        )
        self.assertEqual(cfg["min_tools_to_activate"], 20)
        self.assertTrue(plugin._validation_cache_enabled)
        self.assertFalse(cfg["auto_new_window"]["enabled"])
        self.assertEqual(cfg["auto_new_window"]["max_events"], 800)

        asyncio.run(plugin.terminate())
        self.assertFalse(plugin._validation_cache_enabled)


if __name__ == "__main__":
    unittest.main()
