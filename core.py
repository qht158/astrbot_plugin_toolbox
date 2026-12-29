# -*- coding: utf-8 -*-
"""astrbot_plugin_toolbox 核心逻辑（纯标准库，不依赖 AstrBot 运行时）。"""

from __future__ import annotations

import fnmatch
import functools
import json
import re
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any

TOOLBOX_META_TOOL_NAMES = frozenset({"toolbox_search", "toolbox_call"})
TOOLBOX_PROMPT_MARKER = "【按需工具箱】"

# 框架在 OnLLMRequestEvent 钩子之后仍会按名字回查的工具，一旦被收进抽屉会让框架管道静默降级，
# 因此无论用户配置了什么都必须常驻（优先级高于置顶与隐藏规则）。
FRAMEWORK_CRITICAL_TOOL_NAMES = frozenset(
    {
        "send_message_to_user",
        "astrbot_file_read_tool",
    }
)

DEFAULT_CORE_PATTERNS: tuple[str, ...] = (
    "send_message_to_user",
    "astr_kb_search",
    "web_search*",
    "fetch_url*",
    "reminder*",
    "schedule*",
)

CATEGORY_SPECS: dict[str, dict[str, Any]] = {
    "memory": {
        "label": "记忆与笔记",
        "keywords": ["记忆", "笔记", "备忘", "日记", "日程", "提醒", "memory", "note", "diary", "reminder", "schedule"],
        "patterns": ["*memory*", "*note*", "*diary*", "*reminder*", "*schedule*", "*agenda*"],
    },
    "search_web": {
        "label": "联网与检索",
        "keywords": ["搜索", "检索", "网页", "链接", "知识库", "search", "web", "url", "fetch", "kb"],
        "patterns": ["*search*", "*fetch*", "*url*", "*web*", "*kb*", "*wiki*"],
    },
    "device_ctrl": {
        "label": "设备与系统控制",
        "keywords": ["电脑", "手机", "截图", "屏幕", "控制", "智能家居", "设备", "pc", "phone", "screenshot", "adb", "device", "home"],
        "patterns": ["pc_*", "phone_*", "adb_*", "*screenshot*", "*screen*", "*device*", "*camera*"],
    },
    "code_ops": {
        "label": "代码与运维",
        "keywords": ["代码", "运维", "文件", "终端", "命令行", "脚本", "code", "shell", "file", "git", "python", "exec"],
        "patterns": [
            "file_*", "git_*", "code_*", "shell*", "bash*", "exec*",
            "astrbot_*", "safe_*", "grep*", "local_*", "python*",
        ],
    },
    "media_music": {
        "label": "影音与音乐",
        "keywords": ["漫画", "影音", "视频", "音乐", "唱歌", "点歌", "图片", "语音", "表情", "manga", "video", "music", "song", "audio", "image", "photo", "voice"],
        "patterns": [
            "*manga*", "*comic*", "*video*", "*music*", "*song*", "*sing*",
            "*audio*", "*voice*", "*photo*", "*image*", "*sticker*", "*meme*",
        ],
    },
    "social_collab": {
        "label": "社交与协作",
        "keywords": ["社交", "社区", "论坛", "帖子", "群聊", "协同", "助手", "智能体", "forum", "social", "post", "thread", "group", "agent"],
        "patterns": [
            "*thread*", "*post*", "*feed*", "*forum*", "*group*", "*agent*", "*collab*",
        ],
    },
    "game_fun": {
        "label": "游戏与娱乐",
        "keywords": ["游戏", "娱乐", "对局", "steam", "game", "play"],
        "patterns": ["*game*", "*steam*", "*play*"],
    },
    "other": {
        "label": "其他工具",
        "keywords": ["其他", "其它", "杂项", "other"],
        "patterns": [],
    },
}


@dataclass
class ToolMeta:
    name: str
    description: str = ""
    parameters: dict[str, Any] = field(default_factory=dict)
    bytes_size: int = 0
    category: str = ""
    origin_type: str = "unknown"  # plugin | mcp | builtin | unknown
    origin_id: str = ""  # e.g. plugin:astrbot_plugin_foo | mcp:github
    origin_name: str = ""
    origin_label: str = ""


