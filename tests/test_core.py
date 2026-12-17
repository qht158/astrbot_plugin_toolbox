# -*- coding: utf-8 -*-
"""astrbot_plugin_toolbox.core 的单元测试（仅使用标准库 unittest）。

在插件根目录运行：
    python -m unittest discover -s tests -v

若 core.py 尚未落盘，整个模块会安全跳过；落盘后无需修改即可全量运行。
"""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

try:
    import core
except ModuleNotFoundError as exc:  # core.py 还没落盘时优雅跳过
    if exc.name != "core":
        raise
    core = None

CORE_AVAILABLE = core is not None
needs_core = unittest.skipUnless(CORE_AVAILABLE, "core.py is not available yet")

PARAMS = {
    "type": "object",
    "properties": {"text": {"type": "string"}},
    "required": ["text"],
}
UMO_PRIVATE = "aiocqhttp:FriendMessage:100001"
UMO_GROUP = "aiocqhttp:GroupMessage:998877"


def make_tool(name, description="", category="", parameters=None):
    return core.ToolMeta(
        name=name,
        description=description,
        parameters=dict(PARAMS) if parameters is None else parameters,
        category=category,
    )


def tool_names(tools):
    return [item.name for item in tools]


def pin_targets(pins):
    """get_active_pins 返回记录列表，取其中的 target/value 便于断言。"""
    targets = []
    for item in pins:
        if isinstance(item, dict):
            targets.append(item.get("target") or item.get("value") or "")
        else:
            targets.append(str(item))
    return targets


class TestConstants(unittest.TestCase):
    @needs_core
    def test_meta_tool_names(self):
        for name in ("toolbox_search", "toolbox_call"):
            self.assertIn(name, core.TOOLBOX_META_TOOL_NAMES)

    @needs_core
    def test_prompt_marker(self):
        self.assertEqual(core.TOOLBOX_PROMPT_MARKER, "【按需工具箱】")

    @needs_core
    def test_category_specs_cover_expected_keys(self):
        for key in (
            "assistant_ext",
            "memory",
            "device_ctrl",
            "code_ops",
            "game",
            "media_read",
            "music_audio",
            "social_forum",
            "profile",
            "agent_collab",
            "other",
        ):
            self.assertIn(key, core.CATEGORY_SPECS)

    @needs_core
    def test_default_core_patterns_exist(self):
        self.assertTrue(core.DEFAULT_CORE_PATTERNS)


class TestToolMeta(unittest.TestCase):
    @needs_core
    def test_defaults(self):
        meta = core.ToolMeta("demo")
        self.assertEqual(meta.name, "demo")
        self.assertEqual(meta.description, "")
        self.assertEqual(meta.parameters, {})
        self.assertEqual(meta.bytes_size, 0)
        self.assertEqual(meta.category, "")


class TestParsePatternList(unittest.TestCase):
    @needs_core
    def test_mixed_separators(self):
        raw = "a, b，c;d；e\nf、g"
        self.assertEqual(core.parse_pattern_list(raw), ["a", "b", "c", "d", "e", "f", "g"])

    @needs_core
    def test_sequence_input(self):
        self.assertEqual(core.parse_pattern_list(["a", " b ", "", "c"]), ["a", "b", "c"])
        self.assertEqual(core.parse_pattern_list(("x", "y,z")), ["x", "y", "z"])

    @needs_core
    def test_none_and_empty(self):
        self.assertEqual(core.parse_pattern_list(None), [])
        self.assertEqual(core.parse_pattern_list(""), [])
        self.assertEqual(core.parse_pattern_list("   "), [])

    @needs_core
    def test_strips_and_deduplicates(self):
        self.assertEqual(core.parse_pattern_list(" a , a , b "), ["a", "b"])


