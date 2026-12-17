# -*- coding: utf-8 -*-
"""AstrBot 插件：按需工具箱（精简常驻工具，低频工具按需检索并当轮执行）。"""

from __future__ import annotations

import difflib
import json
import time
from collections.abc import AsyncGenerator
from contextlib import aclosing
from typing import Any

import mcp
from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, MessageEventResult, filter
from astrbot.api.star import Context, Star, register
from astrbot.core.agent.run_context import ContextWrapper
from astrbot.core.agent.tool import FunctionTool, ToolExecResult, ToolSet
from astrbot.core.astr_agent_runtime.context import AstrAgentContext
from astrbot.core.astr_agent_runtime.tool_executor import FunctionToolExecutor

try:
    from .core import (
        CATEGORY_SPECS,
        DEFAULT_CORE_PATTERNS,
        TOOLBOX_META_TOOL_NAMES,
        TOOLBOX_PROMPT_MARKER,
        SessionPinStore,
        ToolMeta,
        build_toolbox_prompt_note,
        classify_tool,
        get_validation_cache_stats,
        install_tool_schema_validation_cache,
        parse_pattern_list,
        parse_tool_arguments,
        partition_tools,
        resolve_category_alias,
        search_hidden_tools,
        should_handle_session,
        uninstall_tool_schema_validation_cache,
    )
except ImportError:  # pragma: no cover - 兼容顶层模块加载
    from core import (  # type: ignore[no-redef]
        CATEGORY_SPECS,
        DEFAULT_CORE_PATTERNS,
        TOOLBOX_META_TOOL_NAMES,
        TOOLBOX_PROMPT_MARKER,
        SessionPinStore,
        ToolMeta,
        build_toolbox_prompt_note,
        classify_tool,
        get_validation_cache_stats,
        install_tool_schema_validation_cache,
        parse_pattern_list,
        parse_tool_arguments,
        partition_tools,
        resolve_category_alias,
        search_hidden_tools,
        should_handle_session,
        uninstall_tool_schema_validation_cache,
    )


def _cfg_get(cfg: Any, key: str, default: Any = None) -> Any:
    if cfg is None:
        return default
    try:
        value = cfg.get(key, default)
    except AttributeError:
        value = getattr(cfg, key, default)
    return default if value is None else value


def _tool_to_meta(tool: FunctionTool) -> ToolMeta:
    params = getattr(tool, "parameters", None) or {}
    desc = getattr(tool, "description", "") or ""
    try:
        size = len(
            json.dumps(
                {"name": tool.name, "description": desc, "parameters": params},
                ensure_ascii=False,
            ).encode("utf-8")
        )
    except (TypeError, ValueError):
        size = len(desc.encode("utf-8"))
    return ToolMeta(
        name=tool.name,
        description=desc,
        parameters=params,
        bytes_size=size,
        category=classify_tool(tool.name, desc),
    )


def _text_result(text: str) -> mcp.types.CallToolResult:
    return mcp.types.CallToolResult(
        content=[mcp.types.TextContent(type="text", text=text)]
    )


def _merge_call_results(results: list[Any]) -> ToolExecResult:
    """保留完整 CallToolResult；多次 yield 时合并 content 列表。"""
    valid = [r for r in results if isinstance(r, mcp.types.CallToolResult)]
    if not valid:
        for item in results:
            if isinstance(item, str) and item.strip():
                return _text_result(item)
        return _text_result("工具已执行，但未返回文本结果。")
    if len(valid) == 1:
        return valid[0]
    merged_content: list[Any] = []
    for item in valid:
        merged_content.extend(item.content or [])
    return mcp.types.CallToolResult(
        content=merged_content,
        isError=any(bool(getattr(item, "isError", False)) for item in valid),
    )


class ToolboxSearchTool(FunctionTool):
    """按需工具箱：检索抽屉中的隐藏工具。"""

    async def call(
        self, context: ContextWrapper[AstrAgentContext], **kwargs: Any
    ) -> ToolExecResult:
        hidden_map: dict[str, ToolMeta] = getattr(self, "_hidden_map", {})
        hidden_tools = list(hidden_map.values())
        query = str(kwargs.get("query") or "")
        category = str(kwargs.get("category") or "")
        default_limit = int(getattr(self, "_default_limit", 10) or 10)
        try:
            limit = int(kwargs.get("limit") or default_limit)
        except (TypeError, ValueError):
            limit = default_limit
        limit = max(1, min(limit, 30))
        result = search_hidden_tools(
            hidden_tools, query=query, category=category, limit=limit
        )
        result["hint"] = (
            "找到目标工具后，请调用 toolbox_call(name=工具名, arguments={参数}) 直接执行。"
            if result["matches"]
            else "可换用更宽泛的关键词，或不传 query/category 查看全部分类索引。"
        )
        return _text_result(json.dumps(result, ensure_ascii=False))


