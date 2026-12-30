# -*- coding: utf-8 -*-
"""审计测试缺口补齐：元工具执行链路、归属解析、换窗主流程、只读 SQL 兜底与并发隔离。

可直接复制到插件的 ``tests/`` 目录下运行；也可通过 ``PYTHONPATH`` 指向插件源码目录，
对本文件做只读回归验证（不会在插件目录写入任何文件）。
"""

from __future__ import annotations

import asyncio
import atexit
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import types
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

# 测试期间把 AstrBot 根目录指向临时目录，避免触碰真实数据目录。
_TMP_ROOT_OBJ = tempfile.TemporaryDirectory(prefix="toolbox_audit_gap_test_")
_TMP_ROOT = _TMP_ROOT_OBJ.name
atexit.register(_TMP_ROOT_OBJ.cleanup)
os.environ["ASTRBOT_ROOT"] = _TMP_ROOT

_HERE = Path(__file__).resolve().parent
_PLUGIN_DIR = _HERE.parent
if (_PLUGIN_DIR / "core.py").is_file():
    sys.path.insert(0, str(_PLUGIN_DIR))

import core  # noqa: E402
import discovery  # noqa: E402
import window_core  # noqa: E402

try:
    import main as plugin_main  # noqa: E402
except ImportError:  # pragma: no cover - 无 AstrBot 运行时
    plugin_main = None


def _schema_path() -> Path:
    return Path(core.__file__).resolve().parent / "_conf_schema.json"


def _make_meta(name: str, category: str = "code_ops", **kwargs) -> core.ToolMeta:
    params = kwargs.pop("parameters", {"type": "object", "properties": {}})
    return core.ToolMeta(
        name=name,
        description=kwargs.pop("description", "说明"),
        parameters=params,
        bytes_size=kwargs.pop("bytes_size", 100),
        category=category,
        **kwargs,
    )


def _iso(delta_minutes: float = 0.0, delta_days: float = 0.0) -> str:
    return (
        datetime.now(timezone.utc) + timedelta(minutes=delta_minutes, days=delta_days)
    ).isoformat()


def _create_conv_table(conn: sqlite3.Connection) -> None:
    conn.execute(
        "CREATE TABLE conversations_v3 ("
        "id INTEGER PRIMARY KEY, conversation_id TEXT, created_at TEXT, "
        "updated_at TEXT, persona_id TEXT, platform_id TEXT, umo TEXT)"
    )


def _create_events_table(conn: sqlite3.Connection) -> None:
    conn.execute(
        "CREATE TABLE conversation_events ("
        "conversation_ref INTEGER, seq INTEGER, type TEXT, payload TEXT)"
    )


def _create_preferences_table(conn: sqlite3.Connection) -> None:
    conn.execute(
        "CREATE TABLE preferences ("
        "id INTEGER PRIMARY KEY, scope TEXT, scope_id TEXT, key TEXT, value TEXT)"
    )


# ---------------------------------------------------------------------------
# 归属解析与框架关键工具
# ---------------------------------------------------------------------------