class TestShouldHandleSession(unittest.TestCase):
    @needs_core
    def test_all_mode(self):
        cfg = {"scope_mode": "all"}
        self.assertTrue(core.should_handle_session(UMO_PRIVATE, cfg))
        self.assertTrue(core.should_handle_session(UMO_GROUP, cfg))

    @needs_core
    def test_private_only_mode(self):
        cfg = {"scope_mode": "private_only"}
        self.assertTrue(core.should_handle_session(UMO_PRIVATE, cfg))
        self.assertFalse(core.should_handle_session(UMO_GROUP, cfg))

    @needs_core
    def test_whitelist_exact_match_only(self):
        cfg = {
            "scope_mode": "whitelist",
            "whitelist_umos": "aiocqhttp:FriendMessage:123, aiocqhttp:GroupMessage:9",
        }
        self.assertTrue(core.should_handle_session("aiocqhttp:FriendMessage:123", cfg))
        self.assertTrue(core.should_handle_session("aiocqhttp:GroupMessage:9", cfg))
        # 前缀不能被误命中
        self.assertFalse(core.should_handle_session("aiocqhttp:FriendMessage:1234", cfg))

    @needs_core
    def test_empty_umo(self):
        self.assertFalse(core.should_handle_session("", {"scope_mode": "all"}))


class TestClassifyTool(unittest.TestCase):
    @needs_core
    def test_typical_tools(self):
        expected = {
            "game_match_start": "game",
            "video_search": "media_read",
            "pc_click": "device_ctrl",
            "git_status": "code_ops",
            "forum_publish_post": "social_forum",
            "avatar_set_image": "profile",
            "reminder_create": "assistant_ext",
            "music_play": "music_audio",
            "memory_search": "memory",
            "mcp__demo__ping": "agent_collab",
            "unknown_xyz": "other",
        }
        for name, category in expected.items():
            self.assertEqual(core.classify_tool(name), category, name)

    @needs_core
    def test_unknown_falls_back_to_other(self):
        self.assertEqual(core.classify_tool("totally_unknown_tool"), "other")


class TestResolveCategoryAlias(unittest.TestCase):
    @needs_core
    def test_chinese_aliases(self):
        self.assertEqual(core.resolve_category_alias("视频"), "media_read")
        self.assertEqual(core.resolve_category_alias("游戏"), "game")
        self.assertEqual(core.resolve_category_alias("代码"), "code_ops")

    @needs_core
    def test_english_key_label_and_unknown(self):
        self.assertEqual(core.resolve_category_alias("game"), "game")
        self.assertEqual(core.resolve_category_alias("游戏与娱乐"), "game")
        self.assertIsNone(core.resolve_category_alias("不存在的分类"))
        self.assertIsNone(core.resolve_category_alias(""))