def parse_pattern_list(raw: Any) -> list[str]:
    """把逗号/顿号/分号/换行分隔的字符串或序列解析为去重去空列表。"""
    if raw is None:
        return []
    if isinstance(raw, str):
        parts = re.split(r"[,、，;；\n\r]+", raw)
    elif isinstance(raw, (list, tuple, set)):
        parts = []
        for item in raw:
            if isinstance(item, str):
                parts.extend(re.split(r"[,、，;；\n\r]+", item))
    else:
        return []
    result: list[str] = []
    seen: set[str] = set()
    for part in parts:
        item = part.strip()
        if item and item not in seen:
            seen.add(item)
            result.append(item)
    return result


def parse_umo_list(raw: Any) -> list[str]:
    """把逗号、顿号、分号或换行分隔的 UMO 字符串/序列解析为去重列表。"""
    return parse_pattern_list(raw)


def should_handle_session(umo: str, config: dict[str, Any]) -> bool:
    """按 scope_mode 判断会话是否启用工具箱。"""
    if not umo or not isinstance(umo, str):
        return False
    cfg = config or {}
    mode = cfg.get("scope_mode", "all")
    if mode == "all":
        return True
    if mode == "private_only":
        lowered = umo.lower()
        if ":GroupMessage:" in umo or "groupmessage" in lowered:
            return False
        return ":FriendMessage:" in umo or "private" in lowered
    if mode == "whitelist":
        whitelist = set(parse_umo_list(cfg.get("whitelist_umos", "")))
        return umo in whitelist
    return True


def classify_tool(name: str, description: str = "") -> str:
    """按 CATEGORY_SPECS 顺序用 glob 匹配工具分类。"""
    lowered_name = (name or "").lower()
    for key, spec in CATEGORY_SPECS.items():
        if key == "other":
            continue
        for pattern in spec.get("patterns", []):
            if fnmatch.fnmatchcase(lowered_name, pattern.lower()):
                return key
    return "other"


def resolve_category_alias(token: str) -> str | None:
    """按分类键、中文 label 或关键词（大小写不敏感）解析分类键。"""
    if not token or not isinstance(token, str):
        return None
    text = token.strip().lower()
    if not text:
        return None
    for key, spec in CATEGORY_SPECS.items():
        if key.lower() == text or str(spec.get("label", "")).lower() == text:
            return key
    for key, spec in CATEGORY_SPECS.items():
        for kw in spec.get("keywords", []):
            kw_text = str(kw).strip().lower()
            if kw_text and (kw_text == text or text in kw_text or kw_text in text):
                return key
    return None


