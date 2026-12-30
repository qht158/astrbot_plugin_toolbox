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
        extract_dropped_history_text,
        list_recent_conversations_sync,
        query_conversation_stats_sync,
        resolve_db_path,
        resolve_window_config,
        should_handle_window_session,
    )
    from .heat import HeatTracker
    from .ledger import SavingsLedger
    from .storage import (
        DEFAULT_SESSION_CACHE_LIMIT,
        BoundedLRUDict,
        RolloverHistory,
        resolve_plugin_data_dir,
        sanitize_error_text,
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
        extract_dropped_history_text,
        list_recent_conversations_sync,
        query_conversation_stats_sync,
        resolve_db_path,
        resolve_window_config,
        should_handle_window_session,
    )
    from heat import HeatTracker  # type: ignore[no-redef]
    from ledger import SavingsLedger  # type: ignore[no-redef]
    from storage import (  # type: ignore[no-redef]
        DEFAULT_SESSION_CACHE_LIMIT,
        BoundedLRUDict,
        RolloverHistory,
        resolve_plugin_data_dir,
        sanitize_error_text,
    )


PLUGIN_NAME = "astrbot_plugin_toolbox"
PLUGIN_VERSION = "2.2.0"

#: 换窗摘要注入新窗口时的上下文前缀（清晰标注来源，避免模型误当成用户请求）
SUMMARY_CONTEXT_PREFIX = (
    "【会话背景摘要｜由工具箱插件自动生成，仅作上下文参考，无需回复】\n"
)
#: 生成换窗摘要的硬超时（秒）；超时或任何异常都安全跳过摘要、不阻断换窗
SUMMARY_TIMEOUT_SECONDS = 20.0
#: 送入摘要模型的被丢弃历史文本上限
SUMMARY_INPUT_MAX_CHARS = 4000

#: 面板请求里视为「管理员」的角色标识
ADMIN_ROLE_TOKENS = frozenset(
    {
        "admin",
        "administrator",
        "root",
        "owner",
        "superuser",
        "super_admin",
        "superadmin",
        "管理员",
        "超级管理员",
    }
)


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


def _to_int(value: Any, default: int, minimum: int | None = None) -> int:
    """把面板传入的数值安全转为 int；非法值回退默认值并可夹紧下限。"""
    try:
        if isinstance(value, bool):
            raise TypeError
        result = int(value)
    except (TypeError, ValueError):
        result = int(default)
    if minimum is not None:
        result = max(int(minimum), result)
    return result


def _save_plugin_config(cfg: Any) -> bool:
    save = getattr(cfg, "save_config", None)
    if callable(save):
        save()
        return True
    return False


def _extract_panel_identity(body: Any) -> dict[str, Any] | None:
    """从面板请求体里提取显式的角色 / 用户标识；未携带任何标识时返回 None。"""
    if not isinstance(body, dict):
        return None
    ident: dict[str, Any] = {}
    for key in ("role", "user_role", "permission", "permissions"):
        value = body.get(key)
        if isinstance(value, str) and value.strip():
            ident["role"] = value.strip()
            break
        if isinstance(value, (list, tuple)) and value:
            ident["role"] = " ".join(str(item) for item in value)
            break
    if isinstance(body.get("is_admin"), bool):
        ident["is_admin"] = bool(body["is_admin"])
    for key in ("username", "user_name", "user", "account"):
        value = body.get(key)
        if isinstance(value, str) and value.strip():
            ident["username"] = value.strip()
            break
    return ident or None


def _extract_request_identity() -> dict[str, Any]:
    """从宿主插件 Web 请求对象里读取框架注入的角色 / 用户标识（没有就返回空字典）。"""
    ident: dict[str, Any] = {}
    try:
        from astrbot.api.web import request as web_request
    except Exception:
        return ident
    for attr in ("username", "role", "is_admin"):
        try:
            value = getattr(web_request, attr, None)
        except Exception:
            continue
        if attr == "is_admin":
            if isinstance(value, bool):
                ident["is_admin"] = value
        elif isinstance(value, str) and value.strip():
            ident[attr] = value.strip()
    return ident