class TestSessionPinStore(unittest.TestCase):
    @needs_core
    def test_pin_expires_after_ttl(self):
        store = core.SessionPinStore()
        store.pin(UMO_PRIVATE, "pc_*", ttl_minutes=1, now_ts=100.0)
        self.assertIn("pc_*", pin_targets(store.get_active_pins(UMO_PRIVATE, now_ts=159.9)))
        self.assertEqual(store.get_active_pins(UMO_PRIVATE, now_ts=160.0), [])

    @needs_core
    def test_zero_ttl_never_expires(self):
        store = core.SessionPinStore()
        store.pin(UMO_PRIVATE, "pc_*", ttl_minutes=0, now_ts=0.0)
        self.assertIn("pc_*", pin_targets(store.get_active_pins(UMO_PRIVATE, now_ts=10 ** 9)))

    @needs_core
    def test_unpin_single_target(self):
        store = core.SessionPinStore()
        store.pin(UMO_PRIVATE, "pc_*")
        store.pin(UMO_PRIVATE, "memory_search")
        store.unpin(UMO_PRIVATE, "pc_*")
        targets = pin_targets(store.get_active_pins(UMO_PRIVATE))
        self.assertNotIn("pc_*", targets)
        self.assertIn("memory_search", targets)

    @needs_core
    def test_unpin_all_aliases(self):
        for alias in ("all", "全部"):
            store = core.SessionPinStore()
            store.pin(UMO_PRIVATE, "pc_*")
            store.pin(UMO_PRIVATE, "game")
            store.unpin(UMO_PRIVATE, alias)
            self.assertEqual(store.get_active_pins(UMO_PRIVATE), [])

    @needs_core
    def test_full_mode_is_per_umo(self):
        store = core.SessionPinStore()
        self.assertFalse(store.is_full_mode(UMO_PRIVATE))
        store.set_full_mode(UMO_PRIVATE, True)
        self.assertTrue(store.is_full_mode(UMO_PRIVATE))
        self.assertFalse(store.is_full_mode(UMO_GROUP))
        store.set_full_mode(UMO_PRIVATE, False)
        self.assertFalse(store.is_full_mode(UMO_PRIVATE))

    @needs_core
    def test_clear_removes_pins_and_full_mode(self):
        store = core.SessionPinStore()
        store.pin(UMO_PRIVATE, "pc_*")
        store.set_full_mode(UMO_PRIVATE, True)
        store.clear(UMO_PRIVATE)
        self.assertEqual(store.get_active_pins(UMO_PRIVATE), [])
        self.assertFalse(store.is_full_mode(UMO_PRIVATE))


class TestPartitionTools(unittest.TestCase):
    def _cfg(self, **overrides):
        cfg = {"enabled": True, "min_tools_to_activate": 1}
        cfg.update(overrides)
        return cfg

    @needs_core
    def test_disabled_passes_everything_through(self):
        tools = [make_tool("bulk_%d" % i) for i in range(6)]
        visible, hidden = core.partition_tools(
            tools, config=self._cfg(enabled=False, always_hidden_patterns="*")
        )
        self.assertEqual(tool_names(visible), tool_names(tools))
        self.assertEqual(hidden, [])

    @needs_core
    def test_full_mode_passes_everything_through(self):
        tools = [make_tool("bulk_%d" % i) for i in range(6)]
        visible, hidden = core.partition_tools(
            tools, config=self._cfg(always_hidden_patterns="*"), full_mode=True
        )
        self.assertEqual(tool_names(visible), tool_names(tools))
        self.assertEqual(hidden, [])

    @needs_core
    def test_small_toolbox_is_not_partitioned(self):
        tools = [make_tool("bulk_%d" % i) for i in range(5)]
        visible, hidden = core.partition_tools(
            tools, config=self._cfg(min_tools_to_activate=5, always_hidden_patterns="*")
        )
        self.assertEqual(hidden, [])
        self.assertEqual(tool_names(visible), tool_names(tools))

    @needs_core
    def test_normal_split_keeps_order_and_meta_tools(self):
        tools = [
            make_tool("memory_search"),
            make_tool("pc_click"),
            make_tool("toolbox_search"),
            make_tool("toolbox_call"),
            make_tool("bulk_x"),
        ]
        cfg = self._cfg(always_visible_patterns="memory_*", always_hidden_patterns="bulk_*")
        visible, hidden = core.partition_tools(tools, config=cfg)
        self.assertEqual(tool_names(visible), ["memory_search", "toolbox_search", "toolbox_call"])
        self.assertEqual(tool_names(hidden), ["pc_click", "bulk_x"])

    @needs_core
    def test_hidden_beats_visible(self):
        tools = [make_tool("secret_keep"), make_tool("secret_other"), make_tool("plain_a")]
        cfg = self._cfg(
            always_hidden_patterns="secret_*",
            always_visible_patterns="secret_keep, plain_*",
        )
        visible, hidden = core.partition_tools(tools, config=cfg)
        self.assertEqual(tool_names(visible), ["plain_a"])
        self.assertEqual(tool_names(hidden), ["secret_keep", "secret_other"])

    @needs_core
    def test_pins_beat_hidden_patterns(self):
        store = core.SessionPinStore()
        tools = [make_tool("secret_keep"), make_tool("secret_other"), make_tool("plain_a")]
        cfg = self._cfg(always_hidden_patterns="secret_*")

        store.pin(UMO_PRIVATE, "secret_keep")
        visible, hidden = core.partition_tools(
            tools, config=cfg, active_pins=store.get_active_pins(UMO_PRIVATE)
        )
        self.assertIn("secret_keep", tool_names(visible))
        self.assertIn("secret_other", tool_names(hidden))

        store.pin(UMO_PRIVATE, "secret_*")
        visible, _ = core.partition_tools(
            tools, config=cfg, active_pins=store.get_active_pins(UMO_PRIVATE)
        )
        self.assertIn("secret_other", tool_names(visible))

    @needs_core
    def test_category_pin_beats_hidden_patterns(self):
        store = core.SessionPinStore()
        tools = [make_tool("game_match_start", category="game"), make_tool("plain_a")]
        cfg = self._cfg(always_hidden_patterns="game_*")
        store.pin(UMO_PRIVATE, "game")
        visible, _ = core.partition_tools(
            tools, config=cfg, active_pins=store.get_active_pins(UMO_PRIVATE)
        )
        self.assertIn("game_match_start", tool_names(visible))

    @needs_core
    def test_default_core_patterns_when_key_absent(self):
        tools = [make_tool("web_search_x"), make_tool("zzz_plain")]
        visible, hidden = core.partition_tools(tools, config=self._cfg())
        self.assertEqual(tool_names(visible), ["web_search_x"])
        self.assertEqual(tool_names(hidden), ["zzz_plain"])

    @needs_core
    def test_explicit_empty_visible_patterns_disables_defaults(self):
        tools = [make_tool("web_search_x"), make_tool("zzz_plain")]
        visible, hidden = core.partition_tools(
            tools, config=self._cfg(always_visible_patterns="")
        )
        self.assertEqual(visible, [])
        self.assertEqual(tool_names(hidden), ["web_search_x", "zzz_plain"])