class SessionPinStore:
    """按会话保存临时钉住的分类/来源/工具规则与全量模式开关。"""

    def __init__(self) -> None:
        self._pins: dict[str, list[dict[str, Any]]] = {}
        self._full_mode: set[str] = set()

    def pin(
        self,
        umo: str,
        target: str,
        ttl_minutes: int = 60,
        now_ts: float | None = None,
    ) -> dict[str, Any]:
        target_text = (target or "").strip()
        if target_text.startswith(("plugin:", "mcp:", "builtin:")):
            kind = "source"
            value = target_text
        else:
            category = resolve_category_alias(target_text)
            if category is not None:
                kind = "category"
                value = category
            else:
                kind = "pattern"
                value = target_text
        now = time.time() if now_ts is None else float(now_ts)
        expires_at = None if ttl_minutes <= 0 else now + float(ttl_minutes) * 60.0
        record = {
            "target": target_text,
            "kind": kind,
            "value": value,
            "created_at": now,
            "expires_at": expires_at,
            "ttl_minutes": int(ttl_minutes),
        }
        items = self._pins.setdefault(umo, [])
        items[:] = [
            p for p in items if not (p["kind"] == kind and p["value"] == value)
        ]
        items.append(record)
        return record

    def unpin(self, umo: str, target: str) -> bool:
        target_text = (target or "").strip()
        if target_text.lower() in ("all", "*") or target_text == "全部":
            had = bool(self._pins.get(umo))
            self._pins.pop(umo, None)
            return had
        items = self._pins.get(umo, [])
        before = len(items)
        if target_text.startswith(("plugin:", "mcp:", "builtin:")):
            items[:] = [
                p
                for p in items
                if not (p["kind"] == "source" and p["value"] == target_text)
            ]
        else:
            category = resolve_category_alias(target_text)
            if category is not None:
                items[:] = [
                    p
                    for p in items
                    if not (p["kind"] == "category" and p["value"] == category)
                ]
            else:
                items[:] = [
                    p
                    for p in items
                    if not (p["kind"] == "pattern" and p["target"] == target_text)
                ]
        return len(items) < before

    def set_full_mode(self, umo: str, enabled: bool) -> None:
        if enabled:
            self._full_mode.add(umo)
        else:
            self._full_mode.discard(umo)

    def is_full_mode(self, umo: str) -> bool:
        return umo in self._full_mode

    def get_active_pins(
        self, umo: str, now_ts: float | None = None
    ) -> list[dict[str, Any]]:
        now = time.time() if now_ts is None else float(now_ts)
        items = self._pins.get(umo, [])
        active = [
            p
            for p in items
            if p["expires_at"] is None or float(p["expires_at"]) > now
        ]
        if len(active) != len(items):
            self._pins[umo] = active
        return [dict(p) for p in active]

    def snapshot_all(self, now_ts: float | None = None) -> dict[str, dict[str, Any]]:
        """返回所有有置顶或全量模式会话的状态快照。"""
        umos = set(self._pins.keys()) | set(self._full_mode)
        out: dict[str, dict[str, Any]] = {}
        for umo in sorted(umos):
            pins = self.get_active_pins(umo, now_ts=now_ts)
            full = self.is_full_mode(umo)
            if pins or full:
                out[umo] = {"full_mode": full, "pins": pins}
        return out

    def clear(self, umo: str) -> None:
        self._pins.pop(umo, None)
        self._full_mode.discard(umo)


def _matches_any(name: str, patterns: list[str]) -> bool:
    return any(fnmatch.fnmatchcase(name, pat) for pat in patterns)


def _matches_source(tool: ToolMeta, sources: set[str]) -> bool:
    if not sources:
        return False
    if tool.origin_id and tool.origin_id in sources:
        return True
    if tool.origin_name and tool.origin_name in sources:
        return True
    return False


def _matches_pin(tool: ToolMeta, pins: list[dict[str, Any]]) -> bool:
    for pin in pins:
        kind = pin.get("kind")
        value = str(pin.get("value") or "")
        if kind == "source" and _matches_source(tool, {value}):
            return True
        if kind == "category" and tool.category == value:
            return True
        if kind == "pattern" and (
            tool.name == value or fnmatch.fnmatchcase(tool.name, value)
        ):
            return True
    return False


def explain_tool_visibility(
    tool: ToolMeta,
    *,
    config: dict[str, Any],
    active_pins: list[dict[str, Any]] | None = None,
    full_mode: bool = False,
) -> tuple[bool, str]:
    """返回单个工具在当前规则下是否常驻及命中的规则原因。

    优先级（从高到低）：
    1. meta（toolbox_search / toolbox_call 入口工具） -> visible
    2. disabled / full_mode -> visible
    3. pin（会话临时置顶） -> visible
    4. tool_hidden（always_hidden_patterns） -> hidden
    5. tool_visible（always_visible_patterns） -> visible
    6. source_hidden（always_hidden_sources） -> hidden
    7. source_visible（always_visible_sources） -> visible
    8. default（默认收入抽屉） -> hidden
    """
    if tool.name in TOOLBOX_META_TOOL_NAMES:
        return True, "meta"
    if tool.name in FRAMEWORK_CRITICAL_TOOL_NAMES:
        return True, "framework"
    cfg = config or {}
    if not cfg.get("enabled", True):
        return True, "disabled"
    if full_mode:
        return True, "full_mode"

    pins = active_pins or []
    if _matches_pin(tool, pins):
        return True, "pin"

    hidden_patterns = parse_pattern_list(cfg.get("always_hidden_patterns", ""))
    if _matches_any(tool.name, hidden_patterns):
        return False, "tool_hidden"

    if "always_visible_patterns" in cfg:
        visible_patterns = parse_pattern_list(cfg.get("always_visible_patterns"))
    else:
        visible_patterns = list(DEFAULT_CORE_PATTERNS)
    if _matches_any(tool.name, visible_patterns):
        return True, "tool_visible"

    hidden_sources = set(parse_pattern_list(cfg.get("always_hidden_sources", [])))
    if _matches_source(tool, hidden_sources):
        return False, "source_hidden"

    visible_sources = set(parse_pattern_list(cfg.get("always_visible_sources", [])))
    if _matches_source(tool, visible_sources):
        return True, "source_visible"

    return False, "default"


