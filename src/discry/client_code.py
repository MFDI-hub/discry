"""Save complete, reproducible Discord client snapshots for every channel."""

from __future__ import annotations

import hashlib
import json
import logging
import re
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .config import Settings
    from .models import ClientSurface

logger = logging.getLogger(__name__)

_PAGE_NAME = "app.html"
_MANIFEST_NAME = "client_manifest.json"
_MANIFEST_SCHEMA = 1
_HASHED_NAME = re.compile(r"^(?P<name>.+?)\.(?P<hash>[0-9a-fA-F]+)\.(?P<ext>[^.]+)$")


class IncompleteClientCaptureError(RuntimeError):
    """Raised when a requested complete client snapshot has failed assets."""


@dataclass(frozen=True, slots=True)
class CapturedAsset:
    """One expected client asset and its exact downloaded bytes when successful."""

    path: str
    name: str
    content_hash: str
    ext: str
    url: str
    payload: bytes | None = None
    error: str | None = None

    @property
    def ok(self) -> bool:
        return self.payload is not None and self.error is None


@dataclass(frozen=True, slots=True)
class ChannelCapture:
    """One channel's surface plus page, linked scripts and complete asset payloads."""

    surface: ClientSurface
    page: str
    scripts: tuple[tuple[str, str], ...] = ()
    assets: tuple[CapturedAsset, ...] = ()
    asset_mode: str = "linked_only"

    @property
    def complete(self) -> bool:
        return self.asset_mode == "complete" and all(asset.ok for asset in self.assets)


def client_root(data_dir: Path, settings: Settings) -> Path:
    """Return the directory that holds the saved client code."""
    if settings.client_dir:
        return Path(settings.client_dir)
    return data_dir / "client"


def logical_asset_name(path: str, settings: Settings) -> str:
    """Return a stable name for any content-hashed asset, without changing its extension."""
    base = path.replace("\\", "/").rsplit("/", 1)[-1]
    if base in {"", ".", ".."}:
        return "asset"
    match = _HASHED_NAME.fullmatch(base)
    if match is None:
        return base
    digest = match.group("hash")
    if not settings.asset_hash_min_length <= len(digest) <= settings.asset_hash_max_length:
        return base
    return f"{match.group('name')}.{match.group('ext')}"


def logical_script_name(path: str, settings: Settings) -> str:
    """Return a stable file name for one asset script (legacy public helper)."""
    return logical_asset_name(path, settings)


def _channel_dir(root: Path, channel: str) -> Path:
    if channel in {"", ".", ".."} or "/" in channel or "\\" in channel:
        raise ValueError(f"Channel name cannot be a path: {channel!r}")
    return root / channel


