# -*- coding: utf-8 -*-
"""astrbot_plugin_toolbox.core 的单元测试（纯标准库 unittest）。"""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import core

PARAMS = {
    "type": "object",
    "properties": {"text": {"type": "string"}},
    "required": ["text"],
}
UMO_PRIVATE = "aiocqhttp:FriendMessage:100001"
UMO_GROUP = "aiocqhttp:GroupMessage:998877"


def make_tool(
    name,
    description="",
    category="",
    parameters=None,
    origin_type="plugin",
    origin_id="",
    origin_name="",
    origin_label="",
):
    return core.ToolMeta(
        name=name,
        description=description,
        parameters=dict(PARAMS) if parameters is None else parameters,
        category=category,
        origin_type=origin_type,
        origin_id=origin_id,
        origin_name=origin_name,
        origin_label=origin_label,
    )


def tool_names(tools):
    return [item.name for item in tools]


def pin_targets(pins):
    targets = []
    for item in pins:
        if isinstance(item, dict):
            targets.append(item.get("target") or item.get("value") or "")
        else:
            targets.append(str(item))
    return targets


class TestConstants(unittest.TestCase):
    def test_meta_tool_names(self):
        for name in ("toolbox_search", "toolbox_call"):
            self.assertIn(name, core.TOOLBOX_META_TOOL_NAMES)

    def test_prompt_marker(self):
        self.assertEqual(core.TOOLBOX_PROMPT_MARKER, "【按需工具箱】")

    def test_category_specs_cover_expected_keys(self):
        for key in (
            "memory",
            "search_web",
            "device_ctrl",
            "code_ops",
            "media_music",
            "social_collab",
            "game_fun",
            "other",
        ):
            self.assertIn(key, core.CATEGORY_SPECS)

    def test_default_core_patterns_exist(self):
        self.assertTrue(core.DEFAULT_CORE_PATTERNS)


class TestToolMeta(unittest.TestCase):
    def test_defaults(self):
        meta = core.ToolMeta("demo")
        self.assertEqual(meta.name, "demo")
        self.assertEqual(meta.description, "")
        self.assertEqual(meta.parameters, {})
        self.assertEqual(meta.bytes_size, 0)
        self.assertEqual(meta.category, "")
        self.assertEqual(meta.origin_type, "unknown")


class TestParsePatternList(unittest.TestCase):
    def test_mixed_separators(self):
        raw = "a, b，c;d；e\nf、g"
        self.assertEqual(core.parse_pattern_list(raw), ["a", "b", "c", "d", "e", "f", "g"])

    def test_sequence_input(self):
        self.assertEqual(core.parse_pattern_list(["a", " b ", "", "c"]), ["a", "b", "c"])
        self.assertEqual(core.parse_pattern_list(("x", "y,z")), ["x", "y", "z"])

    def test_none_and_empty(self):
        self.assertEqual(core.parse_pattern_list(None), [])
        self.assertEqual(core.parse_pattern_list(""), [])
        self.assertEqual(core.parse_pattern_list("   "), [])

    def test_strips_and_deduplicates(self):
        self.assertEqual(core.parse_pattern_list(" a , a , b "), ["a", "b"])


class TestShouldHandleSession(unittest.TestCase):
    def test_all_mode(self):
        cfg = {"scope_mode": "all"}
        self.assertTrue(core.should_handle_session(UMO_PRIVATE, cfg))
        self.assertTrue(core.should_handle_session(UMO_GROUP, cfg))

    def test_private_only_mode(self):
        cfg = {"scope_mode": "private_only"}
        self.assertTrue(core.should_handle_session(UMO_PRIVATE, cfg))
        self.assertFalse(core.should_handle_session(UMO_GROUP, cfg))

    def test_whitelist_exact_match_only(self):
        cfg = {
            "scope_mode": "whitelist",
            "whitelist_umos": "aiocqhttp:FriendMessage:123, aiocqhttp:GroupMessage:9",
        }
        self.assertTrue(core.should_handle_session("aiocqhttp:FriendMessage:123", cfg))
        self.assertTrue(core.should_handle_session("aiocqhttp:GroupMessage:9", cfg))
        self.assertFalse(core.should_handle_session("aiocqhttp:FriendMessage:1234", cfg))

    def test_empty_umo(self):
        self.assertFalse(core.should_handle_session("", {"scope_mode": "all"}))