def _http_403(message: str) -> Any:
    """构造面板写接口的 403 响应；无 Web 框架时降级为带 ``code=403`` 的字典。"""
    payload = {"status": "error", "code": 403, "message": message}
    try:
        from starlette.responses import JSONResponse

        return JSONResponse(status_code=403, content=payload)
    except Exception:  # pragma: no cover - 无 starlette 环境
        return payload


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
        payload = json.dumps(result, ensure_ascii=False)
        on_search = getattr(self, "_on_search", None)
        if callable(on_search):
            try:
                names = [
                    str(item.get("name") or "")
                    for item in (result.get("matches") or [])
                    if isinstance(item, dict) and item.get("name")
                ]
                on_search(names, len(payload.encode("utf-8")))
            except Exception as exc:  # pragma: no cover - 统计失败不影响检索
                logger.debug("[Toolbox] 记录检索热度失败: %s", exc)
        return _text_result(payload)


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
            # v2.2.0：只向大模型回错误类型 + 简短脱敏说明，完整异常仅进日志
            logger.debug(
                "[Toolbox] 工具 %s 参数解析失败: %s", name, exc, exc_info=True
            )
            detail = sanitize_error_text(exc) or "参数不是合法的 JSON 对象"
            return _text_result(
                f"工具 `{name}` 参数解析失败（{type(exc).__name__}）：{detail}。"
                "请按 toolbox_search 返回的参数定义重新传入 arguments。"
            )

        on_call = getattr(self, "_on_call", None)
        if callable(on_call):
            try:
                on_call(name)
            except Exception as exc:  # pragma: no cover - 统计失败不影响执行
                logger.debug("[Toolbox] 记录调用统计失败: %s", exc)

        results: list[Any] = []
        try:
            async with aclosing(
                FunctionToolExecutor.execute(target_tool, context, **parsed_args)
            ) as stream:
                async for item in stream:
                    if item is not None:
                        results.append(item)
        except Exception as exc:
            # v2.2.0：异常文本不再原样回灌模型（可能带本机路径 / 凭据 / 长 token）
            logger.warning("[Toolbox] 执行抽屉工具 %s 异常: %s", name, exc, exc_info=True)
            detail = sanitize_error_text(exc) or "目标工具内部异常"
            return _text_result(
                f"执行工具 `{name}` 时出错（{type(exc).__name__}）：{detail}。"
                "完整异常已记录到插件日志，请检查参数后重试或改用其他工具。"
            )
        return _merge_call_results(results)