class ToolboxCallTool(FunctionTool):
    """按需工具箱：按名称当轮执行抽屉中的真实工具。"""

    async def call(
        self, context: ContextWrapper[AstrAgentContext], **kwargs: Any
    ) -> ToolExecResult:
        hidden_map: dict[str, tuple[ToolMeta, FunctionTool]] = getattr(
            self, "_tool_map", {}
        )
        name = str(kwargs.get("name") or kwargs.get("tool_name") or "").strip()
        if not name:
            return _text_result("缺少工具名 name，请先调用 toolbox_search 查找可用工具。")
        if name in TOOLBOX_META_TOOL_NAMES:
            return _text_result(
                f"不允许通过 toolbox_call 递归调用 {name}，请直接调用该入口工具。"
            )
        entry = hidden_map.get(name)
        if entry is None:
            fallback_map: dict[str, tuple[ToolMeta, FunctionTool]] = getattr(
                self, "_fallback_tool_map", {}
            )
            entry = fallback_map.get(name)
        if entry is None:
            candidates = difflib.get_close_matches(
                name, list(hidden_map.keys()), n=5, cutoff=0.3
            )
            tip = f"你是否想找：{', '.join(candidates)}？" if candidates else ""
            return _text_result(
                f"抽屉中未找到工具 `{name}`。{tip}请先调用 toolbox_search(query=...) 检索准确工具名。"
            )
        _, target_tool = entry
        try:
            parsed_args = parse_tool_arguments(kwargs.get("arguments"))
        except ValueError as exc:
            return _text_result(f"工具 `{name}` 参数解析失败：{exc}")

        on_call = getattr(self, "_on_call", None)
        if callable(on_call):
            on_call(name)

        results: list[Any] = []
        try:
            async with aclosing(
                FunctionToolExecutor.execute(target_tool, context, **parsed_args)
            ) as stream:
                async for item in stream:
                    if item is not None:
                        results.append(item)
        except Exception as exc:
            logger.warning("[Toolbox] 执行抽屉工具 %s 异常: %s", name, exc, exc_info=True)
            return _text_result(f"执行工具 `{name}` 时出错：{type(exc).__name__}: {exc}")
        return _merge_call_results(results)


def _make_search_tool(
    hidden_map: dict[str, ToolMeta], default_limit: int = 10
) -> ToolboxSearchTool:
    tool = ToolboxSearchTool(
        name="toolbox_search",
        description=(
            "【按需工具箱】检索已收纳的低频扩展工具。不传参数返回分类索引；"
            "传 query（中英文关键词）或 category（分类名）返回匹配工具的名称、说明与完整参数 schema。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "搜索关键词，如 截图、视频、笔记、git",
                },
                "category": {
                    "type": "string",
                    "description": "可选分类过滤，如 影音与阅读、设备与屏幕控制、代码与运维",
                },
                "limit": {
                    "type": "integer",
                    "description": "最多返回条数，默认 10",
                    "default": 10,
                },
            },
        },
        handler=None,
    )
    object.__setattr__(tool, "_hidden_map", hidden_map)
    object.__setattr__(tool, "_default_limit", default_limit)
    return tool


def _make_call_tool(
    tool_map: dict[str, tuple[ToolMeta, FunctionTool]],
    fallback_tool_map: dict[str, tuple[ToolMeta, FunctionTool]] | None = None,
    on_call: Any = None,
) -> ToolboxCallTool:
    tool = ToolboxCallTool(
        name="toolbox_call",
        description=(
            "【按需工具箱】当轮直接执行 toolbox_search 找到的低频工具。"
            "name 为工具名，arguments 为该工具的参数 JSON 对象。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "name": {
                    "type": "string",
                    "description": "要执行的工具名（来自 toolbox_search 结果）",
                },
                "arguments": {
                    "type": "object",
                    "description": "传给目标工具的参数对象，无参数时传 {}",
                    "default": {},
                },
            },
            "required": ["name"],
        },
        handler=None,
    )
    object.__setattr__(tool, "_tool_map", tool_map)
    object.__setattr__(tool, "_fallback_tool_map", fallback_tool_map or {})
    object.__setattr__(tool, "_on_call", on_call)
    return tool