class TestSearchHiddenTools(unittest.TestCase):
    def _fixture(self):
        return [
            make_tool("video_search", "搜索视频资源", "media_read"),
            make_tool("game_match_start", "开始游戏对局", "game"),
            make_tool("forum_publish_post", "社区发帖", "social_forum"),
            make_tool("pc_screenshot", "电脑截图", "device_ctrl"),
            make_tool("pc_click", "点击鼠标", "device_ctrl"),
            make_tool("git_status", "查看代码仓库状态", "code_ops"),
        ]

    @needs_core
    def test_empty_query_returns_index(self):
        tools = self._fixture()
        result = core.search_hidden_tools(tools)
        self.assertEqual(result["mode"], "index")
        self.assertEqual(result["total_hidden"], len(tools))
        self.assertEqual(result["matches"], [])
        self.assertTrue(result["categories"])
        for item in result["categories"]:
            for key in ("category", "label", "count", "sample_tools"):
                self.assertIn(key, item)
            self.assertTrue(item["label"])
            self.assertIsInstance(item["sample_tools"], list)
        self.assertEqual(
            sum(item["count"] for item in result["categories"]), len(tools)
        )

    @needs_core
    def test_index_of_empty_toolbox(self):
        result = core.search_hidden_tools([])
        self.assertEqual(result["mode"], "index")
        self.assertEqual(result["total_hidden"], 0)
        self.assertEqual(result["categories"], [])
        self.assertEqual(result["matches"], [])

    @needs_core
    def test_exact_english_name_ranks_first(self):
        tools = [make_tool("mem_read"), make_tool("pc_click"), make_tool("pc_type")]
        result = core.search_hidden_tools(tools, query="pc_click")
        self.assertEqual(result["mode"], "search")
        self.assertEqual(result["matches"][0]["name"], "pc_click")

    @needs_core
    def test_chinese_keywords_find_tools(self):
        tools = self._fixture()
        expected = {
            "视频": "video_search",
            "对局": "game_match_start",
            "发帖": "forum_publish_post",
            "截图": "pc_screenshot",
        }
        for query, name in expected.items():
            result = core.search_hidden_tools(tools, query=query)
            self.assertIn(name, [m["name"] for m in result["matches"]], query)

    @needs_core
    def test_match_returns_full_parameters(self):
        result = core.search_hidden_tools(self._fixture(), query="video_search")
        match = result["matches"][0]
        self.assertEqual(match["name"], "video_search")
        for key in ("name", "category", "category_label", "description", "parameters"):
            self.assertIn(key, match)
        self.assertEqual(match["parameters"], PARAMS)

    @needs_core
    def test_category_filter_accepts_chinese_alias(self):
        result = core.search_hidden_tools(self._fixture(), category="视频")
        self.assertTrue(result["matches"])
        self.assertTrue(all(m["category"] == "media_read" for m in result["matches"]))
        self.assertIn("video_search", [m["name"] for m in result["matches"]])

    @needs_core
    def test_limit_truncates_matches(self):
        tools = [make_tool("bulk_%02d" % i) for i in range(12)]
        result = core.search_hidden_tools(tools, query="bulk", limit=5)
        self.assertEqual(len(result["matches"]), 5)

    @needs_core
    def test_long_description_is_truncated(self):
        long_desc = "y" * 1500
        result = core.search_hidden_tools([make_tool("long_tool", long_desc)], query="long_tool")
        desc = result["matches"][0]["description"]
        self.assertLess(len(desc), 1500)
        self.assertEqual(desc, long_desc[: len(desc)])