def partition_tools(
    tools: list[ToolMeta],
    *,
    config: dict[str, Any],
    active_pins: list[dict[str, Any]] | None = None,
    full_mode: bool = False,
) -> tuple[list[ToolMeta], list[ToolMeta]]:
    """把工具拆分为 (常驻可见, 抽屉隐藏)，保持原相对顺序。"""
    cfg = config or {}
    min_tools = int(cfg.get("min_tools_to_activate", 30))
    if not cfg.get("enabled", True) or full_mode or len(tools) <= min_tools:
        return list(tools), []

    visible: list[ToolMeta] = []
    hidden: list[ToolMeta] = []
    for tool in tools:
        is_vis, _ = explain_tool_visibility(
            tool, config=cfg, active_pins=active_pins, full_mode=full_mode
        )
        if is_vis:
            visible.append(tool)
        else:
            hidden.append(tool)
    return visible, hidden


def _param_names(parameters: dict[str, Any]) -> list[str]:
    props = parameters.get("properties") if isinstance(parameters, dict) else None
    if isinstance(props, dict):
        return [str(k) for k in props.keys()]
    return []


def compact_parameters(parameters: Any) -> dict[str, Any]:
    """把完整 JSON Schema 压成「参数名 + 类型 + 必填 + 简述」的精简版。

    精简版足以让模型正确拼出调用参数，但体积通常只有完整 schema 的 1/5~1/3，
    避免一次检索把数千 token 写进对话历史并在此后每一轮重复发送。
    """
    if not isinstance(parameters, dict):
        return {"type": "object", "properties": {}}
    props = parameters.get("properties")
    compact_props: dict[str, Any] = {}
    if isinstance(props, dict):
        for key, meta in props.items():
            if isinstance(meta, dict):
                item: dict[str, Any] = {"type": meta.get("type", "any")}
                desc = str(meta.get("description") or "")
                if desc:
                    item["description"] = desc[:80]
                if isinstance(meta.get("enum"), list):
                    item["enum"] = meta["enum"]
                if "default" in meta:
                    item["default"] = meta["default"]
                items = meta.get("items")
                if isinstance(items, dict):
                    item["items"] = {"type": items.get("type", "any")}
            else:
                item = {"type": "any"}
            compact_props[str(key)] = item
    out: dict[str, Any] = {
        "type": parameters.get("type", "object"),
        "properties": compact_props,
    }
    required = parameters.get("required")
    if isinstance(required, list) and required:
        out["required"] = [str(r) for r in required]
    return out


def mask_umo(umo: str) -> str:
    """把会话标识脱敏后用于日志：保留平台与消息类型，账号/群号只留末 4 位。"""
    text = str(umo or "")
    parts = text.split(":")
    if len(parts) >= 3 and parts[-1]:
        tail = parts[-1]
        parts[-1] = ("*" * max(len(tail) - 4, 0)) + tail[-4:]
    return ":".join(parts)