def _write_atomic(path: Path, payload: bytes) -> None:
    """Replace one file atomically after writing a sibling temporary file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.tmp")
    try:
        temporary.write_bytes(payload)
        temporary.replace(path)
    finally:
        if temporary.exists():
            temporary.unlink()


def _write_if_changed(path: Path, payload: bytes) -> bool:
    if path.is_file() and path.read_bytes() == payload:
        return False
    _write_atomic(path, payload)
    return True


def _safe_original(path: str) -> str:
    original = path.replace("\\", "/").rsplit("/", 1)[-1]
    if original in {"", ".", ".."} or "/" in original or "\\" in original:
        raise ValueError(f"Unsafe client asset path: {path!r}")
    return original


def _put_unique(files: dict[str, bytes], path: str, payload: bytes, settings: Settings) -> str:
    """Choose a deterministic collision-safe filename without losing either payload."""
    base = _safe_original(path)
    name = logical_asset_name(path, settings)
    if name in {".", ".."} or "/" in name or "\\" in name:
        name = base
    if name in files and files[name] != payload:
        name = base
    if name in files and files[name] != payload:
        name = f"{hashlib.sha256(payload).hexdigest()[:16]}-{base}"
    files[name] = payload
    return name


def _channel_files(
    capture: ChannelCapture, settings: Settings
) -> tuple[dict[str, bytes], dict[str, Any]]:
    """Build exact payloads plus the deterministic channel manifest."""
    files: dict[str, bytes] = {_PAGE_NAME: capture.page.encode("utf-8")}
    originals: dict[str, str] = {_PAGE_NAME: "/app"}
    roles: dict[str, str] = {_PAGE_NAME: "page"}
    for path, body in capture.scripts:
        payload = body.encode("utf-8")
        name = _put_unique(files, path, payload, settings)
        originals[name] = path
        roles[name] = "script"
    asset_by_name: dict[str, CapturedAsset] = {}
    if capture.asset_mode == "complete":
        for asset in capture.assets:
            if asset.payload is None:
                continue
            payload = asset.payload
            name = _put_unique(files, asset.path, payload, settings)
            originals[name] = asset.path
            roles[name] = "asset"
            asset_by_name[name] = asset
    entries: list[dict[str, Any]] = []
    for name in sorted(files):
        payload = files[name]
        asset = asset_by_name.get(name)
        entries.append(
            {
                "path": name,
                "role": roles.get(name, "asset"),
                "original_path": asset.path if asset else originals.get(name, name),
                "name": asset.name if asset else None,
                "hash": asset.content_hash if asset else None,
                "ext": asset.ext if asset else None,
                "bytes": len(payload),
                "sha256": hashlib.sha256(payload).hexdigest(),
            }
        )
    failed = [
        {"path": a.path, "url": a.url, "error": a.error or "missing payload"}
        for a in capture.assets
        if not a.ok
    ]
    manifest: dict[str, Any] = {
        "schema_version": _MANIFEST_SCHEMA,
        "channel": capture.surface.channel,
        "build_number": capture.surface.build_number,
        "version_hash": capture.surface.version_hash,
        "mode": capture.asset_mode,
        "complete": capture.complete,
        "expected_assets": len(capture.assets) if capture.asset_mode == "complete" else None,
        "captured_assets": sum(1 for a in capture.assets if a.ok)
        if capture.asset_mode == "complete"
        else None,
        "files": entries,
        "failed": failed,
    }
    encoded = (json.dumps(manifest, indent=2, ensure_ascii=False, sort_keys=False) + "\n").encode(
        "utf-8"
    )
    files[_MANIFEST_NAME] = encoded
    return files, manifest


def write_client_files(
    data_dir: Path,
    captures: list[ChannelCapture],
    settings: Settings,
) -> list[Path]:
    """Publish complete client snapshots atomically and retain the prior one on failure."""
    if not settings.save_client:
        return []
    root = client_root(data_dir, settings)
    prepared: list[tuple[Path, dict[str, bytes], dict[str, Any]]] = []
    for capture in captures:
        directory = _channel_dir(root, capture.surface.channel)
        files, manifest = _channel_files(capture, settings)
        if capture.asset_mode == "complete" and not capture.complete:
            failed = manifest["failed"]
            detail = ", ".join(str(item["path"]) for item in failed[:5])
            raise IncompleteClientCaptureError(
                f"Incomplete client snapshot for {capture.surface.channel}: "
                f"{len(failed)} of {len(capture.assets)} assets failed ({detail})"
            )
        prepared.append((directory, files, manifest))
    changed: list[Path] = []
    for directory, files, _manifest in prepared:
        directory.mkdir(parents=True, exist_ok=True)
        # Publish payload files first, then the manifest that certifies them.
        ordered = sorted(name for name in files if name != _MANIFEST_NAME)
        for name in ordered:
            path = directory / name
            if _write_if_changed(path, files[name]):
                logger.info("Updated %s", path)
                changed.append(path)
        manifest_path = directory / _MANIFEST_NAME
        if _write_if_changed(manifest_path, files[_MANIFEST_NAME]):
            logger.info("Updated %s", manifest_path)
            changed.append(manifest_path)
        for existing in sorted(directory.iterdir()):
            if existing.is_file() and existing.name not in files:
                existing.unlink()
                logger.info("Removed %s", existing)
                changed.append(existing)
    return changed
