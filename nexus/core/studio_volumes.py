"""Scoped local volumes with path-jail checks, read-only flags, disk guards, and run-as."""

from __future__ import annotations

import base64
import json
import os
import re
import shutil
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from nexus.connectors.run_as import RunAsContext, run_as_authority
from nexus.core.tool_guardrails import DiskGuard

_VOLUME_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")


class VolumeError(ValueError):
    """Raised on invalid volume names, path escapes, or read-only writes."""


def _now_iso() -> str:
    return datetime.now(tz=UTC).isoformat()


class VolumeManager:
    """Manages named, sandboxed file volumes inside ``root_dir``."""

    def __init__(
        self,
        root_dir: str | os.PathLike[str],
        *,
        disk_guard: DiskGuard | None = None,
        max_file_bytes: int = 16 * 1024 * 1024,
    ) -> None:
        self.root = Path(root_dir).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.registry_path = self.root / "_registry.json"
        self.disk_guard = disk_guard
        self.max_file_bytes = int(max_file_bytes)
        self._lock = threading.Lock()

    def _load_registry(self) -> dict[str, dict[str, Any]]:
        if not self.registry_path.exists():
            return {}
        try:
            data = json.loads(self.registry_path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def _save_registry(self, data: dict[str, dict[str, Any]]) -> None:
        tmp = self.registry_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2, sort_keys=True), encoding="utf-8")
        tmp.replace(self.registry_path)

    @staticmethod
    def _validate_name(name: str) -> str:
        clean = str(name or "").strip()
        if not _VOLUME_NAME_RE.match(clean):
            raise VolumeError(
                "Volume name must match ^[a-z0-9][a-z0-9_-]{0,63}$"
            )
        return clean

    @staticmethod
    def _authorize(run_as: RunAsContext | None, action: str) -> None:
        if run_as is not None:
            run_as_authority.authorize(run_as, connector="volume", action=action)

    def _volume_meta(self, name: str) -> dict[str, Any]:
        clean = self._validate_name(name)
        meta = self._load_registry().get(clean)
        if not meta:
            raise VolumeError(f"Volume not found: {clean}")
        return meta

    def _safe_path(self, volume: str, rel_path: str) -> tuple[dict[str, Any], Path, Path]:
        meta = self._volume_meta(volume)
        vol_dir = (self.root / meta["name"]).resolve()
        if not vol_dir.is_relative_to(self.root):
            raise VolumeError("Volume directory escaped root")
        raw_rel = str(rel_path or "").strip()
        if not raw_rel:
            raise VolumeError("Path is required")
        candidate_rel = Path(raw_rel)
        if candidate_rel.is_absolute() or ".." in candidate_rel.parts:
            raise VolumeError("Path must be relative and stay inside the volume")
        target = (vol_dir / candidate_rel).resolve()
        if not target.is_relative_to(vol_dir) or target == vol_dir:
            raise VolumeError("Path escapes volume boundary")
        return meta, vol_dir, target

    def create_volume(
        self,
        name: str,
        *,
        read_only: bool = False,
        description: str = "",
    ) -> dict[str, Any]:
        clean = self._validate_name(name)
        with self._lock:
            reg = self._load_registry()
            if clean in reg:
                raise VolumeError(f"Volume already exists: {clean}")
            vol_dir = (self.root / clean).resolve()
            vol_dir.mkdir(parents=True, exist_ok=True)
            meta = {
                "name": clean,
                "read_only": bool(read_only),
                "description": str(description or ""),
                "created_at": _now_iso(),
            }
            reg[clean] = meta
            self._save_registry(reg)
        return dict(meta)

    def list_volumes(self) -> list[dict[str, Any]]:
        with self._lock:
            reg = self._load_registry()
        return [dict(reg[k]) for k in sorted(reg)]

    def delete_volume(self, name: str) -> bool:
        clean = self._validate_name(name)
        with self._lock:
            reg = self._load_registry()
            if clean not in reg:
                return False
            vol_dir = (self.root / clean).resolve()
            if vol_dir.exists() and vol_dir.is_relative_to(self.root):
                shutil.rmtree(vol_dir)
            reg.pop(clean, None)
            self._save_registry(reg)
        return True

    def list_files(
        self,
        volume: str,
        *,
        prefix: str = "",
        run_as: RunAsContext | None = None,
    ) -> list[dict[str, Any]]:
        self._authorize(run_as, "read")
        meta = self._volume_meta(volume)
        vol_dir = (self.root / meta["name"]).resolve()
        if not vol_dir.exists():
            return []
        clean_prefix = str(prefix or "").lstrip("/")
        items: list[dict[str, Any]] = []
        for path in sorted(vol_dir.rglob("*")):
            if not path.is_file() or path.is_symlink():
                continue
            rel = path.relative_to(vol_dir).as_posix()
            if clean_prefix and not rel.startswith(clean_prefix):
                continue
            stat = path.stat()
            items.append(
                {
                    "path": rel,
                    "size_bytes": int(stat.st_size),
                    "modified_at": datetime.fromtimestamp(stat.st_mtime, tz=UTC).isoformat(),
                }
            )
        return items

    def read_file(
        self,
        volume: str,
        rel_path: str,
        *,
        encoding: str = "utf-8",
        run_as: RunAsContext | None = None,
    ) -> dict[str, Any]:
        self._authorize(run_as, "read")
        meta, vol_dir, target = self._safe_path(volume, rel_path)
        if not target.exists() or not target.is_file():
            raise FileNotFoundError(f"File not found: {rel_path}")
        raw = target.read_bytes()
        rel = target.relative_to(vol_dir).as_posix()
        if encoding == "base64":
            content = base64.b64encode(raw).decode("ascii")
        elif encoding == "utf-8":
            content = raw.decode("utf-8")
        else:
            raise VolumeError("encoding must be 'utf-8' or 'base64'")
        return {
            "volume": meta["name"],
            "path": rel,
            "size_bytes": len(raw),
            "encoding": encoding,
            "content": content,
        }

    def write_file(
        self,
        volume: str,
        rel_path: str,
        content: str,
        *,
        encoding: str = "utf-8",
        run_as: RunAsContext | None = None,
    ) -> dict[str, Any]:
        self._authorize(run_as, "write")
        meta, vol_dir, target = self._safe_path(volume, rel_path)
        if meta.get("read_only"):
            raise VolumeError(f"Volume '{meta['name']}' is read-only")
        if encoding == "base64":
            raw = base64.b64decode(content.encode("ascii"), validate=True)
        elif encoding == "utf-8":
            raw = str(content).encode("utf-8")
        else:
            raise VolumeError("encoding must be 'utf-8' or 'base64'")
        if len(raw) > self.max_file_bytes:
            raise VolumeError(f"File size {len(raw)} exceeds limit {self.max_file_bytes}")
        if self.disk_guard is not None:
            self.disk_guard.check_write(len(raw))
        target.parent.mkdir(parents=True, exist_ok=True)
        if not target.parent.resolve().is_relative_to(vol_dir):
            raise VolumeError("Target directory escapes volume boundary")
        tmp = target.with_name(f".{target.name}.{os.getpid()}.tmp")
        tmp.write_bytes(raw)
        tmp.replace(target)
        return {
            "volume": meta["name"],
            "path": target.relative_to(vol_dir).as_posix(),
            "size_bytes": len(raw),
        }

    def delete_file(
        self,
        volume: str,
        rel_path: str,
        *,
        run_as: RunAsContext | None = None,
    ) -> bool:
        self._authorize(run_as, "write")
        meta, _vol_dir, target = self._safe_path(volume, rel_path)
        if meta.get("read_only"):
            raise VolumeError(f"Volume '{meta['name']}' is read-only")
        if not target.exists():
            return False
        target.unlink()
        return True

    def copy_file(
        self,
        src_volume: str,
        src_path: str,
        dst_volume: str,
        dst_path: str,
        *,
        run_as: RunAsContext | None = None,
    ) -> dict[str, Any]:
        loaded = self.read_file(src_volume, src_path, encoding="base64", run_as=run_as)
        return self.write_file(
            dst_volume,
            dst_path,
            loaded["content"],
            encoding="base64",
            run_as=run_as,
        )


__all__ = ["VolumeError", "VolumeManager"]