def search_hidden_tools(
    hidden_tools: list[ToolMeta],
    *,
    query: str = "",
    category: str = "",
    limit: int = 10,
    full_schema: bool = False,
) -> dict[str, Any]:
    """检索抽屉工具；无查询词时返回分类索引，同时支持按插件/MCP 来源名匹配。

    默认返回精简版参数 schema（``full_schema=False``），需要完整定义时传 ``full_schema=True``。
    返回结构与旧版保持兼容：每条匹配仍带 ``parameters`` 字段，只是内容更紧凑。
    """
    query_text = (query or "").strip()
    category_text = (category or "").strip()
    total_hidden = len(hidden_tools)

    if not query_text and not category_text:
        counts: dict[str, list[str]] = {}
        for tool in hidden_tools:
            counts.setdefault(tool.category or "other", []).append(tool.name)
        categories = [
            {
                "category": key,
                "label": CATEGORY_SPECS.get(key, CATEGORY_SPECS["other"])["label"],
                "count": len(names),
                "sample_tools": names[:5],
            }
            for key, names in sorted(counts.items(), key=lambda kv: (-len(kv[1]), kv[0]))
        ]
        return {
            "mode": "index",
            "total_hidden": total_hidden,
            "categories": categories,
            "matches": [],
        }

    cat_filter = resolve_category_alias(category_text) if category_text else None
    if category_text and cat_filter is None:
        return {
            "mode": "search",
            "total_hidden": total_hidden,
            "categories": [],
            "matches": [],
            "error": f"未识别分类：{category_text}",
            "invalid_category": category_text,
            "available_categories": [
                {"category": key, "label": spec["label"]}
                for key, spec in CATEGORY_SPECS.items()
            ],
        }
    tokens = [t.lower() for t in re.split(r"[\s,、，;]+", query_text) if t]
    scored: list[tuple[int, int, ToolMeta]] = []
    cat_hits: dict[str, int] = {}

    for idx, tool in enumerate(hidden_tools):
        if cat_filter is not None and tool.category != cat_filter:
            continue
        name_l = tool.name.lower()
        desc_l = (tool.description or "").lower()
        origin_l = f"{tool.origin_name} {tool.origin_label} {tool.origin_id}".lower()
        spec = CATEGORY_SPECS.get(tool.category, CATEGORY_SPECS["other"])
        cat_text = (str(spec["label"]) + " " + " ".join(spec["keywords"])).lower()
        param_names = [p.lower() for p in _param_names(tool.parameters)]

        if not tokens:
            score = 1
        else:
            score = 0
            for tok in tokens:
                if name_l == tok:
                    score += 100
                elif tok in name_l:
                    score += 50
                elif tok in origin_l:
                    score += 40
                elif tok in cat_text:
                    score += 30
                elif tok in desc_l:
                    score += 15
                elif any(tok in p for p in param_names):
                    score += 5
            if score == 0:
                continue
        scored.append((-score, idx, tool))
        cat_hits[tool.category] = cat_hits.get(tool.category, 0) + 1

    scored.sort(key=lambda item: (item[0], item[1]))
    matches = []
    for _, _, tool in scored[: max(limit, 0)]:
        desc = tool.description or ""
        if len(desc) > 120:
            desc = desc[:120]
        match_item: dict[str, Any] = {
            "name": tool.name,
            "category": tool.category,
            "category_label": CATEGORY_SPECS.get(
                tool.category, CATEGORY_SPECS["other"]
            )["label"],
            "description": desc,
            "parameters": tool.parameters
            if full_schema
            else compact_parameters(tool.parameters),
        }
        if tool.origin_label:
            match_item["source"] = tool.origin_label
        matches.append(match_item)
    categories = [
        {
            "category": key,
            "label": CATEGORY_SPECS.get(key, CATEGORY_SPECS["other"])["label"],
            "count": count,
        }
        for key, count in sorted(cat_hits.items(), key=lambda kv: (-kv[1], kv[0]))
    ]
    return {
        "mode": "search",
        "total_hidden": total_hidden,
        "categories": categories,
        "matches": matches,
        "schema_mode": "full" if full_schema else "compact",
    }


