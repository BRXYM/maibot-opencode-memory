"""Persistent, instance-local preferences for the admin's 3D viewer."""

import asyncio
import json
import math
import os
import re
from pathlib import Path
from tempfile import NamedTemporaryFile

KINDS = {
    "event",
    "turn",
    "summary",
    "subject",
    "facet",
    "change",
    "person",
    "word",
    "relation",
}
MODES = {"atlas", "event"}
FORCE_LIMITS = {"pull": 5, "repel": 5, "gravity": 5, "range": 1000, "maxLength": 1000}


def number(value):
    return type(value) in (int, float) and math.isfinite(value)


def valid(key, value):
    path = key.split(".")
    if key == "atlasPose.index":
        return (
            isinstance(value, list)
            and len(value) == 3
            and all(
                isinstance(v, str) and re.fullmatch(r"[a-z0-9-]{1,64}", v)
                for v in value[:2]
            )
            and type(value[2]) is int
            and 1 <= value[2] <= 4096
        )
    if (
        len(path) == 2
        and path[0] == "atlasPose"
        and re.fullmatch(r"[0-9]{1,4}", path[1])
    ):
        return (
            int(path[1]) < 4096
            and isinstance(value, str)
            and re.fullmatch(r"[0-9a-z-]{1,20}:[A-Za-z0-9+/]{1,7200}={0,2}", value)
            is not None
        )
    if key == "informationRing":
        return (
            isinstance(value, dict)
            and value.keys() == {"inner", "thickness", "height"}
            and all(number(v) for v in value.values())
            and 0 <= value["inner"] <= 4000
            and 1 <= value["thickness"] <= 1000
            and 1 <= value["height"] <= 1000
        )
    if key == "focusDistance":
        return number(value) and 2 <= value <= 100
    if key == "lineSelection":
        return isinstance(value, str) and bool(
            re.fullmatch(r"[㐀-鿿A-Za-z]{1,24}", value)
        )
    if (
        len(path) == 2
        and path[0] == "line"
        and re.fullmatch(r"[㐀-鿿A-Za-z]{1,24}", path[1])
    ):
        return isinstance(value, dict) and all(
            k in ("pull", "range", "maxLength", "elasticity")
            and number(v)
            and (0.1 if k == "maxLength" else 0)
            <= v
            <= (5 if k == "elasticity" else FORCE_LIMITS[k])
            for k, v in value.items()
        )
    if key == "spacing":
        return value in ("compact", "normal", "loose")
    if key == "physics" or (len(path) == 2 and path[0] == "title" and path[1] in KINDS):
        return type(value) is bool
    if len(path) == 2 and path[0] == "force" and path[1] in FORCE_LIMITS:
        return (
            number(value)
            and (0.1 if path[1] == "maxLength" else 0) <= value <= FORCE_LIMITS[path[1]]
        )
    if len(path) == 2 and path[0] == "layer" and path[1] in MODES:
        return isinstance(value, str) and value in KINDS
    if len(path) == 3 and path[0] == "band" and path[1] in MODES and path[2] in KINDS:
        return (
            isinstance(value, dict)
            and value.keys() == {"min", "max"}
            and all(number(v) for v in value.values())
            and value["min"] <= value["max"]
        )
    return False


class ViewSettings:
    def __init__(self, folder):
        self.path = Path(folder) / "view-settings.json"
        self.lock = asyncio.Lock()

    def read(self):
        if not self.path.exists():
            return {}
        data = json.loads(self.path.read_text(encoding="utf-8"))
        if data.get("version") != 1 or not isinstance(data.get("settings"), dict):
            raise ValueError("视图设置文件格式错误")
        return {k: v for k, v in data["settings"].items() if valid(k, v)}

    def update(self, patch, *, replace=False):
        current = {} if replace else self.read()
        current.update(patch)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = None
        try:
            with NamedTemporaryFile(
                "w", encoding="utf-8", dir=self.path.parent, delete=False
            ) as out:
                tmp = Path(out.name)
                json.dump(
                    {"version": 1, "settings": current},
                    out,
                    ensure_ascii=False,
                    indent=2,
                    allow_nan=False,
                )
                out.flush()
                os.fsync(out.fileno())
            os.replace(tmp, self.path)
        finally:
            if tmp is not None:
                tmp.unlink(missing_ok=True)

    def page(self, offset=0):
        values = self.read()
        chunk_count = values.get("atlasPose.index", ["", "", 0])[2]
        page = (
            {
                k: v
                for k, v in values.items()
                if not k.startswith("atlasPose.") or k == "atlasPose.index"
            }
            if offset == 0
            else {}
        )
        # Each position chunk is at most 7.3 KB. Keep every query below the WebUI response limit.
        end = min(offset + 32, chunk_count)
        for i in range(offset, end):
            key = f"atlasPose.{i}"
            if key in values:
                page[key] = values[key]
        return {"settings": page, "next": end if end < chunk_count else None}

    async def save(self, changes):
        patch = json.loads(changes)
        if (
            not isinstance(patch, dict)
            or not patch
            or len(patch) > 64
            or not all(valid(k, v) for k, v in patch.items())
        ):
            raise ValueError("视图设置参数无效")
        async with self.lock:
            await asyncio.to_thread(self.update, patch)
        return {"saved": True}

    async def reset(self):
        async with self.lock:
            await asyncio.to_thread(self.update, {}, replace=True)
        return {"saved": True}
