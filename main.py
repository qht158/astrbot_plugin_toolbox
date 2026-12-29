# -*- coding: utf-8 -*-
"""AstrBot 插件：按需工具箱与加速套件（插件自动检测 + 可视化面板 + 自动无感开新窗）。"""

from __future__ import annotations

import asyncio
import difflib
import inspect
import json
import time
from collections.abc import AsyncGenerator
from contextlib import aclosing
from datetime import datetime, timezone
from typing import Any

import mcp
from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, MessageChain, filter
from astrbot.api.message_components import Plain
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
        coerce_tool_arguments,
        explain_tool_visibility,
        get_validation_cache_stats,
        install_tool_schema_validation_cache,
        mask_umo,
        parse_pattern_list,
        parse_tool_arguments,
        partition_tools,
        resolve_category_alias,
        search_hidden_tools,
        should_handle_session,
        uninstall_tool_schema_validation_cache,
    )
    from .discovery import (
        SourceRecord,
        discover_local_sources,
        get_star_registries,
        sync_dynamic_schema_options,
        tool_to_meta,
    )
    from .window_core import (
        DEFAULT_WINDOW_CONFIG,
        ConversationStats,
        evaluate_rollover,
        extract_clean_recent_turns,
        list_recent_conversations_sync,
        query_conversation_stats_sync,
        resolve_db_path,
        resolve_window_config,
        should_handle_window_session,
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
        coerce_tool_arguments,
        explain_tool_visibility,
        get_validation_cache_stats,
        install_tool_schema_validation_cache,
        mask_umo,
        parse_pattern_list,
        parse_tool_arguments,
        partition_tools,
        resolve_category_alias,
        search_hidden_tools,
        should_handle_session,
        uninstall_tool_schema_validation_cache,
    )
    from discovery import (  # type: ignore[no-redef]
        SourceRecord,
        discover_local_sources,
        get_star_registries,
        sync_dynamic_schema_options,
        tool_to_meta,
    )
    from window_core import (  # type: ignore[no-redef]
        DEFAULT_WINDOW_CONFIG,
        ConversationStats,
        evaluate_rollover,
        extract_clean_recent_turns,
        list_recent_conversations_sync,
        query_conversation_stats_sync,
        resolve_db_path,
        resolve_window_config,
        should_handle_window_session,
    )


PLUGIN_NAME = "astrbot_plugin_toolbox"


def _cfg_get(cfg: Any, key: str, default: Any = None) -> Any:
    if cfg is None:
        return default
    try:
        value = cfg.get(key, default)
    except AttributeError:
        value = getattr(cfg, key, default)
    return default if value is None else value


def _cfg_int(cfg: Any, key: str, default: int) -> int:
    try:
        val = _cfg_get(cfg, key, default)
        if isinstance(val, bool):
            return default
        return int(val)
    except (TypeError, ValueError):
        return default


def _cfg_float(cfg: Any, key: str, default: float) -> float:
    try:
        val = _cfg_get(cfg, key, default)
        if isinstance(val, bool):
            return default
        return float(val)
    except (TypeError, ValueError):
        return default


def _save_plugin_config(cfg: Any) -> bool:
    save = getattr(cfg, "save_config", None)
    if callable(save):
        save()
        return True
    return False