def build_toolbox_prompt_note(
    hidden_tools: list[ToolMeta],
    *,
    pinned_targets: list[str] | None = None,
) -> str:
    """生成确定性（无时间戳/随机值）的按需工具箱系统提示。

    v2.1.0 起文案不再包含抽屉数量与分类计数：这些数字会随插件动态挂载工具而逐轮变化，
    一旦变化就会让整段系统提示词失效，破坏大模型的前缀缓存。分类名称来自固定的
    ``CATEGORY_SPECS``，因此文案在任何会话、任何工具集下都逐字相同。
    """
    if not hidden_tools:
        return ""
    stable_labels = "、".join(
        spec["label"] for key, spec in CATEGORY_SPECS.items() if key != "other"
    )
    lines = [
        f"{TOOLBOX_PROMPT_MARKER}本会话有低频扩展工具收纳在抽屉中（分类：{stable_labels}）。",
        "日常闲聊无需调用工具；当用户请求需要上述扩展能力时，先调用 toolbox_search（可传 query 或 category）查找工具名与参数，再在同一轮调用 toolbox_call（传 name 和 arguments）直接执行。",
    ]
    if pinned_targets:
        lines.append("本轮已临时钉回桌面：" + "、".join(sorted(pinned_targets)) + "。")
    return "\n".join(lines)


def parse_tool_arguments(raw_args: Any) -> dict[str, Any]:
    """解析工具参数：支持 dict、JSON 字符串、markdown 代码块及二次转义 JSON。"""
    if raw_args is None or raw_args == "":
        return {}
    if isinstance(raw_args, dict):
        return dict(raw_args)
    if not isinstance(raw_args, str):
        raise ValueError(f"工具参数必须是 JSON 对象或字符串，收到 {type(raw_args).__name__}")

    text = raw_args.strip()
    fence = re.match(r"^```(?:json|JSON)?\s*(.*?)\s*```$", text, re.DOTALL)
    if fence:
        text = fence.group(1).strip()

    value: Any = text
    for _ in range(3):
        if isinstance(value, dict):
            return dict(value)
        if not isinstance(value, str):
            break
        try:
            value = json.loads(value)
        except json.JSONDecodeError as exc:
            raise ValueError(f"工具参数 JSON 解析失败: {exc}") from exc
    if isinstance(value, dict):
        return dict(value)
    raise ValueError("工具参数解析后不是 JSON 对象（dict）")


def coerce_tool_arguments(
    args: dict[str, Any], parameters_schema: dict[str, Any] | None
) -> dict[str, Any]:
    """按目标工具 JSON Schema 对常见的字符串化数字/布尔参数做安全类型容错转换。"""
    if not isinstance(args, dict) or not isinstance(parameters_schema, dict):
        return dict(args) if isinstance(args, dict) else {}
    props = parameters_schema.get("properties")
    if not isinstance(props, dict) or not props:
        return dict(args)

    coerced = dict(args)
    for key, value in list(coerced.items()):
        prop_meta = props.get(key)
        if not isinstance(prop_meta, dict) or not isinstance(value, str):
            continue
        expected = prop_meta.get("type")
        if isinstance(expected, list):
            expected_types = {str(t) for t in expected}
        elif isinstance(expected, str):
            expected_types = {expected}
        else:
            continue
        text = value.strip()
        if not text:
            continue
        if "integer" in expected_types and "string" not in expected_types:
            try:
                coerced[key] = int(text)
            except ValueError:
                pass
        elif "number" in expected_types and "string" not in expected_types:
            try:
                coerced[key] = float(text)
            except ValueError:
                pass
        elif "boolean" in expected_types and "string" not in expected_types:
            low = text.lower()
            if low in ("true", "1", "yes"):
                coerced[key] = True
            elif low in ("false", "0", "no"):
                coerced[key] = False
    return coerced


# ---------------------------------------------------------------------------
# ToolSchema 元校验缓存补丁器（线程安全、幂等安装、可干净卸载）
# ---------------------------------------------------------------------------

try:
    import jsonschema as _jsonschema
except ImportError:  # pragma: no cover - 无 jsonschema 环境下安全降级
    _jsonschema = None  # type: ignore[assignment]