class TestAuditGapToolOrigin(unittest.TestCase):
    """resource_ref 与 _PermissionGuardedTool 包装器的归属解析。"""

    def test_resolve_origin_from_resource_ref(self):
        tool = SimpleNamespace(
            name="mcp__github__create_issue",
            resource_ref=SimpleNamespace(source="mcp", source_id="github"),
        )
        self.assertEqual(
            discovery.resolve_tool_origin(tool),
            ("mcp", "mcp:github", "github", "MCP · github"),
        )

    def test_resolve_origin_unwraps_permission_guard(self):
        try:
            import mcp.types as mcp_types
            from astrbot.core.agent.mcp_client import MCPTool
            from astrbot.core.provider.func_tool_manager import _PermissionGuardedTool
        except ImportError:
            self.skipTest("AstrBot 运行时不可用，跳过真实包装器测试")

        raw = MCPTool(
            mcp_tool=mcp_types.Tool(
                name="create_issue",
                description="创建 issue",
                inputSchema={"type": "object", "properties": {}},
            ),
            mcp_client=object(),
            mcp_server_name="github",
        )
        guarded = _PermissionGuardedTool(raw, None)
        self.assertFalse(hasattr(guarded, "mcp_server_name"))
        self.assertEqual(
            discovery.resolve_tool_origin(guarded),
            ("mcp", "mcp:github", "github", "MCP · github"),
        )

    def test_resolve_origin_wrapper_fallback_without_resource_ref(self):
        raw = SimpleNamespace(
            name="mcp__notion__search",
            mcp_server_name="notion",
            description="d",
            parameters={"type": "object", "properties": {}},
        )
        guarded = SimpleNamespace(
            name=raw.name,
            description=raw.description,
            parameters=raw.parameters,
            handler_module_path=None,
            _wrapped=raw,
        )
        self.assertEqual(
            discovery.resolve_tool_origin(guarded),
            ("mcp", "mcp:notion", "notion", "MCP · notion"),
        )


class TestAuditGapFrameworkTools(unittest.TestCase):
    """框架关键工具永不被隐藏。"""

    def test_framework_critical_tools_always_visible(self):
        hostile_cfg = {
            "enabled": True,
            "always_hidden_patterns": "*",
            "always_visible_patterns": "",
            "always_hidden_sources": ["plugin:*", "builtin:astrbot"],
        }
        for name in ("astrbot_file_read_tool", "send_message_to_user"):
            vis, reason = core.explain_tool_visibility(
                _make_meta(name), config=hostile_cfg
            )
            self.assertTrue(vis, name)
            self.assertEqual(reason, "framework", name)

        tools = [
            _make_meta("astrbot_file_read_tool"),
            _make_meta("send_message_to_user"),
            _make_meta("bulk_a"),
            _make_meta("bulk_b"),
        ]
        visible, hidden = core.partition_tools(
            tools,
            config={
                "enabled": True,
                "min_tools_to_activate": 1,
                "always_visible_patterns": "",
                "always_hidden_patterns": "*",
            },
        )
        visible_names = {t.name for t in visible}
        hidden_names = {t.name for t in hidden}
        self.assertIn("astrbot_file_read_tool", visible_names)
        self.assertIn("send_message_to_user", visible_names)
        self.assertEqual(hidden_names, {"bulk_a", "bulk_b"})


# ---------------------------------------------------------------------------
# 元工具执行链路
# ---------------------------------------------------------------------------


def _fake_run_context():
    event = SimpleNamespace(get_result=lambda: None, unified_msg_origin="u:test")
    return SimpleNamespace(
        tool_call_timeout=30,
        context=SimpleNamespace(event=event),
    )


def _make_target_tool(
    name: str,
    *,
    result_text: str = "ok",
    error: Exception | None = None,
    captured: list | None = None,
    schema: dict | None = None,
):
    class _Target(plugin_main.FunctionTool):
        async def call(self, context, **kwargs):
            if captured is not None:
                captured.append(dict(kwargs))
            if error is not None:
                raise error
            return plugin_main._text_result(result_text)

    return _Target(
        name=name,
        description="测试目标工具",
        parameters=schema
        or {"type": "object", "properties": {"x": {"type": "string"}}},
        handler=None,
    )


