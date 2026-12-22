"""One local ZIP of every managed log file, run only by the serial background file worker."""

from __future__ import annotations

import hashlib
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

from .build_info import build_identity
from .diagnostic_recording import RecordingStore
from .log_reservations import release_path, reserve_path
from .log_storage import managed_items
from .recording_metadata import json_bytes

CHUNK_BYTES = 256 * 1024
ARCHIVE_ROOT = "logs"


class NoLogsError(ValueError):
    """No managed log file exists yet, so there is nothing to export."""


def default_filename(now: datetime | None = None) -> str:
    return f"pogled-logovi-{(now or datetime.now().astimezone()).strftime('%Y%m%d-%H%M%S')}.zip"


def export_logs_to_folder(store: RecordingStore, folders: tuple[Path, ...], filename: str) -> Path:
    """Export into the first existing candidate folder and return the written ZIP path."""
    folder = next((path for path in folders if path.is_dir()), None)
    if folder is None:
        raise OSError("No export folder is available")
    destination = folder / filename
    export_logs(store, destination)
    return destination


def export_logs(store: RecordingStore, destination: Path) -> dict:
    """Write every managed log under ``logs/`` with a manifest; return the manifest.

    Ordinary output keeps growing while the app runs, so each file is copied up to
    the size it had when the export started. Sources stay reserved against
    retention until the archive is complete or abandoned.
    """
    root = store.directory.parent
    if root in destination.resolve().parents:
        raise ValueError("Cannot write the export inside the logs folder")
    items = list(managed_items(store.directory))
    reserved = [key for key, *_rest in items if reserve_path(key)]
    try:
        sources = sorted(path for key, paths, *_rest in items if key in reserved for path in paths)
        if not sources:
            raise NoLogsError("No managed logs to export")
        return _write(root, sources, destination)
    finally:
        for key in reserved:
            release_path(key)


def _write(root: Path, sources: list[Path], destination: Path) -> dict:
    files, missing = [], []
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            dir=destination.parent, prefix=".logs-export-", delete=False
        ) as stream:
            temporary = Path(stream.name)
        with ZipFile(temporary, "w", compression=ZIP_DEFLATED) as archive:
            for path in sources:
                name = f"{ARCHIVE_ROOT}/{path.relative_to(root).as_posix()}"
                try:
                    files.append({"path": name, **_copy(path, archive, name)})
                except FileNotFoundError:
                    # Rotation or retention can move a closed file after listing.
                    missing.append(name)
            manifest = {
                "schema_version": 1,
                "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                **build_identity(),
                "files": files,
                "missing_files": missing,
            }
            archive.writestr("manifest.json", json_bytes(manifest))
        with temporary.open("r+b") as stream:
            os.fsync(stream.fileno())
        os.replace(temporary, destination)
        return manifest
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _copy(path: Path, archive: ZipFile, name: str) -> dict:
    digest = hashlib.sha256()
    copied = 0
    with path.open("rb") as source:
        remaining = os.fstat(source.fileno()).st_size
        with archive.open(name, "w", force_zip64=True) as target:
            while remaining > 0:
                chunk = source.read(min(CHUNK_BYTES, remaining))
                if not chunk:
                    break
                target.write(chunk)
                digest.update(chunk)
                copied += len(chunk)
                remaining -= len(chunk)
    return dict(bytes=copied, sha256=digest.hexdigest())
