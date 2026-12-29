# -*- coding: utf-8 -*-
"""本地插件、MCP 服务与工具归属自动扫描与动态配置 Schema 同步。"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

try:
    from .core import TOOLBOX_META_TOOL_NAMES, ToolMeta, classify_tool
except ImportError:  # pragma: no cover - 顶层直接导入兼容
    from core import TOOLBOX_META_TOOL_NAMES, ToolMeta, classify_tool  # type: ignore[no-redef]


SELF_PLUGIN_NAME = "astrbot_plugin_toolbox"


@dataclass
class SourceRecord:
    """一个可勾选的本地工具来源（插件、MCP 服务或内置来源）。"""

    source_id: str  # plugin:<name> | mcp:<server> | builtin:astrbot | unknown:other
    origin_type: str  # plugin | mcp | builtin | unknown
    name: str
    display_name: str
    version: str = ""
    description: str = ""
    activated: bool = True
    reserved: bool = False
    tools: list[ToolMeta] = field(default_factory=list)


def estimate_tool_bytes(tool: Any) -> int:
    """估算单个工具序列化为 JSON Schema 后的字节数。"""
    params = getattr(tool, "parameters", None) or {}
    desc = getattr(tool, "description", "") or ""
    name = getattr(tool, "name", "") or ""
    try:
        return len(
            json.dumps(
                {"name": name, "description": desc, "parameters": params},
                ensure_ascii=False,
            ).encode("utf-8")
        )
    except (TypeError, ValueError):
        return len(desc.encode("utf-8")) + len(name.encode("utf-8"))


def _get_star_registries(
    stars_override: list[Any] | None = None,
    star_map_override: dict[str, Any] | None = None,
) -> tuple[list[Any], dict[str, Any]]:
    """安全读取 AstrBot star_registry / star_map；无 AstrBot 环境时返回空集合。"""
    if stars_override is not None or star_map_override is not None:
        stars = list(stars_override or [])
        smap = dict(star_map_override or {})
        if not smap and stars:
            for st in stars:
                mp = getattr(st, "module_path", None)
                if mp:
                    smap[str(mp)] = st
        return stars, smap
    try:
        from astrbot.core.star import star_map, star_registry

        return list(star_registry), dict(star_map)
    except Exception:
        return [], {}


def get_star_registries(
    stars_override: list[Any] | None = None,
    star_map_override: dict[str, Any] | None = None,
) -> tuple[list[Any], dict[str, Any]]:
    """公开版注册表读取入口，供调用方在循环外取一次、避免逐工具重复拷贝。"""
    return _get_star_registries(stars_override, star_map_override)


def _match_star_by_module(
    module_path: str, stars: list[Any], star_map: dict[str, Any]
) -> Any | None:
    if not module_path:
        return None
    direct = star_map.get(module_path)
    if direct is not None:
        return direct
    for star in stars:
        mp = str(getattr(star, "module_path", "") or "")
        root_dir = str(getattr(star, "root_dir_name", "") or "")
        if mp and (module_path == mp or module_path.startswith(mp + ".")):
            return star
        if mp:
            pkg_prefix = mp.rsplit(".", 1)[0] if "." in mp else mp
            if pkg_prefix and (
                module_path == pkg_prefix or module_path.startswith(pkg_prefix + ".")
            ):
                return star
        if root_dir and (
            f".{root_dir}." in f".{module_path}."
            or module_path.endswith(f".{root_dir}")
        ):
            return star
    return None


def resolve_tool_origin(
    tool: Any,
    *,
    stars: list[Any] | None = None,
    star_map: dict[str, Any] | None = None,
) -> tuple[str, str, str, str]:
    """推断单个工具的归属，返回 (origin_type, origin_id, origin_name, origin_label)。

    v2.1.0 修复：AstrBot 的 ``FunctionToolManager.get_registered_tools()`` 返回的是
    ``_PermissionGuardedTool`` 权限包装器，它不镜像 ``mcp_server_name``，导致 MCP 工具
    被误判为 ``builtin:astrbot``。这里按以下顺序判定：

    1. 框架给出的 ``resource_ref``（包装器会保留它，``source == 'mcp'`` 时 ``source_id`` 即服务名）
    2. 工具自身的 ``mcp_server_name``
    3. 包装器内部原始工具（``_wrapped``）上的 ``mcp_server_name``
    4. 插件模块路径匹配（包装器未镜像时回退到内部工具）
    5. ``resource_ref.source == 'plugin'`` 时按 ``plugin_id`` 匹配插件
    6. ``astrbot.*`` 内置工具
    """
    ref = getattr(tool, "resource_ref", None)
    ref_source = str(getattr(ref, "source", "") or "").strip().lower()
    ref_id = str(getattr(ref, "source_id", "") or "").strip()
    if ref_source == "mcp" and ref_id:
        return "mcp", f"mcp:{ref_id}", ref_id, f"MCP · {ref_id}"

    mcp_srv = getattr(tool, "mcp_server_name", None)
    if isinstance(mcp_srv, str) and mcp_srv.strip():
        srv = mcp_srv.strip()
        return "mcp", f"mcp:{srv}", srv, f"MCP · {srv}"

    wrapped = getattr(tool, "_wrapped", None)
    if wrapped is not None and wrapped is not tool:
        wrapped_mcp = getattr(wrapped, "mcp_server_name", None)
        if isinstance(wrapped_mcp, str) and wrapped_mcp.strip():
            srv = wrapped_mcp.strip()
            return "mcp", f"mcp:{srv}", srv, f"MCP · {srv}"

    star_list, smap = _get_star_registries(stars, star_map)
    handler_mod = str(getattr(tool, "handler_module_path", "") or "").strip()
    if not handler_mod and wrapped is not None and wrapped is not tool:
        handler_mod = str(getattr(wrapped, "handler_module_path", "") or "").strip()
    cls_mod = str(getattr(type(tool), "__module__", "") or "").strip()

    for mod in (handler_mod, cls_mod):
        star = _match_star_by_module(mod, star_list, smap)
        if star is not None:
            pname = str(getattr(star, "name", "") or "").strip()
            if pname:
                display = str(getattr(star, "display_name", "") or "").strip() or pname
                if bool(getattr(star, "reserved", False)):
                    return "builtin", f"plugin:{pname}", pname, display
                return "plugin", f"plugin:{pname}", pname, display

    if ref_source == "plugin" and ref_id:
        for star in star_list:
            if str(getattr(star, "plugin_id", "") or "") == ref_id:
                pname = str(getattr(star, "name", "") or "").strip()
                if pname:
                    display = str(getattr(star, "display_name", "") or "").strip() or pname
                    if bool(getattr(star, "reserved", False)):
                        return "builtin", f"plugin:{pname}", pname, display
                    return "plugin", f"plugin:{pname}", pname, display

    for mod in (handler_mod, cls_mod):
        if mod.startswith("astrbot."):
            return "builtin", "builtin:astrbot", "astrbot", "AstrBot 内置工具"

    return "unknown", "unknown:other", "other", "其他动态工具"


def tool_to_meta(
    tool: Any,
    *,
    stars: list[Any] | None = None,
    star_map: dict[str, Any] | None = None,
) -> ToolMeta:
    """把 AstrBot FunctionTool（或兼容对象）转换为带归属信息的 ToolMeta。"""
    params = getattr(tool, "parameters", None) or {}
    desc = getattr(tool, "description", "") or ""
    name = str(getattr(tool, "name", "") or "")
    origin_type, origin_id, origin_name, origin_label = resolve_tool_origin(
        tool, stars=stars, star_map=star_map
    )
    return ToolMeta(
        name=name,
        description=desc,
        parameters=params,
        bytes_size=estimate_tool_bytes(tool),
        category=classify_tool(name, desc),
        origin_type=origin_type,
        origin_id=origin_id,
        origin_name=origin_name,
        origin_label=origin_label,
    )


def discover_local_sources(
    context: Any = None,
    *,
    observed_tools: dict[str, ToolMeta] | None = None,
    stars_override: list[Any] | None = None,
    star_map_override: dict[str, Any] | None = None,
    registered_tools_override: list[Any] | None = None,
    mcp_servers_override: list[str] | None = None,
    include_self: bool = False,
    include_inactive: bool = False,
) -> tuple[list[SourceRecord], list[ToolMeta]]:
    """扫描本地已启用的插件、MCP 服务与已注册/已观测工具。

    默认自动过滤未启用的插件（activated=False）与未启用的 MCP 服务（active=False）。
    返回 (按工具数与名称排序的 SourceRecord 列表, 去重后的全量 ToolMeta 列表)。
    """
    stars, smap = _get_star_registries(stars_override, star_map_override)
    sources: dict[str, SourceRecord] = {}
    inactive_source_ids: set[str] = set()
    known_plugin_ids: set[str] = set()
    plugin_registry_known = stars_override is not None or bool(stars)

    # 1. 注册已加载的插件（含不直接注册静态工具、但在 on_llm_request 动态挂载工具的插件）
    for star in stars:
        pname = str(getattr(star, "name", "") or "").strip()
        if not pname:
            continue
        sid = f"plugin:{pname}"
        known_plugin_ids.add(sid)
        if not include_self and pname == SELF_PLUGIN_NAME:
            continue
        activated = bool(getattr(star, "activated", True))
        if not include_inactive and not activated:
            inactive_source_ids.add(sid)
            continue
        reserved = bool(getattr(star, "reserved", False))
        origin_type = "builtin" if reserved else "plugin"
        display = str(getattr(star, "display_name", "") or "").strip() or pname
        desc = str(
            getattr(star, "short_desc", None)
            or getattr(star, "desc", None)
            or ""
        ).strip()
        sources[sid] = SourceRecord(
            source_id=sid,
            origin_type=origin_type,
            name=pname,
            display_name=display,
            version=str(getattr(star, "version", "") or "").strip(),
            description=desc,
            activated=activated,
            reserved=reserved,
        )

    # 2. 扫描已配置的 MCP 服务（默认过滤 active=False 的未启用服务）
    mcp_names: list[str] = list(mcp_servers_override or [])
    mcp_active_map: dict[str, bool] = {}
    known_mcp_ids: set[str] = {f"mcp:{str(s).strip()}" for s in mcp_names if str(s).strip()}
    tool_mgr = None
    if context is not None and hasattr(context, "get_llm_tool_manager"):
        try:
            tool_mgr = context.get_llm_tool_manager()
        except Exception:
            tool_mgr = None
    mcp_registry_known = mcp_servers_override is not None or tool_mgr is not None

    if not mcp_names and tool_mgr is not None:
        try:
            load_mcp = getattr(tool_mgr, "load_mcp_config", None)
            if callable(load_mcp):
                cfg = load_mcp() or {}
                servers_dict = cfg.get("mcpServers") if isinstance(cfg, dict) else None
                if isinstance(servers_dict, dict):
                    for k, v in servers_dict.items():
                        srv_key = str(k).strip()
                        if not srv_key:
                            continue
                        is_active = True
                        if isinstance(v, dict) and v.get("active") is False:
                            is_active = False
                        mcp_active_map[srv_key] = is_active
                        known_mcp_ids.add(f"mcp:{srv_key}")
                        if not include_inactive and not is_active:
                            inactive_source_ids.add(f"mcp:{srv_key}")
                            continue
                        if srv_key not in mcp_names:
                            mcp_names.append(srv_key)
        except Exception:
            pass
        try:
            runtime_view = getattr(tool_mgr, "mcp_server_runtime_view", None)
            if isinstance(runtime_view, dict):
                for k, v in runtime_view.items():
                    srv_key = str(k).strip()
                    if not srv_key:
                        continue
                    known_mcp_ids.add(f"mcp:{srv_key}")
                    if not include_inactive:
                        if mcp_active_map.get(srv_key) is False:
                            inactive_source_ids.add(f"mcp:{srv_key}")
                            continue
                        if isinstance(v, dict) and v.get("active") is False:
                            inactive_source_ids.add(f"mcp:{srv_key}")
                            continue
                    if srv_key not in mcp_names:
                        mcp_names.append(srv_key)
        except Exception:
            pass

    for srv in mcp_names:
        srv_name = str(srv).strip()
        if not srv_name:
            continue
        sid = f"mcp:{srv_name}"
        if not include_inactive and sid in inactive_source_ids:
            continue
        if sid not in sources:
            sources[sid] = SourceRecord(
                source_id=sid,
                origin_type="mcp",
                name=srv_name,
                display_name=f"MCP · {srv_name}",
                description="外部 MCP 工具服务",
                activated=mcp_active_map.get(srv_name, True),
            )

    # 3. 收集静态注册工具 + 运行时观测到的动态工具
    all_meta_by_name: dict[str, ToolMeta] = {}
    raw_tools: list[Any] = []
    if registered_tools_override is not None:
        raw_tools = list(registered_tools_override)
    elif tool_mgr is not None:
        try:
            raw_tools = list(tool_mgr.get_registered_tools() or [])
        except Exception:
            raw_tools = list(getattr(tool_mgr, "func_list", []) or [])

    for raw in raw_tools:
        tname = str(getattr(raw, "name", "") or "").strip()
        if not tname or tname in TOOLBOX_META_TOOL_NAMES:
            continue
        meta = tool_to_meta(raw, stars=stars, star_map=smap)
        all_meta_by_name[meta.name] = meta

    for tname, obs_meta in (observed_tools or {}).items():
        if not tname or tname in TOOLBOX_META_TOOL_NAMES:
            continue
        obs_sid = str(getattr(obs_meta, "origin_id", "") or "")
        if obs_sid.startswith("plugin:") and plugin_registry_known:
            if obs_sid not in known_plugin_ids:
                continue
        if obs_sid.startswith("mcp:") and mcp_registry_known:
            if obs_sid not in known_mcp_ids:
                continue
        if tname not in all_meta_by_name:
            all_meta_by_name[tname] = obs_meta
        else:
            existing = all_meta_by_name[tname]
            if existing.origin_type == "unknown" and obs_meta.origin_type != "unknown":
                all_meta_by_name[tname] = obs_meta

    # 4. 将每个工具归入对应 SourceRecord（跳过自身与未启用来源的残留工具）
    active_tools: list[ToolMeta] = []
    for meta in all_meta_by_name.values():
        sid = meta.origin_id or "unknown:other"
        if not include_self and sid == f"plugin:{SELF_PLUGIN_NAME}":
            continue
        if not include_inactive and sid in inactive_source_ids:
            continue
        rec = sources.get(sid)
        if rec is None:
            rec = SourceRecord(
                source_id=sid,
                origin_type=meta.origin_type or "unknown",
                name=meta.origin_name or "other",
                display_name=meta.origin_label or meta.origin_name or "其他工具",
                activated=True,
            )
            sources[sid] = rec
        rec.tools.append(meta)
        active_tools.append(meta)

    for rec in sources.values():
        rec.tools.sort(key=lambda m: m.name)

    type_rank = {"plugin": 0, "mcp": 1, "builtin": 2, "unknown": 3}
    ordered_sources = sorted(
        sources.values(),
        key=lambda r: (
            0 if r.tools else 1,
            type_rank.get(r.origin_type, 9),
            -len(r.tools),
            r.display_name.lower(),
            r.name.lower(),
        ),
    )
    all_tools = sorted(active_tools, key=lambda m: m.name)
    return ordered_sources, all_tools


def sync_dynamic_schema_options(
    config: Any, sources: list[SourceRecord]
) -> bool:
    """将扫描到的本地插件与 MCP 列表动态写入 AstrBotConfig.schema，方便原生配置页直接勾选。"""
    schema = getattr(config, "schema", None)
    if not isinstance(schema, dict):
        return False

    options: list[str] = []
    labels: list[str] = []
    subtitles: list[str] = []

    for rec in sources:
        options.append(rec.source_id)
        tool_cnt = len(rec.tools)
        kind_tag = {"plugin": "插件", "mcp": "MCP", "builtin": "内置"}.get(
            rec.origin_type, "其他"
        )
        labels.append(f"[{kind_tag}] {rec.display_name}（{tool_cnt} 个工具）")
        sample = ", ".join(t.name for t in rec.tools[:3])
        if tool_cnt > 3:
            sample += f" 等 {tool_cnt} 个"
        sub = sample if sample else (rec.description[:60] or rec.name)
        subtitles.append(sub)

    updated = False
    for field_name in ("always_visible_sources", "always_hidden_sources"):
        field_meta = schema.get(field_name)
        if isinstance(field_meta, dict):
            field_meta["options"] = list(options)
            field_meta["labels"] = list(labels)
            field_meta["subtitles"] = list(subtitles)
            updated = True
    return updated
