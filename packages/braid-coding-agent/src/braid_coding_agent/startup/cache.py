"""JSON 文件缓存的公共读写。

缓存文件带结构版本与逐条指纹。读取失败、版本不符或单条结构损坏时按空缓存处理；
写不进去只记录警告，启动流程继续。缓存只影响速度，不能成为启动失败的新来源。
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
from pathlib import Path

from braid_ai.types import JsonValue

__all__ = ["CACHE_VERSION", "JsonCacheFile", "file_fingerprint"]

logger = logging.getLogger(__name__)

#: 通用缓存结构版本。字段变化时提升它，旧文件自动失效。
CACHE_VERSION = 1


def file_fingerprint(path: Path, *, extra: str = "") -> str:
    """文件内容变化的代理指纹：修改时间、大小与一段调用方上下文。

    不读文件正文。修改时间在同一纳秒内不变且大小恰好相同的改写不会被识别，
    这是为了避免每次启动都把全部文件读一遍而付出的已知代价。
    """
    stat = path.stat()
    suffix = hashlib.sha256(extra.encode("utf-8")).hexdigest()[:12] if extra else ""
    return f"{stat.st_mtime_ns}:{stat.st_size}:{suffix}"


class JsonCacheFile:
    """一个带版本信封与字符串键的 JSON 缓存文件。"""

    def __init__(self, path: Path) -> None:
        self.path = path

    def load(self) -> dict[str, dict[str, JsonValue]]:
        if not self.path.is_file():
            return {}
        try:
            payload: JsonValue = json.loads(self.path.read_text(encoding="utf-8-sig"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            logger.debug("忽略无法读取的缓存 %s：%s", self.path, exc)
            return {}
        if not isinstance(payload, dict) or payload.get("version") != CACHE_VERSION:
            return {}
        entries = payload.get("entries")
        if not isinstance(entries, dict):
            return {}
        result: dict[str, dict[str, JsonValue]] = {}
        for key, value in entries.items():
            if isinstance(value, dict):
                result[str(key)] = dict(value)
        return result

    def save(self, entries: dict[str, dict[str, JsonValue]]) -> None:
        payload = {"version": CACHE_VERSION, "entries": entries}
        temporary = self.path.with_name(self.path.name + ".tmp")
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            temporary.write_text(
                json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
            )
            os.replace(temporary, self.path)
        except OSError as exc:
            logger.debug("无法写入缓存 %s：%s", self.path, exc)
            temporary.unlink(missing_ok=True)
