# -*- coding: utf-8 -*-
"""astrbot_plugin_toolbox 核心逻辑（纯标准库，不依赖 AstrBot 运行时）。"""

from __future__ import annotations

import fnmatch
import json
import re
import time
from dataclasses import dataclass, field
from typing import Any

TOOLBOX_META_TOOL_NAMES = frozenset({"toolbox_search", "toolbox_call"})
TOOLBOX_PROMPT_MARKER = "【按需工具箱】"

DEFAULT_CORE_PATTERNS: tuple[str, ...] = (
    "send_message_to_user",
    "astr_kb_search",
    "web_search*",
    "fetch_url*",
    "reminder*",
    "schedule*",
)

CATEGORY_SPECS: dict[str, dict[str, Any]] = {
    "assistant_ext": {
        "label": "日常与互动",
        "keywords": ["日程", "提醒", "待办", "日历", "日记", "互动", "表情", "贴纸", "agenda", "reminder", "schedule", "calendar", "diary", "sticker"],
        "patterns": ["reminder*", "schedule*", "calendar*", "agenda*", "diary*", "*sticker*", "*emoji*"],
    },
    "memory": {
        "label": "记忆与笔记",
        "keywords": ["记忆", "笔记", "备忘", "知识库", "memory", "note", "memo", "kb"],
        "patterns": ["memory*", "*note*", "*memo*", "*_kb_*"],
    },
    "device_ctrl": {
        "label": "设备与屏幕控制",
        "keywords": ["电脑", "手机", "桌面", "截图", "屏幕", "控制", "pc", "phone", "desktop", "screen", "screenshot", "adb"],
        "patterns": ["pc_*", "phone_*", "desktop_*", "screen_*", "adb_*", "*screenshot*"],
    },
    "code_ops": {
        "label": "代码与运维",
        "keywords": ["代码", "运维", "文件", "终端", "命令行", "搜索代码", "code", "shell", "file", "git", "python"],
        "patterns": [
            "file_*", "git_*", "code_*", "shell*", "bash*", "exec*",
            "astrbot_*", "grep*", "python*",
        ],
    },
    "game": {
        "label": "游戏与娱乐",
        "keywords": ["游戏", "娱乐", "战绩", "房间", "steam", "game", "play"],
        "patterns": ["game_*", "*steam*"],
    },
    "media_read": {
        "label": "影音与阅读",
        "keywords": ["漫画", "影音", "视频", "阅读", "影视", "manga", "comic", "video", "media", "read"],
        "patterns": ["*manga*", "*comic*", "*video*", "*media*"],
    },
    "music_audio": {
        "label": "音乐与音频",
        "keywords": ["音乐", "音频", "唱歌", "点歌", "歌曲", "语音", "music", "audio", "song", "voice"],
        "patterns": ["music_*", "*song*", "*audio*", "*voice*"],
    },
    "social_forum": {
        "label": "社交与社区",
        "keywords": ["社交", "社区", "论坛", "动态", "帖子", "消息", "forum", "social", "feed", "post"],
        "patterns": ["social_*", "forum_*", "*feed*", "*thread*", "*post*"],
    },
    "profile": {
        "label": "资料与形象",
        "keywords": ["人设", "头像", "形象", "资料", "身份", "profile", "identity", "avatar"],
        "patterns": ["profile_*", "avatar_*", "identity_*"],
    },
    "agent_collab": {
        "label": "多智能体与外部扩展",
        "keywords": ["协同", "助手", "智能体", "协作", "mcp", "agent", "collab", "delegate"],
        "patterns": ["agent_*", "collab_*", "delegate_*", "mcp__*"],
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


def parse_pattern_list(raw: Any) -> list[str]:
    """把逗号/顿号/分号/换行分隔的字符串或序列解析为去空列表。"""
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
        whitelist = set(parse_pattern_list(cfg.get("whitelist_umos", "")))
        return umo in whitelist
    return True


def classify_tool(name: str, description: str = "") -> str:
    """按 CATEGORY_SPECS 顺序用 glob 匹配工具分类。"""
    for key, spec in CATEGORY_SPECS.items():
        if key == "other":
            continue
        for pattern in spec.get("patterns", []):
            if fnmatch.fnmatchcase(name, pattern):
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
    """按会话保存临时钉住的分类/工具规则与全量模式开关。"""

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
            p for p in items
            if not (p["kind"] == kind and p["value"] == value)
        ]
        items.append(record)
        return record

    def unpin(self, umo: str, target: str) -> bool:
        target_text = (target or "").strip()
        if target_text.lower() in ("all", "*") or target_text == "全部":
            had = bool(self._pins.get(umo))
            self._pins.pop(umo, None)
            return had
        category = resolve_category_alias(target_text)
        items = self._pins.get(umo, [])
        before = len(items)
        if category is not None:
            items[:] = [
                p for p in items
                if not (p["kind"] == "category" and p["value"] == category)
            ]
        else:
            items[:] = [
                p for p in items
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
            p for p in items
            if p["expires_at"] is None or float(p["expires_at"]) > now
        ]
        if len(active) != len(items):
            self._pins[umo] = active
        return [dict(p) for p in active]

    def clear(self, umo: str) -> None:
        self._pins.pop(umo, None)
        self._full_mode.discard(umo)


def _matches_any(name: str, patterns: list[str]) -> bool:
    return any(fnmatch.fnmatchcase(name, pat) for pat in patterns)


def _matches_pin(tool: ToolMeta, pins: list[dict[str, Any]]) -> bool:
    for pin in pins:
        kind = pin.get("kind")
        value = str(pin.get("value") or "")
        if kind == "category" and tool.category == value:
            return True
        if kind == "pattern" and (
            tool.name == value or fnmatch.fnmatchcase(tool.name, value)
        ):
            return True
    return False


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

    if "always_visible_patterns" in cfg:
        visible_patterns = parse_pattern_list(cfg.get("always_visible_patterns"))
    else:
        visible_patterns = list(DEFAULT_CORE_PATTERNS)
    hidden_patterns = parse_pattern_list(cfg.get("always_hidden_patterns", ""))
    pins = active_pins or []

    visible: list[ToolMeta] = []
    hidden: list[ToolMeta] = []
    for tool in tools:
        if tool.name in TOOLBOX_META_TOOL_NAMES:
            visible.append(tool)
        elif _matches_pin(tool, pins):
            visible.append(tool)
        elif _matches_any(tool.name, hidden_patterns):
            hidden.append(tool)
        elif _matches_any(tool.name, visible_patterns):
            visible.append(tool)
        else:
            hidden.append(tool)
    return visible, hidden


def _tool_bytes(tool: ToolMeta) -> int:
    if tool.bytes_size > 0:
        return tool.bytes_size
    payload = {
        "name": tool.name,
        "description": tool.description,
        "parameters": tool.parameters,
    }
    return len(json.dumps(payload, ensure_ascii=False).encode("utf-8"))


def _param_names(parameters: dict[str, Any]) -> list[str]:
    props = parameters.get("properties") if isinstance(parameters, dict) else None
    if isinstance(props, dict):
        return [str(k) for k in props.keys()]
    return []


def search_hidden_tools(
    hidden_tools: list[ToolMeta],
    *,
    query: str = "",
    category: str = "",
    limit: int = 10,
) -> dict[str, Any]:
    """检索抽屉工具；无查询词时返回分类索引。"""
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
    tokens = [t.lower() for t in re.split(r"[\s,、，;]+", query_text) if t]
    scored: list[tuple[int, int, ToolMeta]] = []
    cat_hits: dict[str, int] = {}

    for idx, tool in enumerate(hidden_tools):
        if cat_filter is not None and tool.category != cat_filter:
            continue
        name_l = tool.name.lower()
        desc_l = (tool.description or "").lower()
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
        if len(desc) > 240:
            desc = desc[:240]
        matches.append(
            {
                "name": tool.name,
                "category": tool.category,
                "category_label": CATEGORY_SPECS.get(
                    tool.category, CATEGORY_SPECS["other"]
                )["label"],
                "description": desc,
                "parameters": tool.parameters,
            }
        )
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
    }