async def _read_web_request_json() -> dict[str, Any]:
    """从 AstrBot 官方插件 Web 通道、v4 兼容层或 Quart 兼容层读取 POST JSON 请求体。

    v2.1.0：优先使用官方的 ``astrbot.api.web.request``；三条路径都不可用时抛错，
    不再静默返回空字典（那会让「保存」看起来成功但实际什么都没改）。
    """
    for mod_path, attr in (
        ("astrbot.api.web", "request"),
        ("astrbot.dashboard.plugin_request", "request"),
        ("quart", "request"),
    ):
        try:
            mod = __import__(mod_path, fromlist=[attr])
            req = getattr(mod, attr, None)
            if req is None:
                continue
            get_json = getattr(req, "get_json", None) or getattr(req, "json", None)
            if callable(get_json):
                try:
                    data = get_json(silent=True)
                except TypeError:
                    data = get_json()
                if inspect.isawaitable(data):
                    data = await data
                if isinstance(data, dict):
                    return data
        except Exception:
            continue
    raise RuntimeError("无法读取请求体：未找到可用的插件 Web 请求上下文")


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
        full_schema = bool(kwargs.get("full_schema") or False)
        result = search_hidden_tools(
            hidden_tools,
            query=query,
            category=category,
            limit=limit,
            full_schema=full_schema,
        )
        result["hint"] = (
            "找到目标工具后，请调用 toolbox_call(name=工具名, arguments={参数}) 直接执行；"
            "参数不确定时可用 toolbox_search(full_schema=true) 取完整定义。"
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
        target_meta, target_tool = entry
        try:
            parsed_args = parse_tool_arguments(kwargs.get("arguments"))
            parsed_args = coerce_tool_arguments(
                parsed_args, getattr(target_tool, "parameters", None) or target_meta.parameters
            )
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
    cat_samples = "、".join(
        spec["label"]
        for key, spec in CATEGORY_SPECS.items()
        if key != "other"
    )
    tool = ToolboxSearchTool(
        name="toolbox_search",
        description=(
            "【按需工具箱】检索已收纳的低频扩展工具。不传参数返回分类索引；"
            "传 query（工具名、插件/MCP 名称或中英文关键词）或 category（分类名）"
            "返回匹配工具的名称、说明与参数 schema（默认精简版，full_schema=true 返回完整定义）。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "搜索关键词、工具名或插件/MCP 名称",
                },
                "category": {
                    "type": "string",
                    "description": f"可选分类过滤，如 {cat_samples}",
                },
                "limit": {
                    "type": "integer",
                    "description": "最多返回条数，默认 10",
                    "default": 10,
                },
                "full_schema": {
                    "type": "boolean",
                    "description": "是否返回完整参数 schema，默认 false（精简版）",
                    "default": False,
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


def _optional_filter_hook(attr_name: str):
    """兼容旧版 AstrBot：缺少生命周期装饰器时降级为普通方法。"""
    hook = getattr(filter, attr_name, None)
    if callable(hook):
        return hook()
    return lambda fn: fn


@register(
    PLUGIN_NAME,
    "qht158",
    "按需工具箱与加速套件：自动扫描插件/MCP、可视化勾选常驻工具、Schema 元校验缓存与自动无感开新窗",
    "2.1.0",
)
class ToolboxPlugin(Star):
    """集按需工具瘦身、自动插件/MCP 发现、独立可视化面板与自动无感开新窗于一体。"""

    def __init__(self, context: Context, config: AstrBotConfig | None = None) -> None:
        super().__init__(context, config)
        self.config = config if config is not None else {}
        self.pin_store = SessionPinStore()
        self.last_stats: dict[str, dict[str, Any]] = {}
        self._last_hidden: dict[str, list[ToolMeta]] = {}
        self._observed_tools: dict[str, ToolMeta] = {}
        self._cached_sources: list[SourceRecord] = []
        self._cached_all_tools: list[ToolMeta] = []
        self._last_scan_time: str = ""

        # 自动开新窗状态
        self._window_locks: dict[str, asyncio.Lock] = {}
        self._window_locks_guard = asyncio.Lock()
        self.last_rollover: dict[str, dict[str, Any]] = {}
        self.total_rollovers: int = 0
        # 只读窗口统计的短缓存：避免短时间内重复扫 payload
        self._stats_cache: dict[tuple[str, str], tuple[float, Any]] = {}
        self._stats_cache_ttl: float = 30.0
        self._windows_cache: tuple[float, list[ConversationStats]] | None = None
        self._windows_cache_ttl: float = 5.0

        # Schema 元校验缓存加速
        self._validation_cache_enabled = bool(
            _cfg_get(self.config, "skip_redundant_tool_validation", True)
        )
        if self._validation_cache_enabled:
            install_tool_schema_validation_cache()

        self._register_web_apis()
        self.refresh_discovered_sources()

    async def terminate(self) -> None:
        """插件卸载或重载时还原 jsonschema.validate，避免残留。"""
        if self._validation_cache_enabled:
            uninstall_tool_schema_validation_cache()
            self._validation_cache_enabled = False

    # ------------------------------------------------------------------
    # 本地插件与 MCP 自动扫描 & 动态配置 Schema 同步
    # ------------------------------------------------------------------

    def refresh_discovered_sources(
        self,
        *,
        stars_override: list[Any] | None = None,
        star_map_override: dict[str, Any] | None = None,
        registered_tools_override: list[Any] | None = None,
        mcp_servers_override: list[str] | None = None,
    ) -> tuple[list[SourceRecord], list[ToolMeta]]:
        """重新扫描本机已装插件、MCP 服务与所有已知工具，并刷新原生配置页选项。"""
        sources, all_tools = discover_local_sources(
            self.context,
            observed_tools=self._observed_tools,
            stars_override=stars_override,
            star_map_override=star_map_override,
            registered_tools_override=registered_tools_override,
            mcp_servers_override=mcp_servers_override,
        )
        self._cached_sources = sources
        self._cached_all_tools = all_tools
        self._last_scan_time = time.strftime("%Y-%m-%d %H:%M:%S")
        try:
            sync_dynamic_schema_options(self.config, sources)
        except Exception as exc:
            logger.debug("[Toolbox] 同步动态配置选项失败: %s", exc)
        return sources, all_tools

    @_optional_filter_hook("on_astrbot_loaded")
    async def on_astrbot_ready(self) -> None:
        """全部插件加载完毕后刷新一次，保证排在后面加载的插件也能自动入列。"""
        self.refresh_discovered_sources()

    @_optional_filter_hook("on_plugin_loaded")
    async def on_other_plugin_loaded(self, *_args: Any, **_kwargs: Any) -> None:
        self.refresh_discovered_sources()

    @_optional_filter_hook("on_plugin_unloaded")
    async def on_other_plugin_unloaded(self, *_args: Any, **_kwargs: Any) -> None:
        self.refresh_discovered_sources()

    def _build_config_view(self) -> dict[str, Any]:
        cfg = dict(self.config) if isinstance(self.config, dict) else {}
        if "always_visible_patterns" not in cfg:
            raw = _cfg_get(self.config, "core_patterns", None)
            if raw is not None and raw != "":
                cfg["always_visible_patterns"] = parse_pattern_list(raw)
        return cfg

    def _get_window_cfg(self) -> dict[str, Any]:
        return resolve_window_config(
            self.config if isinstance(self.config, dict) else {}
        )

    def _reset_session_view(self, umo: str | None = None) -> None:
        """清空指定会话（或全部会话）的瘦身展示缓存，避免展示过期统计。"""
        if umo is None:
            self._last_hidden.clear()
            self.last_stats.clear()
            return
        self._last_hidden.pop(umo, None)
        self.last_stats.pop(umo, None)

    def _apply_validation_cache_setting(self, enabled: bool) -> None:
        if enabled and not self._validation_cache_enabled:
            install_tool_schema_validation_cache()
            self._validation_cache_enabled = True
        elif not enabled and self._validation_cache_enabled:
            uninstall_tool_schema_validation_cache()
            self._validation_cache_enabled = False

    # ------------------------------------------------------------------
    # 模块一：自动无感开新窗
    # ------------------------------------------------------------------

    async def _get_window_lock(self, umo: str) -> asyncio.Lock:
        async with self._window_locks_guard:
            lock = self._window_locks.get(umo)
            if lock is None:
                lock = asyncio.Lock()
                self._window_locks[umo] = lock
            return lock

    async def _load_window_stats(
        self, cid: str
    ) -> tuple[ConversationStats | None, str | None]:
        db_path = resolve_db_path(self.context.conversation_manager)
        wcfg = self._get_window_cfg()
        min_events = self._min_events_for_bytes(wcfg)
        cache_key = (db_path, cid)
        cached = self._stats_cache.get(cache_key)
        now = time.monotonic()
        if cached is not None and now - cached[0] <= self._stats_cache_ttl:
            return cached[1]
        result = await asyncio.to_thread(
            query_conversation_stats_sync, db_path, cid, min_events
        )
        if result[0] is not None:
            self._stats_cache[cache_key] = (now, result)
            if len(self._stats_cache) > 256:
                for key in list(self._stats_cache.keys())[:64]:
                    self._stats_cache.pop(key, None)
        return result

    @staticmethod
    def _min_events_for_bytes(wcfg: dict[str, Any]) -> int:
        """事件数低于软阈值的 5% 时跳过 payload 体积扫描，降低每条消息的读盘量。"""
        max_events = _cfg_int(wcfg, "max_events", 600)
        if max_events <= 0:
            return 0
        return max(1, int(max_events * 0.05))

    async def _load_carried_turns(self, umo: str, cid: str) -> list[dict[str, str]]:
        conv = await self.context.conversation_manager.get_conversation(umo, cid)
        if conv is None:
            return []
        raw_history = getattr(conv, "history", None)
        if isinstance(raw_history, str):
            try:
                messages = json.loads(raw_history) if raw_history.strip() else []
            except (json.JSONDecodeError, TypeError):
                messages = []
        elif isinstance(raw_history, list):
            messages = raw_history
        else:
            messages = []
        wcfg = self._get_window_cfg()
        carry_turns = _cfg_int(wcfg, "carry_recent_turns", 4)
        max_chars = _cfg_int(wcfg, "max_chars_per_carried_msg", 1200)
        return extract_clean_recent_turns(messages, carry_turns, max_chars)

    async def _do_rollover(
        self,
        umo: str,
        cid: str,
        stats: ConversationStats,
        platform_id: str | None,
        reason: str,
    ) -> tuple[str, int]:
        """执行切窗；返回 (新窗口 id, 携带消息数)。

        v2.1.0：若提取不到可携带的干净对话且未开启 ``allow_empty_rollover``，
        则放弃本次切窗并返回原窗口 id（调用方据此识别「已跳过」），
        避免静默创建一个空白窗口导致上下文全丢。
        """
        carried = await self._load_carried_turns(umo, cid)
        wcfg = self._get_window_cfg()
        if not carried and not bool(wcfg.get("allow_empty_rollover", False)):
            logger.warning(
                "[AutoNewWindow] 会话 %s 未提取到可携带的干净对话，放弃本次切窗（原因=%s）",
                mask_umo(umo),
                reason,
            )
            return cid, 0
        new_cid = await self.context.conversation_manager.new_conversation(
            umo,
            platform_id=platform_id,
            content=carried or None,
            persona_id=stats.persona_id,
        )
        record = {
            "time": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC"),
            "old_cid": cid,
            "new_cid": new_cid,
            "reason": reason,
            "event_count": stats.event_count,
            "total_bytes": stats.total_bytes,
            "carried_messages": len(carried),
        }
        self.last_rollover[umo] = record
        self.total_rollovers += 1
        logger.info(
            "[AutoNewWindow] 会话 %s 已切换新窗口：%s -> %s，原因=%s，"
            "原消息数=%d，原体积=%.2f MB，携带消息=%d 条",
            mask_umo(umo),
            cid[:8],
            new_cid[:8],
            reason,
            stats.event_count,
            stats.total_bytes / (1024 * 1024),
            len(carried),
        )
        return new_cid, len(carried)

    @filter.event_message_type(filter.EventMessageType.ALL, priority=300000)
    async def on_inbound_message_rollover(self, event: AstrMessageEvent) -> None:
        """入站高优先级只读检查；绝不中断事件传播或覆盖正常回复。"""
        try:
            wcfg = self._get_window_cfg()
            if not wcfg.get("enabled", True):
                return
            text = (event.get_message_str() or "").strip()
            if text.startswith("/"):
                return
            umo = getattr(event, "unified_msg_origin", "") or ""
            if not umo:
                return
            is_priv = bool(event.is_private_chat())
            if not should_handle_window_session(
                umo, is_priv, wcfg, self._build_config_view()
            ):
                return

            lock = await self._get_window_lock(umo)
            async with lock:
                cid = await self.context.conversation_manager.get_curr_conversation_id(
                    umo
                )
                if not cid:
                    return
                stats, platform_id = await self._load_window_stats(cid)
                if stats is None:
                    return
                should, reason = evaluate_rollover(stats, wcfg)
                if wcfg.get("debug_log", False):
                    logger.debug(
                        "[AutoNewWindow] umo=%s cid=%s messages=%d bytes=%d idle=%.1fm -> %s (%s)",
                        mask_umo(umo),
                        cid[:8],
                        stats.event_count,
                        stats.total_bytes,
                        stats.idle_minutes,
                        should,
                        reason,
                    )
                if not should:
                    return
                new_cid, carried_count = await self._do_rollover(
                    umo, cid, stats, platform_id, reason
                )
                if new_cid == cid:
                    return
                if wcfg.get("notify_user", False):
                    try:
                        await event.send(
                            MessageChain(
                                [
                                    Plain(
                                        f"🔄 已自动整理会话上下文（携带最近 {carried_count} 条对话），继续聊吧～"
                                    )
                                ]
                            )
                        )
                    except Exception as exc:
                        logger.warning("[AutoNewWindow] 发送换窗提示失败: %s", exc)
        except Exception as exc:
            logger.warning("[AutoNewWindow] 自动换窗检查异常: %s", exc, exc_info=True)

    # ------------------------------------------------------------------
    # 模块二：按需工具箱（工具瘦身 + 动态工具观测）
    # ------------------------------------------------------------------

    @filter.on_llm_request(priority=-50000)
    async def slim_tools_on_request(
        self, event: AstrMessageEvent, req: Any
    ) -> None:
        """精简本轮请求的工具集，并挂载 toolbox_search / toolbox_call。"""
        try:
            umo = getattr(event, "unified_msg_origin", "") or ""
            tool_set = getattr(req, "func_tool", None)
            if not isinstance(tool_set, ToolSet) or not tool_set.tools:
                return

            raw_tools = [
                t for t in tool_set.tools if t.name not in TOOLBOX_META_TOOL_NAMES
            ]
            # 注册表只取一次：旧实现对每个工具都完整拷贝一份 star_registry / star_map
            stars, smap = get_star_registries()
            metas = [tool_to_meta(t, stars=stars, star_map=smap) for t in raw_tools]

            # 记录动态挂载的工具（例如 on_llm_request 才动态注入的插件工具）
            discovered_new = False
            for m in metas:
                prev = self._observed_tools.get(m.name)
                if prev is None or (
                    prev.origin_type == "unknown" and m.origin_type != "unknown"
                ):
                    self._observed_tools[m.name] = m
                    discovered_new = True
            if discovered_new:
                self.refresh_discovered_sources()

            if not should_handle_session(umo, self.config):
                self._reset_session_view(umo)
                return

            cfg_view = self._build_config_view()
            full_mode = self.pin_store.is_full_mode(umo)
            pins = self.pin_store.get_active_pins(umo)
            visible_metas, hidden_metas = partition_tools(
                metas, config=cfg_view, active_pins=pins, full_mode=full_mode
            )
            if not hidden_metas:
                self._reset_session_view(umo)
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

            default_limit = _cfg_int(self.config, "max_search_results", 10)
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
                tool_to_meta(t, stars=stars, star_map=smap).bytes_size
                for t in (search_tool, call_tool)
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
                    mask_umo(umo),
                    len(metas),
                    len(visible_tools) + 2,
                    len(hidden_metas),
                    total_bytes / 1024,
                    visible_bytes / 1024,
                    saved_bytes // 3,
                )
        except Exception as exc:
            logger.warning("[Toolbox] 精简工具集异常，保持原工具集: %s", exc, exc_info=True)

    # ------------------------------------------------------------------
    # WebUI 独立可视化面板后端 API（方案 B）
    # ------------------------------------------------------------------

    def _register_web_apis(self) -> None:
        register_api = getattr(self.context, "register_web_api", None)
        if not callable(register_api):
            return
        routes = [
            (f"/{PLUGIN_NAME}/overview", self._web_api_overview, ["GET"], "获取工具箱与自动开新窗完整状态"),
            (f"/{PLUGIN_NAME}/rescan", self._web_api_rescan, ["POST"], "重新扫描本机插件、MCP 与工具"),
            (f"/{PLUGIN_NAME}/save_selection", self._web_api_save_selection, ["POST"], "保存插件/MCP 与单工具常驻选择"),
            (f"/{PLUGIN_NAME}/save_settings", self._web_api_save_settings, ["POST"], "保存工具箱与自动开新窗配置"),
            (f"/{PLUGIN_NAME}/window_rollover", self._web_api_window_rollover, ["POST"], "手动对指定会话执行无感切窗"),
            (f"/{PLUGIN_NAME}/session_action", self._web_api_session_action, ["POST"], "管理会话置顶与全量模式"),
        ]
        for route, handler, methods, desc in routes:
            try:
                register_api(route, handler, methods, desc)
            except Exception as exc:
                logger.warning("[Toolbox] 注册 WebUI 接口 %s 失败: %s", route, exc)

    def build_overview_payload(
        self,
        *,
        rescan: bool = False,
        conversations: list[ConversationStats] | None = None,
        stars_override: list[Any] | None = None,
        star_map_override: dict[str, Any] | None = None,
        registered_tools_override: list[Any] | None = None,
        mcp_servers_override: list[str] | None = None,
    ) -> dict[str, Any]:
        """构建方案 B 独立面板所需的全量状态数据（纯同步，便于测试）。"""
        if (
            rescan
            or stars_override is not None
            or star_map_override is not None
            or registered_tools_override is not None
            or mcp_servers_override is not None
            or not self._cached_sources
        ):
            sources, all_tools = self.refresh_discovered_sources(
                stars_override=stars_override,
                star_map_override=star_map_override,
                registered_tools_override=registered_tools_override,
                mcp_servers_override=mcp_servers_override,
            )
        else:
            sources, all_tools = self._cached_sources, self._cached_all_tools

        cfg_view = self._build_config_view()
        wcfg = self._get_window_cfg()
        visible_sources_set = set(
            parse_pattern_list(cfg_view.get("always_visible_sources", []))
        )
        hidden_sources_set = set(
            parse_pattern_list(cfg_view.get("always_hidden_sources", []))
        )
        visible_patterns = (
            parse_pattern_list(cfg_view.get("always_visible_patterns"))
            if "always_visible_patterns" in cfg_view
            else list(DEFAULT_CORE_PATTERNS)
        )
        hidden_patterns = parse_pattern_list(cfg_view.get("always_hidden_patterns", ""))

        total_tools = 0
        est_visible_tools = 0
        est_hidden_tools = 0
        total_bytes = 0
        est_visible_bytes = 0
        serialized_sources: list[dict[str, Any]] = []

        for rec in sources:
            src_visible = 0
            src_hidden = 0
            src_bytes = 0
            src_vis_bytes = 0
            serialized_tools: list[dict[str, Any]] = []
            for tool in rec.tools:
                is_vis, reason = explain_tool_visibility(tool, config=cfg_view)
                total_tools += 1
                src_bytes += tool.bytes_size
                total_bytes += tool.bytes_size
                if is_vis:
                    src_visible += 1
                    est_visible_tools += 1
                    src_vis_bytes += tool.bytes_size
                    est_visible_bytes += tool.bytes_size
                else:
                    src_hidden += 1
                    est_hidden_tools += 1
                cat_label = CATEGORY_SPECS.get(
                    tool.category, CATEGORY_SPECS["other"]
                )["label"]
                serialized_tools.append(
                    {
                        "name": tool.name,
                        "description": (tool.description or "")[:180],
                        "category": tool.category,
                        "category_label": cat_label,
                        "bytes_size": tool.bytes_size,
                        "visible": is_vis,
                        "reason": reason,
                    }
                )

            if rec.source_id in hidden_sources_set:
                source_policy = "hidden"
            elif rec.source_id in visible_sources_set:
                source_policy = "visible"
            else:
                source_policy = "auto"

            serialized_sources.append(
                {
                    "source_id": rec.source_id,
                    "origin_type": rec.origin_type,
                    "name": rec.name,
                    "display_name": rec.display_name,
                    "version": rec.version,
                    "description": rec.description[:160],
                    "activated": rec.activated,
                    "reserved": rec.reserved,
                    "policy": source_policy,
                    "tool_count": len(rec.tools),
                    "visible_count": src_visible,
                    "hidden_count": src_hidden,
                    "total_bytes": src_bytes,
                    "visible_bytes": src_vis_bytes,
                    "tools": serialized_tools,
                }
            )

        est_saved_bytes = max(total_bytes - est_visible_bytes, 0)
        window_rows: list[dict[str, Any]] = []
        for st in conversations or []:
            umo_text = str(st.umo or "")
            umo_parts = umo_text.split(":", 2) if ":" in umo_text else []
            raw_plat = str(st.platform_id or "").strip()
            if raw_plat and raw_plat.lower() != "unknown":
                adapter = raw_plat
            elif umo_parts and umo_parts[0].strip():
                adapter = umo_parts[0].strip()
            elif umo_text.strip():
                adapter = umo_text.strip()
            else:
                adapter = "unknown"

            chat_type = ""
            if len(umo_parts) >= 2:
                msg_kind = umo_parts[1].strip().lower()
                if "friend" in msg_kind or "private" in msg_kind:
                    chat_type = "private"
                elif "group" in msg_kind:
                    chat_type = "group"
            target_id = umo_parts[2].strip() if len(umo_parts) >= 3 and umo_parts[2].strip() else umo_text
            is_private = chat_type == "private" or (
                not chat_type and "private" in umo_text.lower()
            )
            in_scope = should_handle_window_session(
                umo_text, is_private, wcfg, cfg_view
            )
            if in_scope:
                should, reason = evaluate_rollover(st, wcfg)
            else:
                should, reason = False, "out_of_scope"

            window_rows.append(
                {
                    "umo": umo_text,
                    "adapter": adapter,
                    "chat_type": chat_type,
                    "target_id": target_id,
                    "conversation_id": st.conversation_id,
                    "short_cid": st.conversation_id[:8],
                    "platform_id": st.platform_id or "",
                    "persona_id": st.persona_id or "",
                    "event_count": st.event_count,
                    "size_mb": round(st.total_bytes / (1024 * 1024), 2),
                    "age_days": round(st.age_days, 2),
                    "idle_minutes": round(st.idle_minutes, 1),
                    "should_rollover": should,
                    "status_reason": reason or "healthy",
                    "last_rollover": self.last_rollover.get(st.umo),
                }
            )

        return {
            "version": "2.1.0",
            "last_scan_time": self._last_scan_time,
            "summary": {
                "total_sources": len(serialized_sources),
                "plugin_count": sum(1 for s in serialized_sources if s["origin_type"] == "plugin"),
                "mcp_count": sum(1 for s in serialized_sources if s["origin_type"] == "mcp"),
                "total_tools": total_tools,
                "estimated_visible_tools": est_visible_tools,
                "estimated_hidden_tools": est_hidden_tools,
                "total_bytes": total_bytes,
                "estimated_visible_bytes": est_visible_bytes,
                "estimated_saved_bytes": est_saved_bytes,
                "estimated_saved_tokens": est_saved_bytes // 3,
                "validation_cache": get_validation_cache_stats(),
                "window_enabled": bool(wcfg.get("enabled", True)),
                "total_rollovers": self.total_rollovers,
                "tracked_windows": len(window_rows),
            },
            "toolbox_config": {
                "enabled": bool(_cfg_get(self.config, "enabled", True)),
                "scope_mode": str(_cfg_get(self.config, "scope_mode", "all")),
                "whitelist_umos": str(_cfg_get(self.config, "whitelist_umos", "")),
                "min_tools_to_activate": _cfg_int(self.config, "min_tools_to_activate", 30),
                "always_visible_sources": sorted(visible_sources_set),
                "always_hidden_sources": sorted(hidden_sources_set),
                "always_visible_patterns": visible_patterns,
                "always_hidden_patterns": hidden_patterns,
                "default_pin_ttl_minutes": _cfg_int(self.config, "default_pin_ttl_minutes", 60),
                "max_search_results": _cfg_int(self.config, "max_search_results", 10),
                "skip_redundant_tool_validation": bool(
                    _cfg_get(self.config, "skip_redundant_tool_validation", True)
                ),
                "inject_prompt_hint": bool(_cfg_get(self.config, "inject_prompt_hint", True)),
                "log_details": bool(_cfg_get(self.config, "log_details", True)),
            },
            "window_config": wcfg,
            "sources": serialized_sources,
            "windows": window_rows,
            "session_stats": [
                {"umo": umo, **stat}
                for umo, stat in sorted(
                    self.last_stats.items(),
                    key=lambda kv: str(kv[1].get("time", "")),
                    reverse=True,
                )
            ],
            "session_pins": self.pin_store.snapshot_all(),
        }

    def apply_selection_update(self, payload: dict[str, Any]) -> dict[str, Any]:
        """更新插件/MCP 整组选择与单工具常驻/隐藏覆盖并持久化。"""
        if not isinstance(payload, dict):
            raise ValueError("请求体必须是 JSON 对象")
        if not payload:
            raise ValueError("请求体为空，未收到任何需要保存的字段")

        if "always_visible_sources" in payload:
            self.config["always_visible_sources"] = parse_pattern_list(
                payload.get("always_visible_sources")
            )
        if "always_hidden_sources" in payload:
            self.config["always_hidden_sources"] = parse_pattern_list(
                payload.get("always_hidden_sources")
            )
        if "always_visible_patterns" in payload:
            pats = parse_pattern_list(payload.get("always_visible_patterns"))
            self.config["always_visible_patterns"] = ", ".join(pats)
        if "always_hidden_patterns" in payload:
            pats = parse_pattern_list(payload.get("always_hidden_patterns"))
            self.config["always_hidden_patterns"] = ", ".join(pats)

        _save_plugin_config(self.config)
        self._reset_session_view()
        return self.build_overview_payload(rescan=False)

    def apply_settings_update(self, payload: dict[str, Any]) -> dict[str, Any]:
        """更新工具箱全局配置与自动开新窗配置并持久化。"""
        if not isinstance(payload, dict):
            raise ValueError("请求体必须是 JSON 对象")
        if not payload:
            raise ValueError("请求体为空，未收到任何需要保存的字段")

        tb = payload.get("toolbox")
        if isinstance(tb, dict):
            if "enabled" in tb:
                self.config["enabled"] = bool(tb["enabled"])
            if "scope_mode" in tb and str(tb["scope_mode"]) in ("all", "private_only", "whitelist"):
                self.config["scope_mode"] = str(tb["scope_mode"])
            if "whitelist_umos" in tb:
                self.config["whitelist_umos"] = str(tb["whitelist_umos"] or "")
            if "min_tools_to_activate" in tb:
                self.config["min_tools_to_activate"] = max(0, int(tb["min_tools_to_activate"]))
            if "default_pin_ttl_minutes" in tb:
                self.config["default_pin_ttl_minutes"] = max(0, int(tb["default_pin_ttl_minutes"]))
            if "max_search_results" in tb:
                self.config["max_search_results"] = max(1, min(30, int(tb["max_search_results"])))
            if "skip_redundant_tool_validation" in tb:
                val = bool(tb["skip_redundant_tool_validation"])
                self.config["skip_redundant_tool_validation"] = val
                self._apply_validation_cache_setting(val)
            if "inject_prompt_hint" in tb:
                self.config["inject_prompt_hint"] = bool(tb["inject_prompt_hint"])
            if "log_details" in tb:
                self.config["log_details"] = bool(tb["log_details"])

        win = payload.get("auto_new_window")
        if isinstance(win, dict):
            current = self._get_window_cfg()
            if "enabled" in win:
                current["enabled"] = bool(win["enabled"])
            if "scope_mode" in win and str(win["scope_mode"]) in (
                "inherit",
                "all",
                "private_only",
                "whitelist",
            ):
                current["scope_mode"] = str(win["scope_mode"])
            if "whitelist_umos" in win:
                current["whitelist_umos"] = str(win["whitelist_umos"] or "")
            if "max_events" in win:
                current["max_events"] = max(0, int(win["max_events"]))
            if "max_size_mb" in win:
                current["max_size_mb"] = max(0.0, float(win["max_size_mb"]))
            if "max_age_days" in win:
                current["max_age_days"] = max(0.0, float(win["max_age_days"]))
            if "min_idle_minutes" in win:
                current["min_idle_minutes"] = max(0.0, float(win["min_idle_minutes"]))
            if "enable_hard_limit" in win:
                current["enable_hard_limit"] = bool(win["enable_hard_limit"])
            if "hard_multiplier" in win:
                current["hard_multiplier"] = max(1.1, float(win["hard_multiplier"]))
            if "carry_recent_turns" in win:
                current["carry_recent_turns"] = max(0, int(win["carry_recent_turns"]))
            if "max_chars_per_carried_msg" in win:
                current["max_chars_per_carried_msg"] = max(0, int(win["max_chars_per_carried_msg"]))
            if "notify_user" in win:
                current["notify_user"] = bool(win["notify_user"])
            if "debug_log" in win:
                current["debug_log"] = bool(win["debug_log"])
            if "allow_empty_rollover" in win:
                current["allow_empty_rollover"] = bool(win["allow_empty_rollover"])
            self.config["auto_new_window"] = current

        _save_plugin_config(self.config)
        self._reset_session_view()
        return self.build_overview_payload(rescan=False)

    async def _list_live_windows(self) -> list[ConversationStats]:
        try:
            conv_mgr = getattr(self.context, "conversation_manager", None)
            if conv_mgr is None:
                return []
            now = time.monotonic()
            cached = self._windows_cache
            if cached is not None and now - cached[0] <= self._windows_cache_ttl:
                return list(cached[1])
            db_path = resolve_db_path(conv_mgr)
            min_events = self._min_events_for_bytes(self._get_window_cfg())
            windows = await asyncio.to_thread(
                list_recent_conversations_sync, db_path, 80, min_events
            )
            self._windows_cache = (now, list(windows))
            return windows
        except Exception as exc:
            logger.debug("[Toolbox] 读取活跃会话窗口列表失败: %s", exc)
            return []

    async def _web_api_overview(self) -> dict[str, Any]:
        windows = await self._list_live_windows()
        return {
            "status": "ok",
            "data": self.build_overview_payload(rescan=False, conversations=windows),
        }

    async def _web_api_rescan(self) -> dict[str, Any]:
        windows = await self._list_live_windows()
        return {
            "status": "ok",
            "data": self.build_overview_payload(rescan=True, conversations=windows),
        }

    async def _web_api_save_selection(self) -> dict[str, Any]:
        try:
            body = await _read_web_request_json()
            data = self.apply_selection_update(body)
            data["windows"] = self.build_overview_payload(
                conversations=await self._list_live_windows()
            )["windows"]
            return {"status": "ok", "data": data}
        except Exception as exc:
            return {"status": "error", "message": f"保存工具选择失败：{exc}"}

    async def _web_api_save_settings(self) -> dict[str, Any]:
        try:
            body = await _read_web_request_json()
            data = self.apply_settings_update(body)
            data["windows"] = self.build_overview_payload(
                conversations=await self._list_live_windows()
            )["windows"]
            return {"status": "ok", "data": data}
        except Exception as exc:
            return {"status": "error", "message": f"保存配置失败：{exc}"}

    async def _web_api_window_rollover(self) -> dict[str, Any]:
        try:
            body = await _read_web_request_json()
            umo = str(body.get("umo") or "").strip()
            if not umo:
                return {"status": "error", "message": "缺少会话 UMO"}
            lock = await self._get_window_lock(umo)
            async with lock:
                cid = await self.context.conversation_manager.get_curr_conversation_id(umo)
                if not cid:
                    return {"status": "error", "message": "该会话当前没有活跃窗口"}
                stats, platform_id = await self._load_window_stats(cid)
                if stats is None:
                    return {"status": "error", "message": "未在数据库中找到该会话窗口记录"}
                new_cid, carried = await self._do_rollover(
                    umo, cid, stats, platform_id, "dashboard_manual"
                )
            if new_cid == cid:
                return {
                    "status": "error",
                    "message": "未提取到可携带的干净对话，已放弃切窗（可在设置中允许空窗切换）",
                }
            windows = await self._list_live_windows()
            return {
                "status": "ok",
                "data": {
                    "old_cid": cid,
                    "new_cid": new_cid,
                    "carried_messages": carried,
                    "overview": self.build_overview_payload(conversations=windows),
                },
            }
        except Exception as exc:
            return {"status": "error", "message": f"手动切窗失败：{exc}"}

    async def _web_api_session_action(self) -> dict[str, Any]:
        try:
            body = await _read_web_request_json()
            umo = str(body.get("umo") or "").strip()
            action = str(body.get("action") or "").strip()
            if not umo:
                return {"status": "error", "message": "缺少会话 UMO"}
            if action == "clear":
                self.pin_store.clear(umo)
            elif action == "full":
                self.pin_store.set_full_mode(umo, True)
            elif action == "slim":
                self.pin_store.set_full_mode(umo, False)
            else:
                return {"status": "error", "message": f"不支持的操作：{action}"}
            self._reset_session_view(umo)
            windows = await self._list_live_windows()
            return {
                "status": "ok",
                "data": self.build_overview_payload(conversations=windows),
            }
        except Exception as exc:
            return {"status": "error", "message": f"会话操作失败：{exc}"}

    # ------------------------------------------------------------------
    # 聊天管理指令：/tools 与 /autonew
    # ------------------------------------------------------------------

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
        wcfg = self._get_window_cfg()
        lines.append(
            f"🪟 自动开新窗：{'已开启' if wcfg.get('enabled', True) else '已关闭'}（本次运行已切窗 {self.total_rollovers} 次）"
        )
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

    @tools_group.command("scan")
    async def tools_scan(self, event: AstrMessageEvent) -> AsyncGenerator[Any, None]:
        """重新扫描本机已安装插件与 MCP 服务"""
        sources, all_tools = self.refresh_discovered_sources()
        with_tools = [s for s in sources if s.tools]
        lines = [
            f"🔎 已扫描本机来源 {len(sources)} 个（含工具 {len(with_tools)} 个，共 {len(all_tools)} 个工具）："
        ]
        for s in with_tools[:15]:
            tag = {"plugin": "插件", "mcp": "MCP", "builtin": "内置"}.get(
                s.origin_type, "其他"
            )
            lines.append(f"• [{tag}] {s.display_name} ({s.source_id})：{len(s.tools)} 个工具")
        if len(with_tools) > 15:
            lines.append(f"…其余 {len(with_tools) - 15} 个来源可在后台「工具箱与加速面板」查看与勾选。")
        yield event.plain_result("\n".join(lines))

    @tools_group.command("list")
    async def tools_list(
        self, event: AstrMessageEvent, category: str = ""
    ) -> AsyncGenerator[Any, None]:
        """查看抽屉中的隐藏工具分类或指定分类工具"""
        umo = event.unified_msg_origin
        if self._cached_sources:
            all_metas = self._cached_all_tools
        else:
            _, all_metas = self.refresh_discovered_sources()
        _, hidden = partition_tools(
            all_metas,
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
            avail = "、".join(spec["label"] for spec in CATEGORY_SPECS.values())
            yield event.plain_result(f"未识别分类 `{cat_text}`，可用分类：{avail}。")
            return
        names = [t.name for t in hidden if t.category == key]
        label = CATEGORY_SPECS[key]["label"]
        yield event.plain_result(
            f"📂 {label}（{len(names)} 个）：\n" + (", ".join(names) if names else "无")
        )

    def _deny_group_non_admin(self, event: AstrMessageEvent) -> str | None:
        """群聊会话状态是整群共享的，只允许管理员修改；私聊不限制。"""
        try:
            if event.is_private_chat():
                return None
        except Exception:
            return None
        try:
            if event.is_admin():
                return None
        except Exception:
            return "无法校验管理员身份，已拒绝修改会话状态。"
        return "群聊中仅管理员可修改工具箱会话状态。"

    @tools_group.command("pin")
    async def tools_pin(
        self, event: AstrMessageEvent, target: str, minutes: int | None = None
    ) -> AsyncGenerator[Any, None]:
        """临时把某分类、插件/MCP（如 plugin:xxx）或工具钉回桌面"""
        denied = self._deny_group_non_admin(event)
        if denied:
            yield event.plain_result(denied)
            return
        umo = event.unified_msg_origin
        if minutes is None:
            minutes = _cfg_int(self.config, "default_pin_ttl_minutes", 60)
        record = self.pin_store.pin(umo, target, ttl_minutes=minutes)
        self._reset_session_view(umo)
        ttl_text = "永久" if minutes <= 0 else f"{minutes} 分钟"
        kind_map = {"category": "分类", "source": "插件/MCP 来源", "pattern": "工具匹配"}
        kind_text = kind_map.get(record["kind"], "规则")
        yield event.plain_result(
            f"📌 已钉住{kind_text} `{record['target']}`（{ttl_text}），下一轮请求起常驻桌面。"
        )

    @tools_group.command("unpin")
    async def tools_unpin(
        self, event: AstrMessageEvent, target: str
    ) -> AsyncGenerator[Any, None]:
        """取消钉住的分类、来源或工具"""
        removed = self.pin_store.unpin(event.unified_msg_origin, target)
        self._reset_session_view(event.unified_msg_origin)
        yield event.plain_result(
            f"✅ 已取消钉住 `{target}`。" if removed else f"ℹ️ 没有找到 `{target}` 的钉住记录。"
        )

    @tools_group.command("full")
    async def tools_full(self, event: AstrMessageEvent) -> AsyncGenerator[Any, None]:
        """当前会话切换为全量工具模式"""
        denied = self._deny_group_non_admin(event)
        if denied:
            yield event.plain_result(denied)
            return
        self.pin_store.set_full_mode(event.unified_msg_origin, True)
        self._reset_session_view(event.unified_msg_origin)
        yield event.plain_result("🗃 当前会话已切换为全量工具模式（发送 /tools slim 切回精简）。")

    @tools_group.command("slim")
    async def tools_slim(self, event: AstrMessageEvent) -> AsyncGenerator[Any, None]:
        """当前会话切回按需精简模式"""
        denied = self._deny_group_non_admin(event)
        if denied:
            yield event.plain_result(denied)
            return
        self.pin_store.set_full_mode(event.unified_msg_origin, False)
        self._reset_session_view(event.unified_msg_origin)
        yield event.plain_result("🧰 当前会话已切回按需精简模式。")

    @tools_group.command("on")
    async def tools_on(self, event: AstrMessageEvent) -> AsyncGenerator[Any, None]:
        """全局开启按需工具箱（仅管理员）"""
        if not event.is_admin():
            yield event.plain_result("⚠️ 仅管理员可修改全局开关。")
            return
        self.config["enabled"] = True
        _save_plugin_config(self.config)
        self._reset_session_view()
        yield event.plain_result("✅ 按需工具箱已全局开启。")

    @tools_group.command("off")
    async def tools_off(self, event: AstrMessageEvent) -> AsyncGenerator[Any, None]:
        """全局关闭按需工具箱（仅管理员）"""
        if not event.is_admin():
            yield event.plain_result("⚠️ 仅管理员可修改全局开关。")
            return
        self.config["enabled"] = False
        _save_plugin_config(self.config)
        self._reset_session_view()
        yield event.plain_result("✅ 按需工具箱已全局关闭。")

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("autonew")
    async def autonew_command(
        self, event: AstrMessageEvent, action: str = "status"
    ) -> AsyncGenerator[Any, None]:
        """自动无感开新窗管理指令：/autonew [status|now|on|off]"""
        umo = getattr(event, "unified_msg_origin", "") or ""
        cmd = (action or "status").strip().lower()
        if cmd not in ("status", "now", "on", "off"):
            yield event.plain_result(
                "用法：/autonew [status|now|on|off]\n"
                "  status - 查看当前窗口统计与阈值\n"
                "  now    - 立即无感切新窗\n"
                "  on/off - 开启/关闭自动换窗"
            )
            return

        wcfg = self._get_window_cfg()
        if cmd in ("on", "off"):
            enabled = cmd == "on"
            wcfg["enabled"] = enabled
            self.config["auto_new_window"] = wcfg
            _save_plugin_config(self.config)
            yield event.plain_result(
                f"✅ 自动无感开新窗已{'开启' if enabled else '关闭'}。"
            )
            return

        if not umo:
            yield event.plain_result("⚠️ 无法获取当前会话 ID。")
            return

        if cmd == "now":
            lock = await self._get_window_lock(umo)
            async with lock:
                cid = await self.context.conversation_manager.get_curr_conversation_id(
                    umo
                )
                if not cid:
                    yield event.plain_result("ℹ️ 当前还没有会话窗口，无需切换。")
                    return
                stats, platform_id = await self._load_window_stats(cid)
                if stats is None:
                    yield event.plain_result("⚠️ 未在数据库中找到当前会话记录。")
                    return
                new_cid, carried_count = await self._do_rollover(
                    umo, cid, stats, platform_id, "manual"
                )
            if new_cid == cid:
                yield event.plain_result(
                    "ℹ️ 未提取到可携带的干净对话，已放弃切窗（避免上下文全丢）。"
                )
                return
            yield event.plain_result(
                f"✅ 已立即切换新窗口：{cid[:8]} → {new_cid[:8]}\n"
                f"保留人设：{stats.persona_id or '默认'}，携带最近 {carried_count} 条干净对话。"
            )
            return

        lines = [
            "🪟 自动无感开新窗状态",
            f"开关：{'已开启' if wcfg.get('enabled', True) else '已关闭'}（范围：{wcfg.get('scope_mode', 'inherit')}）",
        ]
        cid = await self.context.conversation_manager.get_curr_conversation_id(umo)
        if not cid:
            lines.append("当前窗口：暂无会话")
        else:
            stats, _ = await self._load_window_stats(cid)
            if stats is None:
                lines.append(f"当前窗口：{cid[:8]}（未找到数据库记录）")
            else:
                should, reason = evaluate_rollover(stats, wcfg)
                lines.extend(
                    [
                        f"当前窗口：{cid[:8]}",
                        f"消息数：{stats.event_count}",
                        f"体积：{stats.total_bytes / (1024 * 1024):.2f} MB",
                        f"存活：{stats.age_days:.2f} 天",
                        f"空闲：{stats.idle_minutes:.1f} 分钟",
                        f"判定：{'触发' if should else '未触发'}"
                        + (f"（{reason}）" if reason else ""),
                    ]
                )
        lines.append(
            "软阈值：消息数 ≥ %s 或 体积 ≥ %s MB 或 存活 ≥ %s 天，且空闲 ≥ %s 分钟"
            % (
                wcfg.get("max_events", 600),
                wcfg.get("max_size_mb", 4.0),
                wcfg.get("max_age_days", 7.0),
                wcfg.get("min_idle_minutes", 30.0),
            )
        )
        lines.append(
            "硬上限：%s（倍数 %s，无视空闲）"
            % (
                "开启" if wcfg.get("enable_hard_limit", True) else "关闭",
                wcfg.get("hard_multiplier", 2.0),
            )
        )
        last = self.last_rollover.get(umo)
        if last:
            lines.append(
                f"上次切窗：{last['time']} | {last['old_cid'][:8]} → "
                f"{last['new_cid'][:8]} | 原因：{last['reason']}"
            )
        else:
            lines.append("上次切窗：本次运行暂无记录")
        yield event.plain_result("\n".join(lines))