class TestBuildToolboxPromptNote(unittest.TestCase):
    @needs_core
    def test_empty_hidden_returns_empty(self):
        self.assertEqual(core.build_toolbox_prompt_note([]), "")

    @needs_core
    def test_starts_with_marker(self):
        note = core.build_toolbox_prompt_note([make_tool("pc_click", "", "device_ctrl")])
        self.assertTrue(note.startswith(core.TOOLBOX_PROMPT_MARKER))

    @needs_core
    def test_deterministic_regardless_of_order(self):
        a = make_tool("pc_click", "", "device_ctrl")
        b = make_tool("memory_search", "", "memory")
        c = make_tool("game_match_start", "", "game")
        self.assertEqual(
            core.build_toolbox_prompt_note([a, b, c]),
            core.build_toolbox_prompt_note([c, a, b]),
        )

    @needs_core
    def test_pinned_targets_sorted(self):
        note = core.build_toolbox_prompt_note(
            [make_tool("pc_click", "", "device_ctrl")], pinned_targets=["b_pin", "a_pin"]
        )
        self.assertIn("a_pin", note)
        self.assertIn("b_pin", note)
        self.assertLess(note.index("a_pin"), note.index("b_pin"))


class TestParseToolArguments(unittest.TestCase):
    @needs_core
    def test_none_and_empty(self):
        self.assertEqual(core.parse_tool_arguments(None), {})
        self.assertEqual(core.parse_tool_arguments(""), {})

    @needs_core
    def test_dict_passthrough(self):
        value = {"a": 1, "b": [1, 2]}
        self.assertEqual(core.parse_tool_arguments(value), value)

    @needs_core
    def test_plain_json(self):
        self.assertEqual(
            core.parse_tool_arguments('{"a": 1, "b": [1, 2]}'), {"a": 1, "b": [1, 2]}
        )

    @needs_core
    def test_fenced_json(self):
        raw = '```json\n{"a": 1}\n```'
        self.assertEqual(core.parse_tool_arguments(raw), {"a": 1})

    @needs_core
    def test_double_escaped_json(self):
        raw = json.dumps(json.dumps({"a": 1}, ensure_ascii=False), ensure_ascii=False)
        self.assertEqual(core.parse_tool_arguments(raw), {"a": 1})

    @needs_core
    def test_non_dict_json_raises(self):
        for raw in ("[1, 2]", "42", '"text"', "null"):
            with self.assertRaises(ValueError, msg=raw):
                core.parse_tool_arguments(raw)

    @needs_core
    def test_invalid_json_raises(self):
        with self.assertRaises(ValueError):
            core.parse_tool_arguments("{not json")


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

    @needs_core
    def test_valid_schema_second_call_hits_cache(self):
        calls = []
        real = self.original_validate

        def counting(instance, schema, *args, **kwargs):
            calls.append(1)
            return real(instance, schema, *args, **kwargs)

        self.jsonschema.validate = counting
        self.cache.install()
        schema = {"type": "object", "properties": {"x": {"type": "string"}}}
        meta = self.jsonschema.Draft202012Validator.META_SCHEMA
        self.jsonschema.validate(schema, meta)
        self.jsonschema.validate(schema, meta)
        self.assertEqual(len(calls), 1)
        st = self.cache.stats()
        self.assertTrue(st["enabled"])
        self.assertEqual(st["hits"], 1)
        self.assertEqual(st["misses"], 1)
        self.assertEqual(st["entries"], 1)

    @needs_core
    def test_invalid_schema_raises_every_time_and_not_cached(self):
        self.cache.install()
        bad = {"type": "not-a-real-type"}
        meta = self.jsonschema.Draft202012Validator.META_SCHEMA
        for _ in range(2):
            with self.assertRaises(self.jsonschema.ValidationError):
                self.jsonschema.validate(bad, meta)
        self.assertEqual(self.cache.stats()["entries"], 0)
        self.assertEqual(self.cache.stats()["hits"], 0)

    @needs_core
    def test_non_meta_schema_passthrough(self):
        calls = []
        real = self.original_validate

        def counting(instance, schema, *args, **kwargs):
            calls.append(1)
            return real(instance, schema, *args, **kwargs)

        self.jsonschema.validate = counting
        self.cache.install()
        self.jsonschema.validate({"x": 1}, {"type": "object"})
        self.jsonschema.validate({"x": 2}, {"type": "object"})
        self.assertEqual(len(calls), 2)
        self.assertEqual(self.cache.stats()["entries"], 0)

    @needs_core
    def test_in_place_dict_mutation_does_not_hit_stale_cache(self):
        self.cache.install()
        meta = self.jsonschema.Draft202012Validator.META_SCHEMA
        schema = {"type": "object"}
        self.jsonschema.validate(schema, meta)
        self.assertEqual(self.cache.stats()["hits"], 0)
        schema["type"] = "invalid-type-after-mutation"
        with self.assertRaises(self.jsonschema.ValidationError):
            self.jsonschema.validate(schema, meta)
        self.assertEqual(self.cache.stats()["hits"], 0)

    @needs_core
    def test_idempotent_install_and_clean_uninstall(self):
        original = self.jsonschema.validate
        self.assertTrue(self.cache.install())
        wrapped = self.jsonschema.validate
        self.assertIsNot(wrapped, original)
        self.assertFalse(self.cache.install())
        self.assertIs(self.jsonschema.validate, wrapped)
        self.assertTrue(self.cache.uninstall())
        self.assertIs(self.jsonschema.validate, original)
        self.assertFalse(self.cache.uninstall())
        self.assertFalse(self.cache.stats()["enabled"])

    @needs_core
    def test_bounded_eviction(self):
        self.cache.install()
        meta = self.jsonschema.Draft202012Validator.META_SCHEMA
        for i in range(6):
            self.jsonschema.validate({"type": "object", "title": f"s{i}"}, meta)
        self.assertEqual(self.cache.stats()["entries"], 4)


if __name__ == "__main__":
    unittest.main()