def build_toolbox_prompt_note(
    hidden_tools: list[ToolMeta],
    *,
    pinned_targets: list[str] | None = None,
) -> str:
    """生成确定性（无时间戳/随机值）的按需工具箱系统提示。"""
    if not hidden_tools:
        return ""
    counts: dict[str, int] = {}
    for tool in hidden_tools:
        key = tool.category or "other"
        counts[key] = counts.get(key, 0) + 1
    summary = "、".join(
        f"{CATEGORY_SPECS.get(key, CATEGORY_SPECS['other'])['label']}({counts[key]})"
        for key in sorted(counts)
    )
    lines = [
        f"{TOOLBOX_PROMPT_MARKER}当前有 {len(hidden_tools)} 个低频扩展工具已收纳进抽屉：{summary}。",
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


# ---------------------------------------------------------------------------
# ToolSchema 元校验缓存补丁器（线程安全、幂等安装、可干净卸载）
# ---------------------------------------------------------------------------

import functools
import threading
from collections import OrderedDict

try:
    import jsonschema as _jsonschema
except ImportError:  # pragma: no cover - 无 jsonschema 环境下安全降级
    _jsonschema = None  # type: ignore[assignment]


class ToolSchemaValidationCache:
    """仅缓存已通过 Draft202012 META_SCHEMA 校验的 dict schema。

    缓存键为规范化 JSON 序列化结果，原位修改 dict 会产生新键，不会误命中；
    非法 schema 不写入缓存，每次都会正常抛出 ValidationError。
    """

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

        # 未命中：先调原函数校验，非法 schema 直接抛异常且不缓存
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