@unittest.skipIf(plugin_main is None, "AstrBot runtime not on PYTHONPATH")
class TestAuditGapMetaTools(unittest.TestCase):
    """ToolboxCallTool 递归拒绝、可见工具回退、候选建议与异常捕获。"""

    def test_call_tool_rejects_meta_recursion(self):
        call_tool = plugin_main._make_call_tool({}, {})
        for meta_name in ("toolbox_search", "toolbox_call"):
            result = asyncio.run(
                call_tool.call(_fake_run_context(), name=meta_name, arguments={})
            )
            text = result.content[0].text
            self.assertIn("不允许通过 toolbox_call 递归调用", text)
            self.assertIn(meta_name, text)

    def test_call_tool_fallback_to_visible(self):
        captured: list = []
        called: list = []
        target = _make_target_tool(
            "visible_calc",
            result_text="可见工具执行成功",
            captured=captured,
            schema={
                "type": "object",
                "properties": {"x": {"type": "integer"}},
            },
        )
        meta = _make_meta("visible_calc")
        call_tool = plugin_main._make_call_tool(
            {}, {"visible_calc": (meta, target)}, on_call=called.append
        )
        result = asyncio.run(
            call_tool.call(
                _fake_run_context(),
                name="visible_calc",
                arguments='{"x": "7"}',
            )
        )
        self.assertIn("可见工具执行成功", result.content[0].text)
        self.assertEqual(captured, [{"x": 7}])
        self.assertEqual(called, ["visible_calc"])

    def test_call_tool_unknown_name_suggests_close_matches(self):
        hidden = {
            "create_issue": (
                _make_meta("create_issue"),
                _make_target_tool("create_issue"),
            )
        }
        call_tool = plugin_main._make_call_tool(hidden, {})
        result = asyncio.run(
            call_tool.call(
                _fake_run_context(), name="creat_issue", arguments={}
            )
        )
        text = result.content[0].text
        self.assertIn("未找到工具", text)
        self.assertIn("你是否想找", text)
        self.assertIn("create_issue", text)

    def test_call_tool_swallows_executor_exception(self):
        hidden = {
            "bad_tool": (
                _make_meta("bad_tool"),
                _make_target_tool(
                    "bad_tool", error=RuntimeError("executor exploded")
                ),
            )
        }
        call_tool = plugin_main._make_call_tool(hidden, {})
        result = asyncio.run(
            call_tool.call(_fake_run_context(), name="bad_tool", arguments={})
        )
        text = result.content[0].text
        self.assertIn("执行工具 `bad_tool` 时出错", text)
        self.assertIsInstance(result, plugin_main.mcp.types.CallToolResult)

    def test_call_tool_missing_name_returns_hint(self):
        call_tool = plugin_main._make_call_tool({}, {})
        result = asyncio.run(call_tool.call(_fake_run_context(), arguments={}))
        self.assertIn("缺少工具名", result.content[0].text)

    def test_search_tool_returns_matches_with_hint(self):
        hidden = {
            "gh_search": _make_meta(
                "gh_search",
                "search_web",
                description="搜索 GitHub",
                parameters={
                    "type": "object",
                    "properties": {"q": {"type": "string"}},
                    "required": ["q"],
                },
            )
        }
        search_tool = plugin_main._make_search_tool(hidden, default_limit=5)
        result = asyncio.run(
            search_tool.call(_fake_run_context(), query="gh_search")
        )
        payload = json.loads(result.content[0].text)
        self.assertEqual(payload["mode"], "search")
        self.assertEqual(payload["matches"][0]["name"], "gh_search")
        self.assertIn("hint", payload)


# ---------------------------------------------------------------------------
# 换窗主流程
# ---------------------------------------------------------------------------


class _AuditConversationManager:
    def __init__(self, history, current_cid: str = "cid-old"):
        self.history = history
        self.current_cid = current_cid
        self.created: list[dict] = []

    async def get_conversation(self, umo: str, cid: str):
        return SimpleNamespace(history=self.history, persona_id="p1")

    async def new_conversation(self, umo: str, **kwargs):
        self.created.append({"umo": umo, **kwargs})
        self.current_cid = "cid-new"
        return "cid-new"

    async def get_curr_conversation_id(self, umo: str):
        return self.current_cid


class _AuditConfig(dict):
    def __init__(self, data: dict, schema: dict | None = None):
        super().__init__(data)
        self.schema = schema
        self.save_count = 0

    def save_config(self) -> None:
        self.save_count += 1