@register(
    "astrbot_plugin_toolbox",
    "qht158",
    "按需工具箱：精简常驻工具，低频工具按需检索并当轮直接执行",
    "1.1.0",
    "https://github.com/qht158/astrbot_plugin_toolbox",
)
class ToolboxPlugin(Star):
    """在 on_llm_request 阶段把低频工具收纳进抽屉，保持前缀缓存稳定。"""

    def __init__(self, context: Context, config: AstrBotConfig | None = None) -> None:
        super().__init__(context, config)
        self.config = config if config is not None else {}
        self.pin_store = SessionPinStore()
        self.last_stats: dict[str, dict[str, Any]] = {}
        self._last_hidden: dict[str, list[ToolMeta]] = {}
        self._validation_cache_enabled = bool(
            _cfg_get(self.config, "skip_redundant_tool_validation", True)
        )
        if self._validation_cache_enabled:
            install_tool_schema_validation_cache()

    async def terminate(self) -> None:
        """插件卸载或重载时还原 jsonschema.validate，避免残留。"""
        if self._validation_cache_enabled:
            uninstall_tool_schema_validation_cache()
            self._validation_cache_enabled = False

    def _build_config_view(self) -> dict[str, Any]:
        cfg = dict(self.config)
        if "always_visible_patterns" not in cfg:
            raw = _cfg_get(self.config, "core_patterns", None)
            if raw is not None and raw != "":
                cfg["always_visible_patterns"] = parse_pattern_list(raw)
        return cfg

    @filter.on_llm_request(priority=-50000)
    async def slim_tools_on_request(
        self, event: AstrMessageEvent, req: Any
    ) -> None:
        """精简本轮请求的工具集，并挂载 toolbox_search / toolbox_call。"""
        try:
            umo = getattr(event, "unified_msg_origin", "") or ""
            if not should_handle_session(umo, self.config):
                return
            tool_set = getattr(req, "func_tool", None)
            if not isinstance(tool_set, ToolSet) or not tool_set.tools:
                return

            raw_tools = [
                t for t in tool_set.tools if t.name not in TOOLBOX_META_TOOL_NAMES
            ]
            metas = [_tool_to_meta(t) for t in raw_tools]
            cfg_view = self._build_config_view()
            full_mode = self.pin_store.is_full_mode(umo)
            pins = self.pin_store.get_active_pins(umo)
            visible_metas, hidden_metas = partition_tools(
                metas, config=cfg_view, active_pins=pins, full_mode=full_mode
            )
            if not hidden_metas:
                self._last_hidden.pop(umo, None)
                return

            meta_by_name = {m.name: m for m in metas}
            raw_by_name = {t.name: t for t in raw_tools}
            visible_names = {m.name for m in visible_metas}
            visible_tools = [t for t in raw_tools if t.name in visible_names]
            hidden_map = {
                m.name: meta_by_name[m.name]
                for m in hidden_metas
                if m.name in meta_by_name
            }
            tool_map = {
                m.name: (meta_by_name[m.name], raw_by_name[m.name])
                for m in hidden_metas
                if m.name in raw_by_name
            }
            visible_tool_map = {
                m.name: (meta_by_name[m.name], raw_by_name[m.name])
                for m in visible_metas
                if m.name in raw_by_name
            }

            def _record_call(_name: str, _umo: str = umo) -> None:
                stat = self.last_stats.get(_umo)
                if stat is not None:
                    stat["drawer_calls"] = int(stat.get("drawer_calls", 0)) + 1

            default_limit = int(_cfg_get(self.config, "max_search_results", 10) or 10)
            search_tool = _make_search_tool(hidden_map, default_limit=default_limit)
            call_tool = _make_call_tool(
                tool_map, fallback_tool_map=visible_tool_map, on_call=_record_call
            )
            req.func_tool = ToolSet(tools=[*visible_tools, search_tool, call_tool])

            if _cfg_get(self.config, "inject_prompt_hint", True):
                prompt = getattr(req, "system_prompt", "") or ""
                if TOOLBOX_PROMPT_MARKER not in prompt:
                    pinned_targets = [p["target"] for p in pins]
                    note = build_toolbox_prompt_note(
                        hidden_metas, pinned_targets=pinned_targets
                    )
                    if note:
                        req.system_prompt = prompt.rstrip() + "\n\n" + note

            total_bytes = sum(m.bytes_size for m in metas)
            visible_bytes = sum(m.bytes_size for m in visible_metas) + sum(
                _tool_to_meta(t).bytes_size for t in (search_tool, call_tool)
            )
            saved_bytes = max(total_bytes - visible_bytes, 0)
            self._last_hidden[umo] = hidden_metas
            self.last_stats[umo] = {
                "time": time.strftime("%Y-%m-%d %H:%M:%S"),
                "original_count": len(metas),
                "visible_count": len(visible_tools) + 2,
                "hidden_count": len(hidden_metas),
                "original_bytes": total_bytes,
                "visible_bytes": visible_bytes,
                "saved_bytes": saved_bytes,
                "saved_tokens_est": saved_bytes // 3,
                "full_mode": full_mode,
                "drawer_calls": int(
                    (self.last_stats.get(umo) or {}).get("drawer_calls", 0)
                ),
            }
            if _cfg_get(self.config, "log_details", True):
                logger.info(
                    "[Toolbox] 会话 %s 工具瘦身：%d → 常驻 %d + 抽屉 %d，"
                    "schema %.1f KB → %.1f KB（省 ~%d tokens）",
                    umo,
                    len(metas),
                    len(visible_tools) + 2,
                    len(hidden_metas),
                    total_bytes / 1024,
                    visible_bytes / 1024,
                    saved_bytes // 3,
                )
        except Exception as exc:
            logger.warning("[Toolbox] 精简工具集异常，保持原工具集: %s", exc, exc_info=True)

    @filter.command_group("tools")
    def tools_group(self) -> None:
        """按需工具箱管理指令组"""

    @tools_group.command("status")
    async def tools_status(self, event: AstrMessageEvent) -> AsyncGenerator[Any, None]:
        """查看当前会话工具箱状态"""
        umo = event.unified_msg_origin
        enabled = bool(_cfg_get(self.config, "enabled", True))
        full_mode = self.pin_store.is_full_mode(umo)
        mode = "全量模式" if full_mode else ("按需精简" if enabled else "已全局关闭")
        lines = [f"🧰 按需工具箱：{mode}（范围：{_cfg_get(self.config, 'scope_mode', 'all')}）"]
        vstats = get_validation_cache_stats()
        if vstats["enabled"]:
            lines.append(
                f"⚡ 元校验加速：已开启（缓存 {vstats['entries']} 条，已跳过 {vstats['hits']} 次重复校验）"
            )
        else:
            lines.append("⚡ 元校验加速：已关闭")
        stat = self.last_stats.get(umo)
        if stat:
            lines.append(
                f"上次精简：{stat['original_count']} → 常驻 {stat['visible_count']} + 抽屉 {stat['hidden_count']}"
            )
            lines.append(
                f"Schema 体积：{stat['original_bytes'] / 1024:.1f} KB → {stat['visible_bytes'] / 1024:.1f} KB"
                f"（省 ~{stat['saved_tokens_est']:,} tokens，抽屉已调用 {stat['drawer_calls']} 次）"
            )
        else:
            lines.append("本会话暂无精简记录。")
        pins = self.pin_store.get_active_pins(umo)
        if pins:
            now = time.time()
            desc = []
            for p in pins:
                if p["expires_at"] is None:
                    desc.append(f"{p['target']}(永久)")
                else:
                    remain = max(int((p["expires_at"] - now) / 60), 0)
                    desc.append(f"{p['target']}(剩 {remain} 分钟)")
            lines.append("已钉住：" + "、".join(desc))
        else:
            lines.append("当前无钉住项。")
        yield event.plain_result("\n".join(lines))

    @tools_group.command("list")
    async def tools_list(
        self, event: AstrMessageEvent, category: str = ""
    ) -> AsyncGenerator[Any, None]:
        """查看抽屉中的隐藏工具分类或指定分类工具"""
        umo = event.unified_msg_origin
        hidden = self._last_hidden.get(umo)
        if hidden is None:
            metas = [
                _tool_to_meta(t)
                for t in (self.context.get_llm_tool_manager().get_registered_tools() or [])
            ]
            _, hidden = partition_tools(
                metas,
                config=self._build_config_view(),
                active_pins=self.pin_store.get_active_pins(umo),
                full_mode=self.pin_store.is_full_mode(umo),
            )
        if not hidden:
            yield event.plain_result("📭 当前没有隐藏在抽屉里的工具。")
            return
        cat_text = (category or "").strip()
        if not cat_text:
            index = search_hidden_tools(hidden)
            lines = [f"🗂 抽屉共收纳 {index['total_hidden']} 个工具："]
            for item in index["categories"]:
                lines.append(
                    f"• {item['label']} ({item['category']})：{item['count']} 个，如 {', '.join(item['sample_tools'][:3])}"
                )
            lines.append("发送 /tools list <分类名> 可查看该分类全部工具。")
            yield event.plain_result("\n".join(lines))
            return
        key = resolve_category_alias(cat_text)
        if key is None:
            available = "、".join(spec["label"] for spec in CATEGORY_SPECS.values())
            yield event.plain_result(f"未识别分类 `{cat_text}`，可用分类：{available}。")
            return
        names = [t.name for t in hidden if t.category == key]
        label = CATEGORY_SPECS[key]["label"]
        yield event.plain_result(
            f"📂 {label}（{len(names)} 个）：\n" + (", ".join(names) if names else "无")
        )

    @tools_group.command("pin")
    async def tools_pin(
        self, event: AstrMessageEvent, target: str, minutes: int | None = None
    ) -> AsyncGenerator[Any, None]:
        """临时把某分类或工具钉回桌面"""
        umo = event.unified_msg_origin
        if minutes is None:
            minutes = int(_cfg_get(self.config, "default_pin_ttl_minutes", 60) or 0)
        record = self.pin_store.pin(umo, target, ttl_minutes=minutes)
        ttl_text = "永久" if minutes <= 0 else f"{minutes} 分钟"
        kind_text = "分类" if record["kind"] == "category" else "工具匹配"
        yield event.plain_result(
            f"📌 已钉住{kind_text} `{record['target']}`（{ttl_text}），下一轮请求起常驻桌面。"
        )

    @tools_group.command("unpin")
    async def tools_unpin(
        self, event: AstrMessageEvent, target: str
    ) -> AsyncGenerator[Any, None]:
        """取消钉住的分类或工具"""
        removed = self.pin_store.unpin(event.unified_msg_origin, target)
        yield event.plain_result(
            f"✅ 已取消钉住 `{target}`。" if removed else f"ℹ️ 没有找到 `{target}` 的钉住记录。"
        )

    @tools_group.command("full")
    async def tools_full(self, event: AstrMessageEvent) -> AsyncGenerator[Any, None]:
        """当前会话切换为全量工具模式"""
        self.pin_store.set_full_mode(event.unified_msg_origin, True)
        yield event.plain_result("🗃 当前会话已切换为全量工具模式（发送 /tools slim 切回精简）。")

    @tools_group.command("slim")
    async def tools_slim(self, event: AstrMessageEvent) -> AsyncGenerator[Any, None]:
        """当前会话切回按需精简模式"""
        self.pin_store.set_full_mode(event.unified_msg_origin, False)
        yield event.plain_result("🧰 当前会话已切回按需精简模式。")

    @tools_group.command("on")
    async def tools_on(self, event: AstrMessageEvent) -> AsyncGenerator[Any, None]:
        """全局开启按需工具箱（仅管理员）"""
        if not event.is_admin():
            yield event.plain_result("⚠️ 仅管理员可修改全局开关。")
            return
        self.config["enabled"] = True
        save = getattr(self.config, "save_config", None)
        if callable(save):
            save()
        yield event.plain_result("✅ 按需工具箱已全局开启。")

    @tools_group.command("off")
    async def tools_off(self, event: AstrMessageEvent) -> AsyncGenerator[Any, None]:
        """全局关闭按需工具箱（仅管理员）"""
        if not event.is_admin():
            yield event.plain_result("⚠️ 仅管理员可修改全局开关。")
            return
        self.config["enabled"] = False
        save = getattr(self.config, "save_config", None)
        if callable(save):
            save()
        yield event.plain_result("✅ 按需工具箱已全局关闭。")