class TestClassifyAndResolve(unittest.TestCase):
    def test_typical_tools(self):
        expected = {
            "web_search_news": "search_web",
            "demo_game_action": "game_fun",
            "demo_video_play": "media_music",
            "pc_click": "device_ctrl",
            "git_status": "code_ops",
            "forum_create_post": "social_collab",
            "memory_note_add": "memory",
            "totally_unknown_xyz": "other",
        }
        for name, category in expected.items():
            self.assertEqual(core.classify_tool(name), category, name)

    def test_aliases(self):
        self.assertEqual(core.resolve_category_alias("音乐"), "media_music")
        self.assertEqual(core.resolve_category_alias("游戏"), "game_fun")
        self.assertEqual(core.resolve_category_alias("代码"), "code_ops")
        self.assertEqual(core.resolve_category_alias("code_ops"), "code_ops")
        self.assertIsNone(core.resolve_category_alias("不存在的分类"))
        self.assertIsNone(core.resolve_category_alias(""))


class TestSessionPinStore(unittest.TestCase):
    def test_pin_expires_after_ttl(self):
        store = core.SessionPinStore()
        store.pin(UMO_PRIVATE, "pc_*", ttl_minutes=1, now_ts=100.0)
        self.assertIn("pc_*", pin_targets(store.get_active_pins(UMO_PRIVATE, now_ts=159.9)))
        self.assertEqual(store.get_active_pins(UMO_PRIVATE, now_ts=160.0), [])

    def test_pin_source_id(self):
        store = core.SessionPinStore()
        rec = store.pin(UMO_PRIVATE, "plugin:demo_plug", ttl_minutes=0)
        self.assertEqual(rec["kind"], "source")
        self.assertEqual(rec["value"], "plugin:demo_plug")
        self.assertTrue(store.unpin(UMO_PRIVATE, "plugin:demo_plug"))
        self.assertEqual(store.get_active_pins(UMO_PRIVATE), [])

    def test_unpin_all_aliases_and_snapshot(self):
        store = core.SessionPinStore()
        store.pin(UMO_PRIVATE, "pc_*", ttl_minutes=0)
        store.set_full_mode(UMO_GROUP, True)
        snap = store.snapshot_all()
        self.assertIn(UMO_PRIVATE, snap)
        self.assertIn(UMO_GROUP, snap)
        self.assertTrue(snap[UMO_GROUP]["full_mode"])
        store.unpin(UMO_PRIVATE, "全部")
        self.assertEqual(store.get_active_pins(UMO_PRIVATE), [])


class TestPartitionToolsAndSources(unittest.TestCase):
    def _cfg(self, **overrides):
        cfg = {"enabled": True, "min_tools_to_activate": 1}
        cfg.update(overrides)
        return cfg

    def test_disabled_and_full_mode(self):
        tools = [make_tool(f"bulk_{i}") for i in range(6)]
        vis, hid = core.partition_tools(
            tools, config=self._cfg(enabled=False, always_hidden_patterns="*")
        )
        self.assertEqual(tool_names(vis), tool_names(tools))
        self.assertEqual(hid, [])
        vis2, hid2 = core.partition_tools(
            tools, config=self._cfg(always_hidden_patterns="*"), full_mode=True
        )
        self.assertEqual(tool_names(vis2), tool_names(tools))
        self.assertEqual(hid2, [])

    def test_source_visible_and_tool_level_override(self):
        t_keep = make_tool("plug_a_keep", origin_id="plugin:plug_a", origin_name="plug_a")
        t_hide = make_tool("plug_a_heavy", origin_id="plugin:plug_a", origin_name="plug_a")
        t_mcp_one = make_tool("gh_search", origin_type="mcp", origin_id="mcp:github", origin_name="github")
        t_mcp_two = make_tool("gh_delete", origin_type="mcp", origin_id="mcp:github", origin_name="github")

        cfg = self._cfg(
            always_visible_sources=["plugin:plug_a"],
            always_hidden_sources=["mcp:github"],
            always_hidden_patterns="plug_a_heavy",
            always_visible_patterns="gh_search",
        )
        vis, hid = core.partition_tools([t_keep, t_hide, t_mcp_one, t_mcp_two], config=cfg)
        self.assertEqual(tool_names(vis), ["plug_a_keep", "gh_search"])
        self.assertEqual(tool_names(hid), ["plug_a_heavy", "gh_delete"])

        self.assertEqual(core.explain_tool_visibility(t_keep, config=cfg), (True, "source_visible"))
        self.assertEqual(core.explain_tool_visibility(t_hide, config=cfg), (False, "tool_hidden"))
        self.assertEqual(core.explain_tool_visibility(t_mcp_one, config=cfg), (True, "tool_visible"))
        self.assertEqual(core.explain_tool_visibility(t_mcp_two, config=cfg), (False, "source_hidden"))

    def test_source_pin_beats_hidden_patterns(self):
        store = core.SessionPinStore()
        t1 = make_tool("plug_a_one", origin_id="plugin:plug_a", origin_name="plug_a")
        t2 = make_tool("other_tool", origin_id="plugin:plug_b", origin_name="plug_b")
        cfg = self._cfg(always_hidden_patterns="plug_a_*", always_visible_patterns="")
        store.pin(UMO_PRIVATE, "plugin:plug_a")
        vis, hid = core.partition_tools(
            [t1, t2], config=cfg, active_pins=store.get_active_pins(UMO_PRIVATE)
        )
        self.assertEqual(tool_names(vis), ["plug_a_one"])
        self.assertEqual(tool_names(hid), ["other_tool"])

    def test_hidden_beats_visible_patterns(self):
        tools = [make_tool("secret_keep"), make_tool("secret_other"), make_tool("plain_a")]
        cfg = self._cfg(
            always_hidden_patterns="secret_*",
            always_visible_patterns="secret_keep, plain_*",
        )
        vis, hid = core.partition_tools(tools, config=cfg)
        self.assertEqual(tool_names(vis), ["plain_a"])
        self.assertEqual(tool_names(hid), ["secret_keep", "secret_other"])