def _make_audit_plugin(conv_mgr=None, tools=None, config=None):
    registered = list(tools or [])

    class _FakeContext:
        def __init__(self):
            self.conversation_manager = conv_mgr

        def register_web_api(self, *_args, **_kwargs):
            return None

        def get_llm_tool_manager(self):
            return SimpleNamespace(
                get_registered_tools=lambda: list(registered),
                mcp_server_runtime_view={},
            )

    schema = json.loads(_schema_path().read_text(encoding="utf-8"))
    base = {
        "enabled": True,
        "skip_redundant_tool_validation": False,
        "min_tools_to_activate": 1,
        "always_visible_patterns": "",
        "always_hidden_patterns": "",
        "log_details": False,
    }
    if config:
        base.update(config)
    data_tmp = tempfile.TemporaryDirectory(prefix="toolbox_audit_data_")
    atexit.register(data_tmp.cleanup)
    with mock.patch.dict(os.environ, {"TOOLBOX_DATA_DIR": data_tmp.name}):
        return plugin_main.ToolboxPlugin(_FakeContext(), _AuditConfig(base, schema=schema))


@unittest.skipIf(plugin_main is None, "AstrBot runtime not on PYTHONPATH")
class TestAuditGapRollover(unittest.TestCase):
    """换窗主流程：人设保留、空窗保护与同会话锁防双切。"""

    def test_do_rollover_keeps_persona(self):
        history = json.dumps(
            [
                {"role": "user", "content": "你好"},
                {"role": "assistant", "content": "在的"},
            ]
        )
        mgr = _AuditConversationManager(history)
        plugin = _make_audit_plugin(conv_mgr=mgr)
        stats = window_core.ConversationStats(
            "cid-old", 700, 2048, 1.0, 60.0, persona_id="persona-xyz", umo="u:1"
        )
        new_cid, carried = asyncio.run(
            plugin._do_rollover("u:1", "cid-old", stats, "qq", "max_events")
        )
        self.assertEqual(new_cid, "cid-new")
        self.assertEqual(carried, 2)
        self.assertEqual(len(mgr.created), 1)
        self.assertEqual(mgr.created[0]["persona_id"], "persona-xyz")
        self.assertEqual(mgr.created[0]["platform_id"], "qq")
        self.assertTrue(mgr.created[0]["content"])
        self.assertEqual(plugin.total_rollovers, 1)

    def test_do_rollover_aborts_when_no_carried_turns(self):
        history = json.dumps(
            [{"role": "assistant", "content": "", "tool_calls": [{"id": "1"}]}]
        )
        mgr = _AuditConversationManager(history)
        plugin = _make_audit_plugin(
            conv_mgr=mgr,
            config={"auto_new_window": {"allow_empty_rollover": False}},
        )
        stats = window_core.ConversationStats(
            "cid-old", 700, 2048, 1.0, 60.0, persona_id="p1", umo="u:1"
        )
        new_cid, carried = asyncio.run(
            plugin._do_rollover("u:1", "cid-old", stats, "qq", "max_events")
        )
        self.assertEqual((new_cid, carried), ("cid-old", 0))
        self.assertEqual(mgr.created, [])
        self.assertEqual(plugin.total_rollovers, 0)

    def test_rollover_lock_prevents_double_switch(self):
        calls: list[str] = []

        async def scenario():
            mgr = _AuditConversationManager(
                json.dumps(
                    [
                        {"role": "user", "content": "你好"},
                        {"role": "assistant", "content": "在的"},
                    ]
                ),
                current_cid="cid-old",
            )
            plugin = _make_audit_plugin(conv_mgr=mgr)
            stats = window_core.ConversationStats(
                "cid-old", 700, 2048, 1.0, 60.0, persona_id="p1", umo="u:1"
            )

            async def fake_load(cid):
                if cid == "cid-old":
                    return stats, "qq"
                return None, None

            async def fake_do(umo, cid, st, platform_id, reason):
                calls.append(cid)
                await asyncio.sleep(0.05)
                mgr.current_cid = "cid-new"
                return "cid-new", 2

            plugin._load_window_stats = fake_load
            plugin._do_rollover = fake_do

            class _Event:
                unified_msg_origin = "u:1"

                def get_message_str(self):
                    return "继续聊"

                def is_private_chat(self):
                    return True

            event = _Event()
            await asyncio.gather(
                plugin.on_inbound_message_rollover(event),
                plugin.on_inbound_message_rollover(event),
            )
            return plugin, calls

        plugin, calls = asyncio.run(scenario())
        self.assertEqual(calls, ["cid-old"])
        self.assertEqual(plugin.total_rollovers, 0)  # 假 _do_rollover 未累加计数