def _make_search_tool(
    hidden_map: dict[str, ToolMeta],
    default_limit: int = 10,
    on_search: Any = None,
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
    object.__setattr__(tool, "_on_search", on_search)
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
    PLUGIN_VERSION,
)
class ToolboxPlugin(Star):
    """集按需工具瘦身、自动插件/MCP 发现、独立可视化面板与自动无感开新窗于一体。"""

    def __init__(self, context: Context, config: AstrBotConfig | None = None) -> None:
        super().__init__(context, config)
        self.config = config if config is not None else {}
        self.pin_store = SessionPinStore()
        # v2.2.0：会话级容器全部改为有界 LRU，防止长期运行内存只增不减
        self._session_cache_limit = DEFAULT_SESSION_CACHE_LIMIT
        self.last_stats: dict[str, dict[str, Any]] = BoundedLRUDict(
            self._session_cache_limit
        )
        self._last_hidden: dict[str, list[ToolMeta]] = BoundedLRUDict(
            self._session_cache_limit
        )
        self._observed_tools: dict[str, ToolMeta] = {}
        self._cached_sources: list[SourceRecord] = []
        self._cached_all_tools: list[ToolMeta] = []
        self._last_scan_time: str = ""

        # 插件数据目录与持久化状态（读写异常全部安全降级，不阻塞启动）
        self._data_dir = resolve_plugin_data_dir()
        self.rollover_history = RolloverHistory(
            self._data_dir / "rollover_history.jsonl"
        )
        self.rollover_history.load()
        self.heat_tracker = HeatTracker(self._data_dir / "heat.json")
        self.heat_tracker.load()
        self.ledger = SavingsLedger(self._data_dir / "savings_ledger.jsonl")
        self.ledger.load()
        self._sync_heat_config()

        # 自动开新窗状态
        self._window_locks: dict[str, asyncio.Lock] = BoundedLRUDict(
            self._session_cache_limit
        )
        self._window_locks_guard = asyncio.Lock()
        # 本进程内按真实 UMO 索引的最近一次换窗（跨重启记录由 rollover_history 提供）
        self.last_rollover: dict[str, dict[str, Any]] = BoundedLRUDict(
            self._session_cache_limit
        )
        # 运行时观测到的真实私聊/群聊判定（有界 LRU），供面板下发真实 is_private
        self._observed_private: dict[str, bool] = BoundedLRUDict(
            self._session_cache_limit
        )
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

    @property
    def total_rollovers(self) -> int:
        """累计换窗次数（跨重启，由 rollover_history 持久化）。"""
        return self.rollover_history.total

    def _sync_heat_config(self) -> None:
        """把配置里的热度参数同步给追踪器（窗口天数变化时自动清理过期记录）。"""
        try:
            self.heat_tracker.configure(
                window_days=_cfg_int(self.config, "auto_pin_window_days", 7),
                threshold=_cfg_int(self.config, "auto_pin_threshold", 3),
                ttl_minutes=_cfg_int(self.config, "auto_pin_ttl_minutes", 120),
            )
        except Exception as exc:  # pragma: no cover - 配置异常不影响主流程
            logger.debug("[Toolbox] 同步热度配置失败: %s", exc)

    def _observe_chat_type(self, event: Any, umo: str) -> None:
        """缓存运行时真实 ``event.is_private_chat()`` 结果，供面板下发。"""
        if not umo:
            return
        try:
            self._observed_private[umo] = bool(event.is_private_chat())
        except Exception:
            return

    def _last_rollover_for(self, umo: str) -> dict[str, Any] | None:
        record = self.last_rollover.get(umo)
        if record:
            return record
        return self.rollover_history.last_for(umo)

    async def terminate(self) -> None:
        """插件卸载或重载时还原 jsonschema.validate、落盘状态并清理内存容器。"""
        if self._validation_cache_enabled:
            uninstall_tool_schema_validation_cache()
            self._validation_cache_enabled = False
        # v2.2.0：有界容器与持久化状态在卸载时彻底清理 / 落盘
        for container in (
            self._window_locks,
            self.last_stats,
            self._last_hidden,
            self._observed_private,
            self.last_rollover,
            self._stats_cache,
        ):
            try:
                container.clear()
            except Exception:  # pragma: no cover - 清理失败不影响卸载
                pass
        self._windows_cache = None
        for flusher in (
            lambda: self.ledger.flush(force=True),
            lambda: self.heat_tracker.save(force=True),
        ):
            try:
                flusher()
            except Exception as exc:  # pragma: no cover - 落盘失败不影响卸载
                logger.debug("[Toolbox] 卸载时落盘失败: %s", exc)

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

    async def _load_history_messages(self, umo: str, cid: str) -> list[Any]:
        """读取当前窗口的原始历史消息列表（任何异常都降级为空列表）。"""
        try:
            conv = await self.context.conversation_manager.get_conversation(umo, cid)
        except Exception as exc:
            logger.debug("[AutoNewWindow] 读取会话历史失败: %s", exc)
            return []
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
        return messages if isinstance(messages, list) else []

    async def _load_carried_turns(self, umo: str, cid: str) -> list[dict[str, str]]:
        messages = await self._load_history_messages(umo, cid)
        wcfg = self._get_window_cfg()
        carry_turns = _cfg_int(wcfg, "carry_recent_turns", 4)
        max_chars = _cfg_int(wcfg, "max_chars_per_carried_msg", 1200)
        return extract_clean_recent_turns(messages, carry_turns, max_chars)

    async def _resolve_summary_provider(
        self, umo: str, wcfg: dict[str, Any]
    ) -> Any | None:
        """解析摘要模型：优先配置的 provider id，否则当前会话对话模型。"""
        ctx = self.context
        provider_id = str(wcfg.get("summary_provider_id") or "").strip()
        if provider_id:
            getter = getattr(ctx, "get_provider_by_id", None)
            if callable(getter):
                try:
                    provider = getter(provider_id)
                except Exception as exc:
                    logger.debug("[AutoNewWindow] 读取摘要模型失败: %s", exc)
                    provider = None
                if provider is not None:
                    return provider
            logger.warning(
                "[AutoNewWindow] 未找到配置的摘要模型，回退当前会话对话模型"
            )
        for attr in ("get_using_provider_async", "get_using_provider"):
            getter = getattr(ctx, attr, None)
            if not callable(getter):
                continue
            try:
                provider = getter(umo)
                if inspect.isawaitable(provider):
                    provider = await provider
            except Exception as exc:
                logger.debug("[AutoNewWindow] 获取当前对话模型失败: %s", exc)
                continue
            if provider is not None:
                return provider
        return None

    async def _build_rollover_summary(
        self, umo: str, messages: list[Any], carried_count: int
    ) -> str:
        """为将被丢弃的早期历史生成简短背景摘要；任何失败都安全返回空串。"""
        wcfg = self._get_window_cfg()
        if not bool(wcfg.get("summary_enabled", False)):
            return ""
        max_chars = _cfg_int(wcfg, "summary_max_chars", 300)
        if max_chars <= 0:
            return ""
        try:
            dropped = extract_dropped_history_text(
                messages, carried_count, SUMMARY_INPUT_MAX_CHARS
            )
            if not dropped.strip():
                return ""
            provider = await self._resolve_summary_provider(umo, wcfg)
            if provider is None:
                logger.info("[AutoNewWindow] 无可用摘要模型，已跳过本次摘要")
                return ""
            prompt = (
                "请把以下较早的对话历史压缩成一段简洁的背景摘要，"
                f"不超过 {max_chars} 字；只保留后续对话仍需要的事实、约定与结论，"
                "不要寒暄、不要列表、不要编造未出现的信息。\n\n"
                f"{dropped}"
            )
            response = await asyncio.wait_for(
                provider.text_chat(prompt=prompt, contexts=[]),
                timeout=SUMMARY_TIMEOUT_SECONDS,
            )
            text = str(getattr(response, "completion_text", "") or "").strip()
            if not text:
                return ""
            return text[:max_chars]
        except asyncio.TimeoutError:
            logger.warning("[AutoNewWindow] 生成换窗摘要超时，已跳过摘要（不阻断换窗）")
            return ""
        except Exception as exc:
            logger.warning("[AutoNewWindow] 生成换窗摘要失败，已跳过摘要: %s", exc)
            return ""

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

        v2.2.0：开启 ``summary_enabled`` 时先对将被裁掉的早期历史生成背景摘要，
        以一条带清晰前缀的上下文消息注入新窗口开头；摘要失败不阻断换窗。
        """
        messages = await self._load_history_messages(umo, cid)
        wcfg = self._get_window_cfg()
        carry_turns = _cfg_int(wcfg, "carry_recent_turns", 4)
        max_chars = _cfg_int(wcfg, "max_chars_per_carried_msg", 1200)
        carried = extract_clean_recent_turns(messages, carry_turns, max_chars)
        if not carried and not bool(wcfg.get("allow_empty_rollover", False)):
            logger.warning(
                "[AutoNewWindow] 会话 %s 未提取到可携带的干净对话，放弃本次切窗（原因=%s）",
                mask_umo(umo),
                reason,
            )
            return cid, 0
        summary_text = await self._build_rollover_summary(umo, messages, len(carried))
        content: list[dict[str, str]] = list(carried)
        if summary_text:
            content = [
                {"role": "user", "content": SUMMARY_CONTEXT_PREFIX + summary_text},
                *content,
            ]
        new_cid = await self.context.conversation_manager.new_conversation(
            umo,
            platform_id=platform_id,
            content=content or None,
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
            "summary_injected": bool(summary_text),
        }
        self.last_rollover[umo] = record
        # v2.2.0：换窗记录落盘（UMO 脱敏），重启后仍可观测
        self.rollover_history.record(umo, record)
        logger.info(
            "[AutoNewWindow] 会话 %s 已切换新窗口：%s -> %s，原因=%s，"
            "原消息数=%d，原体积=%.2f MB，携带消息=%d 条，摘要=%s",
            mask_umo(umo),
            cid[:8],
            new_cid[:8],
            reason,
            stats.event_count,
            stats.total_bytes / (1024 * 1024),
            len(carried),
            "已注入" if summary_text else "未启用",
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
            self._observe_chat_type(event, umo)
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
        """精简本轮请求的工具集，并挂载 toolbox_search / toolbox_call。

        v2.2.0：支持试运行（dry_run，只统计不隐藏）、热度追踪与自动置顶、累计省 Token 账单。
        """
        try:
            umo = getattr(event, "unified_msg_origin", "") or ""
            self._observe_chat_type(event, umo)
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
                self.ledger.record_call()
                window_calls = self.heat_tracker.record_call(_umo, _name)
                self._maybe_auto_pin(_umo, _name, window_calls)

            def _record_search(
                _names: list[str], _injected_bytes: int, _umo: str = umo
            ) -> None:
                self.ledger.record_search(_injected_bytes)
                self.heat_tracker.record_search(_umo, _names)

            dry_run = bool(_cfg_get(self.config, "dry_run", False))
            default_limit = _cfg_int(self.config, "max_search_results", 10)
            search_tool = _make_search_tool(
                hidden_map, default_limit=default_limit, on_search=_record_search
            )
            call_tool = _make_call_tool(
                tool_map, fallback_tool_map=visible_tool_map, on_call=_record_call
            )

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
                "dry_run": dry_run,
                "drawer_calls": int(
                    (self.last_stats.get(umo) or {}).get("drawer_calls", 0)
                ),
            }
            self.ledger.record_turn(
                original_bytes=total_bytes,
                visible_bytes=visible_bytes,
                saved_bytes=saved_bytes,
                dry_run=dry_run,
            )

            if dry_run:
                # 试运行：只统计与展示，绝不修改 req.func_tool、不隐藏工具、不注入抽屉提示词
                logger.info(
                    "[Toolbox] 试运行模式：会话 %s 预计可收纳 %d 个工具"
                    "（schema %.1f KB → %.1f KB，约省 %d tokens），本轮未实际隐藏",
                    mask_umo(umo),
                    len(hidden_metas),
                    total_bytes / 1024,
                    visible_bytes / 1024,
                    saved_bytes // 3,
                )
                return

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

    def _maybe_auto_pin(self, umo: str, tool_name: str, window_calls: int) -> None:
        """抽屉热度自适应：窗口内调用达阈值时为该会话临时置顶该工具。"""
        name = str(tool_name or "").strip()
        if not name or not bool(_cfg_get(self.config, "auto_pin_hot_tools", False)):
            return
        try:
            hidden_names = {m.name for m in (self._last_hidden.get(umo) or [])}
            if name not in hidden_names:
                return
            if self.heat_tracker.is_auto_pinned(umo, name):
                return
            threshold = max(1, _cfg_int(self.config, "auto_pin_threshold", 3))
            if int(window_calls) < threshold:
                return
            ttl = _cfg_int(self.config, "auto_pin_ttl_minutes", 120)
            record = self.pin_store.pin(umo, name, ttl_minutes=ttl)
            self.heat_tracker.mark_auto_pinned(umo, name, record.get("expires_at"))
            logger.info(
                "[Toolbox] 会话 %s 的抽屉工具 %s 窗口内调用 %d 次，已自动置顶（TTL=%s 分钟）",
                mask_umo(umo),
                name,
                int(window_calls),
                ttl,
            )
        except Exception as exc:  # pragma: no cover - 自动置顶失败不影响主流程
            logger.debug("[Toolbox] 自动置顶失败: %s", exc)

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
            inferred_private = chat_type == "private" or (
                not chat_type and "private" in umo_text.lower()
            )
            # v2.2.0：优先下发运行时观测到的真实判定，未观测到才回退 UMO 字符串推断
            observed_private = self._observed_private.get(umo_text)
            if observed_private is None:
                is_private = inferred_private
                is_private_inferred = True
            else:
                is_private = bool(observed_private)
                is_private_inferred = False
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
                    "is_private": is_private,
                    "is_private_inferred": is_private_inferred,
                    "last_rollover": self._last_rollover_for(st.umo),
                }
            )

        dry_run = bool(_cfg_get(self.config, "dry_run", False))
        return {
            "version": PLUGIN_VERSION,
            "last_scan_time": self._last_scan_time,
            "dry_run": dry_run,
            "savings_ledger": self.ledger.summary(),
            "hot_tools": self.heat_tracker.top_tools(limit=10),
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
                "dry_run": dry_run,
                "auto_pin_hot_tools": bool(
                    _cfg_get(self.config, "auto_pin_hot_tools", False)
                ),
                "auto_pin_threshold": _cfg_int(self.config, "auto_pin_threshold", 3),
                "auto_pin_window_days": _cfg_int(
                    self.config, "auto_pin_window_days", 7
                ),
                "auto_pin_ttl_minutes": _cfg_int(
                    self.config, "auto_pin_ttl_minutes", 120
                ),
                "panel_admin_users": str(_cfg_get(self.config, "panel_admin_users", "")),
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
            # v2.2.0 新增配置（默认关闭 / 默认值与 schema 一致，升级后零行为变化）
            if "dry_run" in tb:
                self.config["dry_run"] = bool(tb["dry_run"])
            if "auto_pin_hot_tools" in tb:
                self.config["auto_pin_hot_tools"] = bool(tb["auto_pin_hot_tools"])
            if "auto_pin_threshold" in tb:
                self.config["auto_pin_threshold"] = _to_int(
                    tb["auto_pin_threshold"], 3, 1
                )
            if "auto_pin_window_days" in tb:
                self.config["auto_pin_window_days"] = _to_int(
                    tb["auto_pin_window_days"], 7, 1
                )
            if "auto_pin_ttl_minutes" in tb:
                self.config["auto_pin_ttl_minutes"] = _to_int(
                    tb["auto_pin_ttl_minutes"], 120, 0
                )
            if "panel_admin_users" in tb:
                self.config["panel_admin_users"] = str(tb["panel_admin_users"] or "")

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
            # v2.2.0：换窗摘要继承
            if "summary_enabled" in win:
                current["summary_enabled"] = bool(win["summary_enabled"])
            if "summary_provider_id" in win:
                current["summary_provider_id"] = str(win["summary_provider_id"] or "")
            if "summary_max_chars" in win:
                current["summary_max_chars"] = _to_int(
                    win["summary_max_chars"], 300, 0
                )
            self.config["auto_new_window"] = current

        _save_plugin_config(self.config)
        self._sync_heat_config()
        self._reset_session_view()
        return self.build_overview_payload(rescan=False)

    def _panel_write_denied(self, body: Any) -> str | None:
        """面板写接口统一权限校验；返回拒绝原因（None 表示放行）。

        - 请求未携带任何显式角色 / 用户标识（宿主未注入细分角色字段）时直接放行，
          保持与现有 dashboard 登录态兼容，不误杀合法用户；
        - 显式声明为管理员时放行；
        - 显式声明为非管理员时，仅在已配置管理员校验（``panel_admin_users``）时拒绝，
          并由调用方返回 403。
        """
        ident = _extract_panel_identity(body) or {}
        for key, value in _extract_request_identity().items():
            ident.setdefault(key, value)
        if not ident:
            return None
        if ident.get("is_admin") is True:
            return None
        role = str(ident.get("role") or "").strip().lower()
        if role and role in ADMIN_ROLE_TOKENS:
            return None
        admins = parse_pattern_list(_cfg_get(self.config, "panel_admin_users", ""))
        if not admins:
            return None
        username = str(ident.get("username") or "").strip()
        if username and username in admins:
            return None
        return "当前账号无权执行面板写操作（需要管理员）"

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

    @staticmethod
    def _ok_envelope(data: dict[str, Any]) -> dict[str, Any]:
        """统一的成功响应；v2.2.0 新增字段同时镜像到顶层，兼容前端两种取法。"""
        envelope: dict[str, Any] = {"status": "ok", "data": data}
        for key in ("dry_run", "savings_ledger", "hot_tools"):
            if key in data:
                envelope[key] = data[key]
        return envelope

    async def _web_api_overview(self) -> dict[str, Any]:
        windows = await self._list_live_windows()
        return self._ok_envelope(
            self.build_overview_payload(rescan=False, conversations=windows)
        )

    async def _web_api_rescan(self) -> dict[str, Any]:
        windows = await self._list_live_windows()
        return self._ok_envelope(
            self.build_overview_payload(rescan=True, conversations=windows)
        )

    async def _web_api_save_selection(self) -> Any:
        try:
            body = await _read_web_request_json()
            denied = self._panel_write_denied(body)
            if denied:
                return _http_403(denied)
            data = self.apply_selection_update(body)
            data["windows"] = self.build_overview_payload(
                conversations=await self._list_live_windows()
            )["windows"]
            return self._ok_envelope(data)
        except Exception as exc:
            return {"status": "error", "message": f"保存工具选择失败：{exc}"}

    async def _web_api_save_settings(self) -> Any:
        try:
            body = await _read_web_request_json()
            denied = self._panel_write_denied(body)
            if denied:
                return _http_403(denied)
            data = self.apply_settings_update(body)
            data["windows"] = self.build_overview_payload(
                conversations=await self._list_live_windows()
            )["windows"]
            return self._ok_envelope(data)
        except Exception as exc:
            return {"status": "error", "message": f"保存配置失败：{exc}"}

    async def _web_api_window_rollover(self) -> Any:
        try:
            body = await _read_web_request_json()
            denied = self._panel_write_denied(body)
            if denied:
                return _http_403(denied)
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

    async def _web_api_session_action(self) -> Any:
        try:
            body = await _read_web_request_json()
            denied = self._panel_write_denied(body)
            if denied:
                return _http_403(denied)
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
            return self._ok_envelope(
                self.build_overview_payload(conversations=windows)
            )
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
            f"🪟 自动开新窗：{'已开启' if wcfg.get('enabled', True) else '已关闭'}（累计已切窗 {self.total_rollovers} 次）"
        )
        if bool(_cfg_get(self.config, "dry_run", False)):
            lines.append("🧪 试运行模式：仅统计不隐藏（面板与日志仍会显示预计收益）")
        if bool(_cfg_get(self.config, "auto_pin_hot_tools", False)):
            lines.append(
                f"🔥 热度自动置顶：已开启（阈值 {_cfg_int(self.config, 'auto_pin_threshold', 3)} 次 / "
                f"{_cfg_int(self.config, 'auto_pin_window_days', 7)} 天）"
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
        last = self._last_rollover_for(umo)
        if last:
            lines.append(
                f"上次切窗：{last['time']} | {str(last.get('old_cid', ''))[:8]} → "
                f"{str(last.get('new_cid', ''))[:8]} | 原因：{last.get('reason', '')}"
            )
        else:
            lines.append("上次切窗：暂无记录")
        if bool(wcfg.get("summary_enabled", False)):
            lines.append(
                f"📝 换窗摘要继承：已开启（上限 {wcfg.get('summary_max_chars', 300)} 字）"
            )
        yield event.plain_result("\n".join(lines))
