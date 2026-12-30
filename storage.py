# -*- coding: utf-8 -*-
"""插件运行期状态基础设施：数据目录解析、有界 LRU 容器、安全 JSON/JSONL 读写、
错误文本脱敏与换窗历史持久化（纯标准库，不依赖 AstrBot 运行时）。

设计约束：
- 任何读写异常都必须安全降级，绝不向调用方抛异常、绝不阻塞主流程；
- 落盘的会话标识一律脱敏（``mask_umo``）或哈希（``hash_umo``），不写明文 UMO。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import threading
from collections import OrderedDict
from pathlib import Path
from typing import Any, Iterable

try:
    from .core import mask_umo
except ImportError:  # pragma: no cover - 顶层直接导入兼容
    from core import mask_umo  # type: ignore[no-redef]


PLUGIN_NAME = "astrbot_plugin_toolbox"

#: 允许在测试 / 无宿主环境下显式指定插件数据目录（不设则走 AstrBot 插件数据目录）
DATA_DIR_ENV = "TOOLBOX_DATA_DIR"

#: 会话级内存容器的默认上限（防止长期运行内存只增不减）
DEFAULT_SESSION_CACHE_LIMIT = 200

#: 换窗历史保留条数
DEFAULT_ROLLOVER_HISTORY_LIMIT = 200


def resolve_plugin_data_dir(plugin_name: str = PLUGIN_NAME) -> Path:
    """解析插件数据目录。

    优先级：环境变量 ``TOOLBOX_DATA_DIR`` > AstrBot 插件数据目录 > 插件内 ``data/`` 目录。
    任何一步失败都安全降级，绝不抛异常。
    """
    env_dir = str(os.environ.get(DATA_DIR_ENV) or "").strip()
    if env_dir:
        return Path(env_dir).expanduser()
    try:
        from astrbot.core.utils.astrbot_path import get_astrbot_plugin_data_path

        return Path(get_astrbot_plugin_data_path()) / plugin_name
    except Exception:
        pass
    return Path(__file__).resolve().parent / "data"


class BoundedLRUDict(OrderedDict):
    """有界 LRU 字典：超过 ``max_size`` 时淘汰最久未访问的键。

    兼容普通 dict 的常用接口（``get`` / ``[]`` / ``pop`` / ``clear`` / ``items`` /
    ``__contains__``），额外保证「读也算访问」，因此热点会话不会被误淘汰。
    """

    def __init__(self, max_size: int = DEFAULT_SESSION_CACHE_LIMIT) -> None:
        super().__init__()
        self.max_size = max(1, int(max_size))

    def __getitem__(self, key: Any) -> Any:
        value = super().__getitem__(key)
        self.move_to_end(key)
        return value

    def get(self, key: Any, default: Any = None) -> Any:
        if super().__contains__(key):
            self.move_to_end(key)
            return super().__getitem__(key)
        return default

    def __setitem__(self, key: Any, value: Any) -> None:
        super().__setitem__(key, value)
        self.move_to_end(key)
        while len(self) > self.max_size:
            self.popitem(last=False)

    def setdefault(self, key: Any, default: Any = None) -> Any:
        if super().__contains__(key):
            self.move_to_end(key)
            return super().__getitem__(key)
        self[key] = default
        return default

    def touch(self, key: Any) -> None:
        """把已存在的键标记为最近使用。"""
        if super().__contains__(key):
            self.move_to_end(key)


def hash_umo(umo: str, salt: str = "astrbot_plugin_toolbox") -> str:
    """把会话标识哈希成不可逆的短键，用于落盘关联而不泄露明文 UMO。"""
    text = f"{salt}:{str(umo or '')}"
    try:
        return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]
    except Exception:  # pragma: no cover - 理论上不会发生
        return "0" * 16


# ---------------------------------------------------------------------------
# 安全 JSON / JSONL 读写（全部吞异常）
# ---------------------------------------------------------------------------


def read_json_safe(path: Any, default: Any = None) -> Any:
    """读取 JSON 文件；文件缺失/损坏/无权限时返回 ``default``。"""
    try:
        text = Path(path).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError, TypeError, ValueError):
        return default
    if not text.strip():
        return default
    try:
        return json.loads(text)
    except (json.JSONDecodeError, ValueError):
        return default


def write_json_atomic(path: Any, data: Any) -> bool:
    """原子写 JSON（先写临时文件再 ``os.replace``）；失败返回 False，不抛异常。"""
    target = Path(path)
    tmp = target.with_name(target.name + ".tmp")
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(data, ensure_ascii=False, indent=2)
        tmp.write_text(payload, encoding="utf-8")
        os.replace(tmp, target)
        return True
    except (OSError, TypeError, ValueError):
        try:
            tmp.unlink()
        except OSError:
            pass
        return False


def append_jsonl(path: Any, record: Any) -> bool:
    """追加一行 JSONL；失败返回 False。"""
    try:
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")
        return True
    except (OSError, TypeError, ValueError):
        return False


def read_jsonl(path: Any) -> list[dict[str, Any]]:
    """读取 JSONL，逐行容错；文件不可读时返回已解析到的部分（可能为空）。"""
    out: list[dict[str, Any]] = []
    try:
        with Path(path).open("r", encoding="utf-8") as fh:
            for line in fh:
                text = line.strip()
                if not text:
                    continue
                try:
                    item = json.loads(text)
                except (json.JSONDecodeError, ValueError):
                    continue
                if isinstance(item, dict):
                    out.append(item)
    except (OSError, UnicodeDecodeError, TypeError, ValueError):
        return out
    return out


def rewrite_jsonl(path: Any, records: Iterable[Any]) -> bool:
    """整体重写 JSONL（原子替换），用于去重 / 聚合 / 裁剪；失败返回 False。"""
    target = Path(path)
    tmp = target.with_name(target.name + ".tmp")
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        lines = [json.dumps(item, ensure_ascii=False) for item in records]
        tmp.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")
        os.replace(tmp, target)
        return True
    except (OSError, TypeError, ValueError):
        try:
            tmp.unlink()
        except OSError:
            pass
        return False


# ---------------------------------------------------------------------------
# 错误文本脱敏（回灌给大模型前过滤本机路径 / URL 凭据 / 长 token）
# ---------------------------------------------------------------------------

_URL_CREDENTIALS = re.compile(
    r"(?P<scheme>[A-Za-z][A-Za-z0-9+.\-]*://)(?P<user>[^/\s:@]+)(?::[^/\s@]*)?@"
)
_URL_SECRET_PARAM = re.compile(
    r"(?i)\b(token|access_token|api_key|apikey|secret|password|passwd|pwd|signature|sig)"
    r"=([^&\s\"']+)"
)
_EMAIL = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")
_WINDOWS_PATH = re.compile(r"(?<![\w:/])[A-Za-z]:[\\/][^\s\"'<>|]*")
_UNC_PATH = re.compile(r"\\\\[^\s\"'<>|]+")
_HOME_PATH = re.compile(r"~/[^\s\"'<>|]*")
_POSIX_PATH = re.compile(r"(?<![\w:/])/(?:[^\s\"'<>|]+/)+[^\s\"'<>|]*")
_LONG_TOKEN = re.compile(r"[A-Za-z0-9_\-]{24,}")


def sanitize_error_text(value: Any, max_len: int = 160) -> str:
    """把异常文本脱敏成可安全回灌给大模型的简短说明。

    过滤项：URL 内嵌凭据、URL 密钥参数、邮箱、盘符路径 / UNC / 家目录 / POSIX 绝对路径、
    24 位以上的长 token 片段；最后压缩空白并截断到 ``max_len``。
    """
    text = value if isinstance(value, str) else str(value or "")
    if not text:
        return ""
    text = _URL_CREDENTIALS.sub(lambda m: f"{m.group('scheme')}***@", text)
    text = _URL_SECRET_PARAM.sub(lambda m: f"{m.group(1)}=<已省略>", text)
    text = _EMAIL.sub("<邮箱>", text)
    text = _WINDOWS_PATH.sub("<路径>", text)
    text = _UNC_PATH.sub("<路径>", text)
    text = _HOME_PATH.sub("<路径>", text)
    text = _POSIX_PATH.sub("<路径>", text)
    text = _LONG_TOKEN.sub("<已省略>", text)
    text = re.sub(r"\s+", " ", text).strip()
    if max_len > 0 and len(text) > max_len:
        text = text[: max(0, max_len - 1)] + "…"
    return text


# ---------------------------------------------------------------------------
# 换窗历史持久化
# ---------------------------------------------------------------------------


class RolloverHistory:
    """换窗记录持久化：JSONL（首行 meta，其余为记录），保留最近 ``max_records`` 条。

    - 记录里的 UMO 只落 ``umo_masked``（脱敏）与 ``umo_key``（不可逆哈希），不写明文；
    - ``total`` 为累计换窗次数（含已被裁剪掉的历史记录），由 meta 行持久化；
    - 读写异常全部安全降级：读失败当作空历史，写失败只影响落盘、不影响内存状态。
    """

    def __init__(
        self,
        path: Any,
        max_records: int = DEFAULT_ROLLOVER_HISTORY_LIMIT,
    ) -> None:
        self.path = Path(path)
        self.max_records = max(1, int(max_records))
        self._lock = threading.RLock()
        self._records: list[dict[str, Any]] = []
        self._by_key: dict[str, dict[str, Any]] = {}
        self._total = 0
        self.loaded = False
        self.last_error = ""

    @property
    def total(self) -> int:
        with self._lock:
            return self._total

    @property
    def records(self) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(item) for item in self._records]

    def load(self) -> None:
        """启动时回载历史；任何异常都安全降级为空历史。"""
        with self._lock:
            self._records = []
            self._by_key = {}
            self._total = 0
            meta_total: int | None = None
            try:
                for item in read_jsonl(self.path):
                    if item.get("type") == "meta":
                        try:
                            meta_total = max(0, int(item.get("total_rollovers", 0)))
                        except (TypeError, ValueError):
                            pass
                        continue
                    if not isinstance(item.get("umo_key"), str):
                        # 旧格式或损坏行：保留记录但无法按会话关联
                        item = dict(item)
                        item.setdefault("umo_key", "")
                    self._records.append(item)
            except Exception as exc:  # pragma: no cover - read_jsonl 已吞异常
                self.last_error = str(exc)
            if len(self._records) > self.max_records:
                self._records = self._records[-self.max_records :]
            for item in self._records:
                key = str(item.get("umo_key") or "")
                if key:
                    self._by_key[key] = item
            self._total = max(len(self._records), meta_total or 0)
            self.loaded = True

    def record(self, umo: str, entry: dict[str, Any]) -> dict[str, Any]:
        """记录一次换窗并落盘；返回落盘用的（已脱敏）记录。"""
        stored = dict(entry or {})
        stored["umo_masked"] = mask_umo(umo)
        stored["umo_key"] = hash_umo(umo)
        with self._lock:
            self._records.append(stored)
            if stored["umo_key"]:
                self._by_key[stored["umo_key"]] = stored
            self._total += 1
            if len(self._records) > self.max_records:
                for dropped in self._records[: -self.max_records]:
                    key = str(dropped.get("umo_key") or "")
                    if key and self._by_key.get(key) is dropped:
                        self._by_key.pop(key, None)
                self._records = self._records[-self.max_records :]
            self._persist()
        return stored

    def _persist(self) -> bool:
        lines: list[dict[str, Any]] = [
            {"type": "meta", "total_rollovers": self._total}
        ]
        lines.extend(self._records)
        ok = rewrite_jsonl(self.path, lines)
        if not ok:
            self.last_error = "写入换窗历史失败（已降级为仅内存记录）"
        return ok

    def last_for(self, umo: str) -> dict[str, Any] | None:
        """按会话取最近一次换窗记录（跨重启可用）。"""
        with self._lock:
            item = self._by_key.get(hash_umo(umo))
            return dict(item) if item else None

    def recent(self, limit: int = 20) -> list[dict[str, Any]]:
        with self._lock:
            count = max(0, int(limit))
            return [dict(item) for item in self._records[-count:]] if count else []

    def clear(self) -> None:
        with self._lock:
            self._records = []
            self._by_key = {}
            self._total = 0
            self._persist()