# ---------------------------------------------------------------------------
# 只读 SQL 兜底与统计口径
# ---------------------------------------------------------------------------


class TestAuditGapSql(unittest.TestCase):
    def _temp_dir(self):
        tmp = tempfile.TemporaryDirectory(prefix="toolbox_audit_sql_")
        self.addCleanup(tmp.cleanup)
        return Path(tmp.name)

    def test_stats_returns_none_when_db_locked(self):
        db_path = self._temp_dir() / "locked.db"
        conn = sqlite3.connect(str(db_path))
        _create_conv_table(conn)
        _create_events_table(conn)
        conn.commit()
        conn.close()

        with mock.patch.object(
            window_core.sqlite3,
            "connect",
            side_effect=sqlite3.OperationalError("database is locked"),
        ):
            self.assertEqual(
                window_core.query_conversation_stats_sync(str(db_path), "cid-a"),
                (None, None),
            )
            self.assertEqual(
                window_core.list_recent_conversations_sync(str(db_path)), []
            )

    def test_stats_returns_none_when_columns_missing(self):
        db_path = self._temp_dir() / "broken_columns.db"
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
        self.assertEqual(
            window_core.list_recent_conversations_sync(str(db_path)), []
        )

        db_path2 = self._temp_dir() / "no_events.db"
        conn = sqlite3.connect(str(db_path2))
        _create_conv_table(conn)
        conn.execute(
            "INSERT INTO conversations_v3 VALUES (1, 'cid-a', ?, ?, 'p1', 'qq', 'u:1')",
            (_iso(), _iso()),
        )
        conn.commit()
        conn.close()
        self.assertEqual(
            window_core.query_conversation_stats_sync(str(db_path2), "cid-a"),
            (None, None),
        )

    def test_event_count_excludes_turn_and_rebased_events(self):
        db_path = self._temp_dir() / "journal.db"
        conn = sqlite3.connect(str(db_path))
        _create_conv_table(conn)
        _create_events_table(conn)
        conn.execute(
            "INSERT INTO conversations_v3 VALUES (1, 'cid-a', ?, ?, 'p1', 'qq', 'u:1')",
            (_iso(delta_days=-2), _iso(delta_minutes=-45)),
        )
        conn.executemany(
            "INSERT INTO conversation_events VALUES (?, ?, ?, ?)",
            [
                (1, 1, "turn.started", "x" * 100),
                (1, 2, "message.appended", "hello"),
                (1, 3, "message.appended", "世界"),
                (1, 4, "turn.finished", "y" * 100),
                (1, 5, "context.rebased", "z" * 5000),
            ],
        )
        conn.commit()
        conn.close()

        stats, platform_id = window_core.query_conversation_stats_sync(
            str(db_path), "cid-a"
        )
        self.assertIsNotNone(stats)
        self.assertEqual(platform_id, "qq")
        self.assertEqual(stats.event_count, 2)
        self.assertEqual(stats.total_bytes, len("hello") + len("世界".encode("utf-8")))

        stats_skip, _ = window_core.query_conversation_stats_sync(
            str(db_path), "cid-a", min_events_for_bytes=100
        )
        self.assertEqual(stats_skip.event_count, 2)
        self.assertEqual(stats_skip.total_bytes, 0)

        rows = window_core.list_recent_conversations_sync(str(db_path), limit=10)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].event_count, 2)
        self.assertEqual(
            rows[0].total_bytes, len("hello") + len("世界".encode("utf-8"))
        )

    def _build_panel_db(self) -> str:
        db_path = self._temp_dir() / "panel.db"
        conn = sqlite3.connect(str(db_path))
        _create_conv_table(conn)
        _create_events_table(conn)
        _create_preferences_table(conn)
        conn.executemany(
            "INSERT INTO conversations_v3 VALUES (?, ?, ?, ?, ?, ?, ?)",
            [
                (1, "cid-old", _iso(delta_days=-5), _iso(delta_minutes=-120), "p1", "qq", "u:1"),
                (2, "cid-new", _iso(delta_days=-1), _iso(delta_minutes=-5), "p1", "qq", "u:1"),
                (3, "cid-sub", _iso(delta_days=-1), _iso(delta_minutes=-1), "p1", "qq", "u:2"),
            ],
        )
        conn.executemany(
            "INSERT INTO conversation_events VALUES (?, ?, ?, ?)",
            [
                (1, 1, "message.appended", "oldmsg"),
                (2, 1, "message.appended", "new"),
                (2, 2, "context.rebased", "z" * 500),
                (3, 1, "message.appended", "sub"),
            ],
        )
        conn.executemany(
            "INSERT INTO preferences (scope, scope_id, key, value) VALUES (?, ?, ?, ?)",
            [
                ("umo", "u:1", "sel_conv_id", json.dumps("cid-old")),
                (
                    "subagent_session",
                    "u:2",
                    "runtime",
                    json.dumps(
                        {"runtime": "astrbot", "conversation_id": "cid-sub"}
                    ),
                ),
            ],
        )
        conn.commit()
        conn.close()
        return str(db_path)

    def test_recent_conversations_prefers_sel_conv_id(self):
        rows = window_core.list_recent_conversations_sync(
            self._build_panel_db(), limit=10
        )
        by_umo = {row.umo: row for row in rows}
        self.assertIn("u:1", by_umo)
        self.assertEqual(by_umo["u:1"].conversation_id, "cid-old")
        self.assertEqual(by_umo["u:1"].event_count, 1)
        self.assertEqual(by_umo["u:1"].total_bytes, len("oldmsg"))

    def test_recent_conversations_excludes_subagent_sessions(self):
        rows = window_core.list_recent_conversations_sync(
            self._build_panel_db(), limit=10
        )
        cids = [row.conversation_id for row in rows]
        self.assertNotIn("cid-sub", cids)
        self.assertNotIn("u:2", [row.umo for row in rows])