class TestSearchAndArguments(unittest.TestCase):
    def test_search_matches_origin_label(self):
        tools = [
            make_tool(
                "read_temp",
                "读取室温",
                "device_ctrl",
                origin_type="plugin",
                origin_id="plugin:smart_home",
                origin_name="smart_home",
                origin_label="智能家居助手",
            ),
            make_tool("git_log", "查看提交", "code_ops", origin_type="mcp", origin_id="mcp:github", origin_name="github", origin_label="MCP · github"),
        ]
        res = core.search_hidden_tools(tools, query="智能家居")
        self.assertEqual(res["matches"][0]["name"], "read_temp")
        self.assertEqual(res["matches"][0]["source"], "智能家居助手")

        res_mcp = core.search_hidden_tools(tools, query="github")
        self.assertEqual(res_mcp["matches"][0]["name"], "git_log")

    def test_parse_and_coerce_arguments(self):
        self.assertEqual(core.parse_tool_arguments('```json\n{"limit": "15"}\n```'), {"limit": "15"})
        schema = {
            "type": "object",
            "properties": {
                "limit": {"type": "integer"},
                "ratio": {"type": "number"},
                "flag": {"type": "boolean"},
                "raw": {"type": "string"},
            },
        }
        out = core.coerce_tool_arguments(
            {"limit": "15", "ratio": "0.75", "flag": "true", "raw": "123"}, schema
        )
        self.assertEqual(out, {"limit": 15, "ratio": 0.75, "flag": True, "raw": "123"})

    def test_prompt_note_deterministic(self):
        a = make_tool("pc_click", "", "device_ctrl")
        b = make_tool("memory_search", "", "memory")
        self.assertEqual(
            core.build_toolbox_prompt_note([a, b]),
            core.build_toolbox_prompt_note([b, a]),
        )


class TestToolSchemaValidationCache(unittest.TestCase):
    def setUp(self):
        import jsonschema

        self.jsonschema = jsonschema
        self.cache = core.ToolSchemaValidationCache(max_entries=4)
        self.original_validate = jsonschema.validate

    def tearDown(self):
        if self.cache.installed:
            self.cache.uninstall()
        self.jsonschema.validate = self.original_validate

    def test_valid_schema_hits_cache_and_invalid_raises(self):
        calls = []
        real = self.original_validate

        def counting(instance, schema, *args, **kwargs):
            calls.append(1)
            return real(instance, schema, *args, **kwargs)

        self.jsonschema.validate = counting
        self.cache.install()
        meta = self.jsonschema.Draft202012Validator.META_SCHEMA
        schema = {"type": "object", "properties": {"x": {"type": "string"}}}
        self.jsonschema.validate(schema, meta)
        self.jsonschema.validate(schema, meta)
        self.assertEqual(len(calls), 1)
        self.assertEqual(self.cache.stats()["hits"], 1)

        with self.assertRaises(self.jsonschema.ValidationError):
            self.jsonschema.validate({"type": "bad-type"}, meta)
        self.assertTrue(self.cache.uninstall())
        self.assertIs(self.jsonschema.validate, counting)


if __name__ == "__main__":
    unittest.main()