class ToolSchemaValidationCache:
    """仅缓存已通过 Draft202012 META_SCHEMA 校验的 dict schema。"""

    def __init__(self, max_entries: int = 4096) -> None:
        self.max_entries = max(1, int(max_entries))
        self._lock = threading.RLock()
        self._entries: OrderedDict[str, None] = OrderedDict()
        self._hits = 0
        self._misses = 0
        self._original_validate: Any = None
        self._installed = False

    @property
    def installed(self) -> bool:
        return self._installed

    def _make_key(self, instance: dict) -> str | None:
        try:
            return json.dumps(instance, sort_keys=True, ensure_ascii=False)
        except (TypeError, ValueError, RecursionError):
            return None

    def validate(self, instance: Any, schema: Any = None, *args: Any, **kwargs: Any) -> Any:
        original = self._original_validate
        if original is None:
            if _jsonschema is None:
                raise RuntimeError("jsonschema is not available")
            original = _jsonschema.validate
        if (
            _jsonschema is None
            or schema is not _jsonschema.Draft202012Validator.META_SCHEMA
            or args
            or kwargs
            or not isinstance(instance, dict)
        ):
            return original(instance, schema, *args, **kwargs)

        key = self._make_key(instance)
        if key is None:
            return original(instance, schema)

        with self._lock:
            if key in self._entries:
                self._entries.move_to_end(key)
                self._hits += 1
                return None
            self._misses += 1

        result = original(instance, schema)
        with self._lock:
            if key not in self._entries:
                if len(self._entries) >= self.max_entries:
                    self._entries.popitem(last=False)
                self._entries[key] = None
        return result

    def install(self) -> bool:
        """幂等安装到 jsonschema.validate；返回本次是否新安装。"""
        if _jsonschema is None:
            return False
        with self._lock:
            if self._installed:
                return False
            current = _jsonschema.validate
            if getattr(current, "_toolbox_validation_cache", None) is self:
                self._installed = True
                return False
            self._original_validate = current

            @functools.wraps(current)
            def wrapper(instance: Any, schema: Any = None, *args: Any, **kwargs: Any) -> Any:
                return self.validate(instance, schema, *args, **kwargs)

            wrapper._toolbox_validation_cache = self  # type: ignore[attr-defined]
            wrapper._toolbox_original_validate = current  # type: ignore[attr-defined]
            _jsonschema.validate = wrapper
            self._installed = True
            return True

    def uninstall(self) -> bool:
        """干净卸载并还原原始 jsonschema.validate；返回本次是否执行卸载。"""
        if _jsonschema is None:
            return False
        with self._lock:
            if not self._installed:
                return False
            current = _jsonschema.validate
            if getattr(current, "_toolbox_validation_cache", None) is self:
                _jsonschema.validate = self._original_validate
            self._installed = False
            return True

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()

    def stats(self) -> dict[str, Any]:
        with self._lock:
            return {
                "enabled": self._installed,
                "hits": self._hits,
                "misses": self._misses,
                "entries": len(self._entries),
            }


_DEFAULT_VALIDATION_CACHE = ToolSchemaValidationCache(max_entries=4096)


def install_tool_schema_validation_cache(
    max_entries: int = 4096,
) -> ToolSchemaValidationCache:
    """幂等安装默认元校验缓存补丁器并返回实例。"""
    global _DEFAULT_VALIDATION_CACHE
    with _DEFAULT_VALIDATION_CACHE._lock:
        if _DEFAULT_VALIDATION_CACHE.installed and _DEFAULT_VALIDATION_CACHE.max_entries != max(1, int(max_entries)):
            _DEFAULT_VALIDATION_CACHE.uninstall()
            _DEFAULT_VALIDATION_CACHE = ToolSchemaValidationCache(max_entries=max_entries)
        _DEFAULT_VALIDATION_CACHE.install()
        return _DEFAULT_VALIDATION_CACHE


def uninstall_tool_schema_validation_cache() -> bool:
    """卸载默认元校验缓存补丁器，还原原始 jsonschema.validate。"""
    return _DEFAULT_VALIDATION_CACHE.uninstall()


def get_validation_cache_stats() -> dict[str, Any]:
    """获取默认元校验缓存补丁器的统计指标。"""
    return _DEFAULT_VALIDATION_CACHE.stats()