# ---------------------------------------------------------------------------
# 提示词注入稳定与不重复
# ---------------------------------------------------------------------------


class TestAuditGapPrompt(unittest.TestCase):
    def test_prompt_note_is_stable_when_hidden_set_changes(self):
        small = [_make_meta("pc_click", "device_ctrl")]
        big = [
            _make_meta("pc_click", "device_ctrl"),
            _make_meta("memory_search", "memory"),
            _make_meta("git_status", "code_ops"),
            _make_meta("manga_read", "media_music"),
        ]
        note_small = core.build_toolbox_prompt_note(small)
        note_big = core.build_toolbox_prompt_note(big)
        self.assertEqual(note_small, note_big)
        self.assertIn(core.TOOLBOX_PROMPT_MARKER, note_small)
        self.assertFalse(any(ch.isdigit() for ch in note_small), note_small)


@unittest.skipIf(plugin_main is None, "AstrBot runtime not on PYTHONPATH")
class TestAuditGapPromptInjection(unittest.TestCase):
    def test_prompt_note_not_duplicated(self):
        def make_fn(name: str):
            return plugin_main.FunctionTool(
                name=name,
                description="",
                parameters={"type": "object", "properties": {}},
            )

        tools = [make_fn(f"bulk_{i}") for i in range(3)]
        plugin = _make_audit_plugin(tools=tools)

        class _Event:
            unified_msg_origin = "aiocqhttp:FriendMessage:sample_user_a"

        class _Req:
            def __init__(self):
                self.func_tool = plugin_main.ToolSet(tools=list(tools))
                self.system_prompt = "BASE_PROMPT"

        event = _Event()
        req = _Req()
        asyncio.run(plugin.slim_tools_on_request(event, req))
        self.assertEqual(req.system_prompt.count(core.TOOLBOX_PROMPT_MARKER), 1)
        self.assertTrue(req.system_prompt.startswith("BASE_PROMPT"))

        # 模拟框架再次触发同类钩子：提示词已带标记时不得重复注入。
        req.func_tool = plugin_main.ToolSet(tools=list(tools))
        asyncio.run(plugin.slim_tools_on_request(event, req))
        self.assertEqual(req.system_prompt.count(core.TOOLBOX_PROMPT_MARKER), 1)


# ---------------------------------------------------------------------------
# 校验缓存卸载还原第三方补丁
# ---------------------------------------------------------------------------


class TestAuditGapValidationCache(unittest.TestCase):
    def test_validation_cache_uninstall_restores_foreign_wrapper(self):
        try:
            import jsonschema
        except ImportError:
            self.skipTest("jsonschema 不可用")
        original_validate = jsonschema.validate

        def foreign_wrapper(instance, schema, *args, **kwargs):
            return original_validate(instance, schema, *args, **kwargs)

        jsonschema.validate = foreign_wrapper
        cache = core.ToolSchemaValidationCache(max_entries=8)
        try:
            self.assertTrue(cache.install())
            self.assertTrue(cache.installed)
            self.assertIsNot(jsonschema.validate, foreign_wrapper)
            self.assertTrue(cache.uninstall())
            self.assertFalse(cache.installed)
            self.assertIs(jsonschema.validate, foreign_wrapper)
        finally:
            if cache.installed:
                cache.uninstall()
            jsonschema.validate = original_validate


# ---------------------------------------------------------------------------
# resolve_db_path 分支覆盖
# ---------------------------------------------------------------------------


class TestAuditGapDbPath(unittest.TestCase):
    def _temp_dir(self):
        tmp = tempfile.TemporaryDirectory(prefix="toolbox_audit_path_")
        self.addCleanup(tmp.cleanup)
        return Path(tmp.name)

    def _touch(self, name: str) -> Path:
        path = self._temp_dir() / name
        path.write_bytes(b"")
        return path

    def test_resolve_db_path_from_db_attr(self):
        path = self._touch("from_db_path.db")
        cm = SimpleNamespace(db=SimpleNamespace(db_path=str(path)))
        self.assertEqual(window_core.resolve_db_path(cm), str(path))

    def test_resolve_db_path_from_database_attr(self):
        path = self._touch("from_database.db")
        cm = SimpleNamespace(
            db=SimpleNamespace(db_path=":memory:", database=str(path))
        )
        self.assertEqual(window_core.resolve_db_path(cm), str(path))

        path2 = self._touch("from_db_file.db")
        cm2 = SimpleNamespace(db=SimpleNamespace(db_file=str(path2)))
        self.assertEqual(window_core.resolve_db_path(cm2), str(path2))

    def test_resolve_db_path_from_engine_url(self):
        path = self._touch("from_engine.db")
        cm = SimpleNamespace(
            db=SimpleNamespace(
                engine=SimpleNamespace(url=SimpleNamespace(database=str(path)))
            )
        )
        self.assertEqual(window_core.resolve_db_path(cm), str(path))

    def test_resolve_db_path_fallback(self):
        missing = str(Path(_TMP_ROOT) / "definitely_missing.db")
        for cm in (
            SimpleNamespace(db=None),
            SimpleNamespace(db=SimpleNamespace(db_path=missing)),
        ):
            result = window_core.resolve_db_path(cm)
            self.assertTrue(result.endswith("data_v4.db"), result)
            self.assertNotIn("definitely_missing", result)


# ---------------------------------------------------------------------------
# 并发隔离
# ---------------------------------------------------------------------------


@unittest.skipIf(plugin_main is None, "AstrBot runtime not on PYTHONPATH")
class TestAuditGapConcurrency(unittest.TestCase):
    def test_two_sessions_slim_concurrently(self):
        def make_fn(name: str):
            return plugin_main.FunctionTool(
                name=name,
                description="",
                parameters={"type": "object", "properties": {}},
            )

        tools = [make_fn(f"bulk_{i}") for i in range(3)]
        plugin = _make_audit_plugin(tools=tools)
        umo1 = "aiocqhttp:FriendMessage:sample_user_b"
        umo2 = "aiocqhttp:FriendMessage:sample_user_c"
        plugin.pin_store.pin(umo1, "bulk_0", ttl_minutes=60)

        class _Event:
            def __init__(self, umo):
                self.unified_msg_origin = umo

        class _Req:
            def __init__(self):
                self.func_tool = plugin_main.ToolSet(
                    tools=[make_fn(f"bulk_{i}") for i in range(3)]
                )
                self.system_prompt = ""

        ev1, ev2 = _Event(umo1), _Event(umo2)
        req1, req2 = _Req(), _Req()

        async def run_both():
            await asyncio.gather(
                plugin.slim_tools_on_request(ev1, req1),
                plugin.slim_tools_on_request(ev2, req2),
            )

        asyncio.run(run_both())

        hidden1 = {m.name for m in plugin._last_hidden.get(umo1, [])}
        hidden2 = {m.name for m in plugin._last_hidden.get(umo2, [])}
        self.assertEqual(hidden1, {"bulk_1", "bulk_2"})
        self.assertEqual(hidden2, {"bulk_0", "bulk_1", "bulk_2"})
        self.assertEqual(plugin.last_stats[umo1]["hidden_count"], 2)
        self.assertEqual(plugin.last_stats[umo2]["hidden_count"], 3)
        self.assertNotIn(umo2, req1.system_prompt)
        self.assertNotIn(umo1, req2.system_prompt)


# ---------------------------------------------------------------------------
# 请求体读取
# ---------------------------------------------------------------------------


@unittest.skipIf(plugin_main is None, "AstrBot runtime not on PYTHONPATH")
class TestAuditGapWebRequest(unittest.TestCase):
    def test_read_web_request_json_prefers_astrbot_api_web(self):
        api_web = types.ModuleType("astrbot.api.web")
        api_web.request = SimpleNamespace(
            get_json=lambda silent=True: {"source": "astrbot.api.web"}
        )
        fake_astrbot = types.ModuleType("astrbot")
        fake_astrbot.__path__ = []
        fake_api = types.ModuleType("astrbot.api")
        fake_api.__path__ = []
        fake_astrbot.api = fake_api
        fake_api.web = api_web
        fake_quart = types.ModuleType("quart")
        fake_quart.request = SimpleNamespace(
            get_json=lambda silent=True: {"source": "quart"}
        )
        with mock.patch.dict(
            sys.modules,
            {
                "astrbot": fake_astrbot,
                "astrbot.api": fake_api,
                "astrbot.api.web": api_web,
                "quart": fake_quart,
            },
        ):
            result = asyncio.run(plugin_main._read_web_request_json())
        self.assertEqual(result, {"source": "astrbot.api.web"})

    def test_empty_body_raises(self):
        plugin = _make_audit_plugin()
        with self.assertRaises(ValueError):
            plugin.apply_selection_update({})
        with self.assertRaises(ValueError):
            plugin.apply_settings_update({})


if __name__ == "__main__":
    unittest.main()
