"""Build a public review site from CI images without publishing PR-supplied HTML."""

from __future__ import annotations

import argparse
import io
import json
import re
import stat
import struct
import subprocess
import zlib
from collections.abc import Iterator
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from html import escape
from pathlib import Path, PurePosixPath
from urllib.parse import urlsplit
from zipfile import BadZipFile, ZipFile

# The publication workflow invokes this file directly; pytest imports it as a module.
if __package__:
    from scripts.ui.gallery import gallery_content, page_html
else:
    from gallery import gallery_content, page_html

REPOSITORY = "Hasan-Smajlovic/Pogled-Assist"
COMMENT_MARKER = "<!-- pogled-assist-ui-gallery -->"
STATUS_START = "<!-- pogled-assist-ui-gallery-status -->"
STATUS_END = "<!-- /pogled-assist-ui-gallery-status -->"
RESOLUTIONS = ("1280x720",)
PREVIEWS = (
    ("speech.png", "Speech"),
    ("settings-general.png", "Settings"),
    ("hotbar.png", "Hotbar"),
    ("speech-arabic.png", "Arabic Speech"),
    ("keyboard-letters.png", "Keyboard"),
    ("quick-actions-menu.png", "Quick actions"),
)
# Keep the PR comment short; the before/after page lists every change.
MAX_COMMENT_CHANGES = 10
MAX_ARCHIVE_BYTES = 64 * 1024 * 1024
MAX_IMAGE_BYTES = 4 * 1024 * 1024
MAX_GALLERY_BYTES = 128 * 1024 * 1024
MAX_SITE_BYTES = 512 * 1024 * 1024
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
# CI records the target-branch commit that a pull request's screenshots include.
BASE_COMMIT_FILE = "base-commit.txt"
# Preserve color and pixel data without publishing embedded text.
PNG_RENDERING_CHUNKS = frozenset(
    (b"IHDR", b"PLTE", b"tRNS", b"gAMA", b"cHRM", b"sRGB", b"iCCP", b"IDAT", b"IEND")
)


def prepare_site(api, output_dir: Path, base_url: str) -> list[dict]:
    """Rebuild all open PR galleries so one deployment cannot erase another PR."""
    base_url = _pages_url(base_url)
    source = GallerySource(api)
    comments = []
    cards = []
    site_bytes = 0
    _prepare_directory(output_dir)
    for pull in source.pulls:
        gallery = source.find(pull)
        if gallery is not None:
            gallery = source.with_changes(gallery)
        comments.append(_comment_payload(pull, gallery, base_url))
        if gallery is None:
            continue
        site_bytes += gallery.size
        if site_bytes > MAX_SITE_BYTES:
            raise ValueError("The UI gallery site exceeds its 512 MiB size limit.")
        _write_gallery(output_dir / gallery.path, gallery)
        cards.append(gallery.card())
    content = "\n".join(cards) or "<p>No open pull requests have an available UI gallery.</p>"
    _write_page(output_dir / "index.html", "Pogled Assist UI galleries", content)
    return comments


def update_comments(api, galleries: list[dict], publication_run_id: int | None = None) -> None:
    """Publish only matching PR heads, with freshly read CI status after deployment."""
    workflow_id = api.get("actions/workflows/ci.yml")["id"]
    for gallery in galleries:
        pull = api.get(f"pulls/{gallery['number']}")
        if pull["state"] != "open" or pull["head"]["sha"] != gallery["head_sha"]:
            continue
        run = _latest_ci(api, pull, workflow_id)
        header = _status_header(pull, run, "published", publication_run_id, gallery.get("run"))
        payload = {**gallery, "body": _with_status(gallery["body"], header)}
        _write_comment(api, pull, payload)


def update_status(
    api,
    publication: str,
    publication_run_id: int,
    ci_run_id: int | None = None,
    ci_attempt: int | None = None,
) -> None:
    """Preserve previews and report publication failures even before the first gallery."""
    workflow_id = api.get("actions/workflows/ci.yml")["id"]
    for pull in api.items("pulls?state=open&per_page=100"):
        if not _gallery_pull(pull):
            continue
        run = _latest_ci(api, pull, workflow_id)
        if not _requested_run(run, ci_run_id, ci_attempt):
            continue
        comments = api.items(f"issues/{pull['number']}/comments?per_page=100")
        existing = next((comment for comment in comments if _is_gallery_comment(comment)), None)
        if existing is None and publication != "failed":
            continue
        body = existing["body"] if existing else "No UI gallery has been published yet."
        if _publication_already_finished(publication, run, body):
            continue
        header = _status_header(pull, run, publication, publication_run_id)
        payload = {
            "number": pull["number"],
            "body": _with_status(body, header),
            "create": publication == "failed",
        }
        _write_comment(api, pull, payload, existing)


def _gallery_pull(pull):
    return pull["base"]["ref"] in ("development", "master") and bool(pull["head"]["repo"])


def _requested_run(run, run_id, attempt):
    if run_id is None:
        return True
    return run is not None and run["id"] == run_id and run["run_attempt"] == attempt


def _publication_already_finished(publication, run, body):
    if publication != "preparing":
        return False
    if not run or run["status"] != "completed":
        return False
    return any(_publication_marker(run, phase) in body for phase in ("published", "failed"))


def _latest_ci(api, pull: dict, workflow_id: int) -> dict | None:
    runs = api.items(
        f"actions/workflows/{workflow_id}/runs?event=pull_request&head_sha={pull['head']['sha']}"
        "&per_page=100",
        "workflow_runs",
    )
    matching = [
        run
        for run in runs
        if run["workflow_id"] == workflow_id
        and run["event"] == "pull_request"
        and _matches_head(run, pull, pull["head"]["sha"])
        and _matches_association(run.get("pull_requests") or [], pull)
    ]
    return max(
        matching,
        key=lambda run: (run.get("run_started_at") or run.get("created_at") or "", run["id"]),
        default=None,
    )


def _write_comment(api, pull: dict, payload: dict, existing: dict | None = None) -> None:
    if existing is None:
        comments = api.items(f"issues/{pull['number']}/comments?per_page=100")
        existing = next((comment for comment in comments if _is_gallery_comment(comment)), None)
    current = api.get(f"pulls/{pull['number']}")
    if current["state"] != "open" or current["head"]["sha"] != pull["head"]["sha"]:
        return
    if existing:
        previous = re.sub(r"^Last updated:.*$", "", existing["body"], flags=re.MULTILINE)
        updated = re.sub(r"^Last updated:.*$", "", payload["body"], flags=re.MULTILINE)
        if previous == updated:
            return
    _update_comment(api, payload, existing)


def _publication_marker(run: dict | None, phase: str) -> str:
    key = f"{run['id']}:{run['run_attempt']}:{run['head_sha']}" if run else "none"
    return f"<!-- pogled-assist-ui-gallery-state: {phase}:{key} -->"


def _status_header(
    pull: dict,
    run: dict | None,
    publication: str,
    publication_run_id: int | None,
    rendered: dict | None = None,
) -> str:
    sha = pull["head"]["sha"]
    updated = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    lines = [
        STATUS_START,
        _publication_marker(run, publication),
        f"Last updated: **{updated}**",
        f"Latest PR commit: [`{sha[:7]}`](https://github.com/{REPOSITORY}/commit/{sha})",
        "",
    ]
    lines.append(_publication_status(publication, run, rendered))
    if run:
        state = run["conclusion"] or run["status"]
        lines.append(
            f"Latest CI: **{state}** · [CI run](https://github.com/{REPOSITORY}/actions/runs/{run['id']})"
        )
    if publication_run_id is not None:
        lines.append(
            f"[Gallery workflow](https://github.com/{REPOSITORY}/actions/runs/{publication_run_id})"
        )
    return "\n".join([*lines, STATUS_END])


def _publication_status(publication, run, rendered):
    if publication == "failed":
        return "**Gallery publication failed.** Existing previews have not been refreshed."
    elif run is None:
        return "**Waiting for CI for the latest commit.** Existing previews may be older."
    elif run["status"] != "completed":
        return "**New gallery is being prepared.** Existing previews are from an earlier CI run."
    elif publication == "preparing":
        return "**Waiting for gallery publication.** Existing previews have not been refreshed."
    elif _same_rendered_run(rendered, run):
        return "**Gallery matches the latest PR commit and CI run.**"
    else:
        return "**No gallery for the latest CI run.** Existing previews may be older."


def _same_rendered_run(rendered, run):
    if not rendered:
        return False
    return all(rendered[key] == run[key] for key in ("head_sha", "id", "run_attempt"))


def _with_status(body: str, header: str) -> str:
    body = re.sub(f"{STATUS_START}.*?{STATUS_END}\\n*", "", body, flags=re.DOTALL)
    content = body.removeprefix(COMMENT_MARKER).lstrip().removeprefix("### UI previews").lstrip()
    return f"{COMMENT_MARKER}\n### UI previews\n\n{header}\n\n{content}"


def read_images(archive: bytes) -> dict[str, bytes]:
    """Read bounded PNG files; never extract or reuse HTML from a PR artifact."""
    if len(archive) > MAX_ARCHIVE_BYTES:
        raise ValueError("The UI archive is too large.")
    images = {}
    with ZipFile(io.BytesIO(archive)) as zipped:
        entries = zipped.infolist()
        _check_archive_size(entries)
        for entry in entries:
            path = _image_path(entry, images)
            if path is None:
                continue
            images[path] = _safe_png(zipped.read(entry))
    if not images:
        raise ValueError("The UI archive contains no images.")
    return images


def read_base_commit(archive: bytes) -> str | None:
    """Return the target commit CI merged the PR into, if the artifact records one."""
    with ZipFile(io.BytesIO(archive)) as zipped:
        for entry in zipped.infolist():
            if entry.orig_filename == BASE_COMMIT_FILE and entry.file_size <= 64:
                sha = zipped.read(entry).decode("ascii", "replace").strip()
                return sha if re.fullmatch(r"[0-9a-f]{40}", sha) else None
    return None


@dataclass(frozen=True)
class Baseline:
    """Screenshots of the target-branch commit that CI merged the PR into."""

    run: dict
    artifact: dict
    images: dict[str, bytes]


@dataclass(frozen=True)
class Changes:
    changed: tuple[str, ...]
    added: tuple[str, ...]
    removed: tuple[str, ...]

    def __bool__(self) -> bool:
        return bool(self.changed or self.added or self.removed)


def compare_images(
    before: dict[str, bytes], after: dict[str, bytes], *, complete: bool = True
) -> Changes:
    """Compare decoded pixel data, so PNG compression or metadata alone is not a change."""
    changed = tuple(
        path
        for path in sorted(after)
        if path in before and _pixels(before[path]) != _pixels(after[path])
    )
    added = tuple(sorted(after.keys() - before.keys()))
    # A failed render can omit screens that still exist, so only a complete run reports removals.
    removed = tuple(sorted(before.keys() - after.keys())) if complete else ()
    return Changes(changed, added, removed)


@dataclass(frozen=True)
class Gallery:
    pull: dict
    run: dict
    artifact: dict
    images: dict[str, bytes]
    base_commit: str | None = None
    baseline: Baseline | None = None
    changes: Changes | None = None

    @property
    def path(self) -> str:
        return f"pr-{self.pull['number']}/artifact-{self.artifact['id']}"

    @property
    def before_images(self) -> dict[str, bytes]:
        if self.baseline is None or self.changes is None:
            return {}
        paths = (*self.changes.changed, *self.changes.removed)
        return {path: self.baseline.images[path] for path in paths}

    @property
    def size(self) -> int:
        images = (*self.images.values(), *self.before_images.values())
        return sum(len(content) for content in images)

    def card(self) -> str:
        return (
            f'<article><h2><a href="{self.path}/">PR #{self.pull["number"]}: '
            f"{escape(self.pull['title'])}</a></h2>"
            f"<p>Commit <code>{self.run['head_sha'][:7]}</code> · "
            f"{len(self.images)} images · CI: {escape(self.run['conclusion'] or 'unknown')}</p>"
            "</article>"
        )


class GallerySource:
    """Select retained CI artifacts that still belong to each open PR."""

    def __init__(self, api):
        self.api = api
        self.repository_id = api.get("")["id"]
        self.workflow_id = api.get("actions/workflows/ci.yml")["id"]
        self.pulls = [
            pull
            for pull in api.items("pulls?state=open&per_page=100")
            if pull["base"]["ref"] in ("development", "master") and pull["head"]["repo"]
        ]
        self.artifacts = api.items("actions/artifacts?name=ui-gallery&per_page=100", "artifacts")
        self.runs: dict[int, dict] = {}
        self.commits: dict[int, set[str]] = {}

    def find(self, pull: dict) -> Gallery | None:
        candidates = sorted(
            self.artifacts,
            key=lambda artifact: (
                (artifact.get("workflow_run") or {}).get("head_sha") == pull["head"]["sha"],
                artifact["id"],
            ),
            reverse=True,
        )
        for artifact in candidates:
            run = self._matching_run(artifact, pull)
            if run is None:
                continue
            if not self._has_commit(pull, run["head_sha"]):
                continue
            archive = self._read_archive(artifact)
            if archive is not None:
                return Gallery(pull, run, artifact, *archive)
        return None

    def with_changes(self, gallery: Gallery) -> Gallery:
        baseline = self.baseline(gallery)
        if baseline is None:
            return gallery
        complete = gallery.run["conclusion"] == "success"
        try:
            changes = compare_images(baseline.images, gallery.images, complete=complete)
        except (ValueError, zlib.error) as error:
            print(f"Skipped the comparison for PR #{gallery.pull['number']}: {error}")
            return gallery
        return replace(gallery, baseline=baseline, changes=changes)

    def baseline(self, gallery: Gallery) -> Baseline | None:
        """Find screenshots of the target commit that the PR's screenshots include."""
        branch = gallery.pull["base"]["ref"]
        commit = gallery.base_commit
        if commit is None:
            return None
        candidates = [
            artifact
            for artifact in self.artifacts
            if _matches_baseline_artifact(artifact, branch, self.repository_id)
            and artifact["workflow_run"]["head_sha"] == commit
        ]
        for artifact in sorted(candidates, key=lambda item: item["id"], reverse=True):
            run = self._run(artifact["workflow_run"]["id"])
            if not _is_baseline_run(run, branch, commit, self.workflow_id, self.repository_id):
                continue
            if artifact.get("created_at", "") < run.get("run_started_at", ""):
                continue
            archive = self._read_archive(artifact)
            if archive is not None:
                return Baseline(run, artifact, archive[0])
        return None

    def _run(self, run_id: int) -> dict:
        if run_id not in self.runs:
            self.runs[run_id] = self.api.get(f"actions/runs/{run_id}")
        return self.runs[run_id]

    def _matching_run(self, artifact: dict, pull: dict) -> dict | None:
        if not _matches_artifact(artifact, pull, self.repository_id):
            return None
        source = artifact["workflow_run"]
        run = self._run(source["id"])
        if not _matches_pull(run, pull, self.workflow_id, source["head_sha"]):
            return None
        # A rerun must not reuse an image uploaded before its current attempt started.
        if artifact.get("created_at", "") < run.get("run_started_at", ""):
            return None
        return run

    def _has_commit(self, pull: dict, sha: str) -> bool:
        if sha == pull["head"]["sha"]:
            return True
        number = pull["number"]
        if number not in self.commits:
            self.commits[number] = {
                commit["sha"] for commit in self.api.items(f"pulls/{number}/commits")
            }
        return sha in self.commits[number]

    def _read_archive(self, artifact: dict) -> tuple[dict[str, bytes], str | None] | None:
        try:
            archive = self.api.download(artifact["id"])
            return read_images(archive), read_base_commit(archive)
        except (BadZipFile, ValueError, OSError, RuntimeError, zlib.error) as error:
            print(f"Skipped UI artifact {artifact['id']}: {error}")
            return None


def _pages_url(base_url: str) -> str:
    parsed = urlsplit(base_url)
    _check_pages_origin(parsed)
    if parsed.query or parsed.fragment:
        raise ValueError("The Pages base URL must be an HTTPS site URL.")
    return base_url.rstrip("/")


def _check_pages_origin(parsed) -> None:
    if parsed.scheme != "https" or not parsed.hostname:
        raise ValueError("The Pages base URL must be an HTTPS site URL.")
    if parsed.username or parsed.password:
        raise ValueError("The Pages base URL must be an HTTPS site URL.")


def _prepare_directory(directory: Path) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    if any(directory.iterdir()):
        raise ValueError("The site output directory must be empty.")


def _matches_artifact(artifact: dict, pull: dict, repository_id: int) -> bool:
    if artifact["name"] != "ui-gallery" or artifact["expired"]:
        return False
    if artifact["size_in_bytes"] > MAX_ARCHIVE_BYTES:
        return False
    source = artifact.get("workflow_run") or {}
    if source.get("repository_id") != repository_id:
        return False
    return (
        source.get("head_repository_id") == pull["head"]["repo"]["id"]
        and source.get("head_branch") == pull["head"]["ref"]
    )


def _matches_baseline_artifact(artifact: dict, branch: str, repository_id: int) -> bool:
    if artifact["name"] != "ui-gallery" or artifact["expired"]:
        return False
    if artifact["size_in_bytes"] > MAX_ARCHIVE_BYTES:
        return False
    source = artifact.get("workflow_run") or {}
    return (
        source.get("repository_id") == repository_id
        and source.get("head_repository_id") == repository_id
        and source.get("head_branch") == branch
    )


def _is_baseline_run(
    run: dict, branch: str, sha: str, workflow_id: int, repository_id: int
) -> bool:
    """Only a successful push to the target branch renders a complete, trusted baseline."""
    if run["workflow_id"] != workflow_id or run["event"] != "push":
        return False
    if run["status"] != "completed" or run["conclusion"] != "success":
        return False
    if (run.get("head_repository") or {}).get("id") != repository_id:
        return False
    return run["head_branch"] == branch and run["head_sha"] == sha


def _matches_pull(run: dict, pull: dict, workflow_id: int, head_sha: str) -> bool:
    if not _is_completed_ci_run(run, workflow_id):
        return False
    if not _matches_head(run, pull, head_sha):
        return False
    return _matches_association(run.get("pull_requests") or [], pull)


def _is_completed_ci_run(run: dict, workflow_id: int) -> bool:
    if run["workflow_id"] != workflow_id:
        return False
    return run["event"] == "pull_request" and run["status"] == "completed"


def _matches_head(run: dict, pull: dict, head_sha: str) -> bool:
    if (run.get("head_repository") or {}).get("id") != pull["head"]["repo"]["id"]:
        return False
    if run["head_branch"] != pull["head"]["ref"]:
        return False
    return run["head_sha"] == head_sha and re.fullmatch(r"[0-9a-f]{40}", head_sha) is not None


def _matches_association(associations: list[dict], pull: dict) -> bool:
    # Fork runs can omit PR associations; their repository, branch and commit still must match.
    if not associations:
        return True
    return any(
        item["number"] == pull["number"] and item["base"]["ref"] == pull["base"]["ref"]
        for item in associations
    )


def _comment_payload(pull: dict, gallery: Gallery | None, base_url: str) -> dict:
    body = (
        f"{COMMENT_MARKER}\nNo UI gallery is available for this PR. "
        "Its CI artifact may have expired, or rendering has not completed. "
        "Run CI again to generate new previews."
    )
    if gallery is not None:
        body = _comment(base_url, gallery)
    return {
        "number": pull["number"],
        "head_sha": pull["head"]["sha"],
        "body": body,
        "create": gallery is not None,
        "run": (
            {key: gallery.run[key] for key in ("head_sha", "id", "run_attempt")}
            if gallery is not None
            else None
        ),
    }


def _is_gallery_comment(comment: dict) -> bool:
    user = comment.get("user") or {}
    body = comment["body"] or ""
    return user.get("login") == "github-actions[bot]" and body.startswith(COMMENT_MARKER)


def _update_comment(api, gallery: dict, existing: dict | None) -> None:
    if existing is None:
        if gallery["create"]:
            api.write("POST", f"issues/{gallery['number']}/comments", {"body": gallery["body"]})
        return
    if existing["body"] != gallery["body"]:
        api.write("PATCH", f"issues/comments/{existing['id']}", {"body": gallery["body"]})


def _check_archive_size(entries: list) -> None:
    if len(entries) > 256 or sum(entry.file_size for entry in entries) > MAX_GALLERY_BYTES:
        raise ValueError("The expanded UI archive is too large.")


def _archive_path(entry) -> PurePosixPath:
    # ZipInfo.filename rewrites Windows separators; check the original ZIP name.
    path = PurePosixPath(entry.orig_filename)
    if path.is_absolute() or ".." in path.parts:
        raise ValueError("The UI archive contains an unsafe path or file type.")
    mode = stat.S_IFMT(entry.external_attr >> 16)
    if "\\" in entry.orig_filename or mode not in (0, stat.S_IFREG, stat.S_IFDIR):
        raise ValueError("The UI archive contains an unsafe path or file type.")
    return path


def _image_path(entry, images: dict[str, bytes]) -> str | None:
    path = _archive_path(entry)
    if entry.is_dir() or path.suffix != ".png":
        return None
    _check_image_name(path)
    # Older CI archives contain both sizes; retain their 720p gallery during rollout.
    if path.parts[0] not in RESOLUTIONS:
        return None
    if entry.file_size > MAX_IMAGE_BYTES or path.as_posix() in images:
        raise ValueError("The UI archive contains an unexpected image.")
    return path.as_posix()


def _check_image_name(path: PurePosixPath) -> None:
    if len(path.parts) != 2:
        raise ValueError("The UI archive contains an unexpected image.")
    if path.parts[0] not in (*RESOLUTIONS, "1440x900"):
        raise ValueError("The UI archive contains an unexpected image.")
    if not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*\.png", path.name):
        raise ValueError("The UI archive contains an unexpected image.")


@dataclass(frozen=True)
class PngChunk:
    raw: bytes
    end: int

    @property
    def kind(self) -> bytes:
        return self.raw[4:8]

    @property
    def data(self) -> bytes:
        return self.raw[8:-4]


def _safe_png(content: bytes) -> bytes:
    if not content.startswith(PNG_SIGNATURE) or len(content) > MAX_IMAGE_BYTES:
        raise ValueError("An image is not a bounded PNG file.")
    chunks = _png_chunks(content)
    header = _read_png_header(chunks)
    output = bytearray(PNG_SIGNATURE + header.raw)
    has_data = False
    for chunk in chunks:
        output.extend(_rendering_chunk(chunk))
        has_data = has_data or chunk.kind == b"IDAT"
        if chunk.kind == b"IEND":
            _check_png_end(chunk, len(content), has_data)
            return bytes(output)
    raise ValueError("A PNG image is incomplete or has trailing content.")


def _pixels(content: bytes) -> tuple[bytes, ...]:
    """Return the decoded image stream of an already checked PNG."""
    chunks = list(_png_chunks(content))
    width, height = struct.unpack_from(">II", chunks[0].data)
    # Eight bytes per pixel (16-bit RGBA) plus one filter byte per row bounds the stream.
    limit = height * (1 + width * 8)
    decoder = zlib.decompressobj()
    stream = decoder.decompress(b"".join(c.data for c in chunks if c.kind == b"IDAT"), limit + 1)
    if len(stream) > limit:
        raise ValueError("A PNG image has more pixel data than its size allows.")
    shape = tuple(c.raw for c in chunks if c.kind in (b"IHDR", b"PLTE", b"tRNS"))
    return (*shape, stream)


def _rendering_chunk(chunk: PngChunk) -> bytes:
    if chunk.kind == b"IHDR":
        raise ValueError("A PNG image has a duplicate header.")
    return chunk.raw if chunk.kind in PNG_RENDERING_CHUNKS else b""


def _png_chunks(content: bytes) -> Iterator[PngChunk]:
    offset = len(PNG_SIGNATURE)
    while offset + 12 <= len(content):
        length = struct.unpack_from(">I", content, offset)[0]
        end = offset + length + 12
        if end > len(content):
            return
        yield _read_png_chunk(content[offset:end], end)
        offset = end


def _read_png_chunk(raw: bytes, end: int) -> PngChunk:
    chunk = PngChunk(raw, end)
    checksum = struct.unpack_from(">I", raw, len(raw) - 4)[0]
    if zlib.crc32(chunk.kind + chunk.data) != checksum:
        raise ValueError("A PNG chunk has an invalid checksum.")
    return chunk


def _read_png_header(chunks: Iterator[PngChunk]) -> PngChunk:
    header = next(chunks, None)
    if header is None:
        raise ValueError("A PNG image is incomplete or has trailing content.")
    if header.kind != b"IHDR" or len(header.data) != 13:
        raise ValueError("A PNG image has no valid header.")
    width, height = struct.unpack_from(">II", header.data)
    _check_png_dimensions(width, height)
    return header


def _check_png_dimensions(width: int, height: int) -> None:
    if not (0 < width <= 4096 and 0 < height <= 4096):
        raise ValueError("A PNG image has unexpected dimensions.")


def _check_png_end(chunk: PngChunk, content_size: int, has_data: bool) -> None:
    if chunk.data or chunk.end != content_size:
        raise ValueError("A PNG image is incomplete or has trailing content.")
    if not has_data:
        raise ValueError("A PNG image is incomplete or has trailing content.")


def _write_gallery(directory: Path, gallery: Gallery) -> None:
    pull, run, images = gallery.pull, gallery.run, gallery.images
    links = []
    for resolution in RESOLUTIONS:
        selected = [path for path in sorted(images) if path.startswith(f"{resolution}/")]
        if not selected:
            continue
        target = directory / resolution
        target.mkdir(parents=True, exist_ok=True)
        titles = {}
        for path in selected:
            name = PurePosixPath(path).name
            (target / name).write_bytes(images[path])
            titles[name.removesuffix(".png")] = _title(path)
        _write_page(
            target / "index.html",
            f"PR #{pull['number']} · {resolution}",
            '<p><a href="../">Back to resolutions</a></p>' + gallery_content(titles),
        )
        links.append(f'<li><a href="{resolution}/">{resolution}: {len(selected)} images</a></li>')
    if gallery.baseline is not None and gallery.changes is not None:
        _write_changes(directory, gallery, gallery.baseline.run, gallery.changes)
        links.insert(0, f'<li><a href="changes.html">{_change_summary(gallery.changes)}</a></li>')
    _write_page(
        directory / "index.html",
        f"PR #{pull['number']}: {pull['title']}",
        f"<p>Rendered commit <code>{run['head_sha']}</code>.</p>"
        '<p><a href="../../">All PR galleries</a></p><ul>' + "".join(links) + "</ul>",
    )


def _write_changes(directory: Path, gallery: Gallery, run: dict, changes: Changes) -> None:
    """Publish before images next to the PR images and pair them on one page."""
    for path, content in gallery.before_images.items():
        target = directory / "before" / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
    sections = [
        _change_section(path, "Changed", before=f"before/{path}", after=path)
        for path in changes.changed
    ]
    sections += [_change_section(path, "New", after=path) for path in changes.added]
    sections += [
        _change_section(path, "Removed", before=f"before/{path}") for path in changes.removed
    ]
    content = (
        f"<p>{escape(_change_summary(changes))}. Before: <code>{escape(run['head_branch'])}</code> "
        f"at <code>{run['head_sha'][:7]}</code>, the commit CI merged this PR into. "
        f"After: <code>{gallery.run['head_sha'][:7]}</code>.</p>"
        '<p><a href="./">Back to the PR gallery</a></p>' + "".join(sections)
    )
    _write_page(
        directory / "changes.html", f"PR #{gallery.pull['number']}: changed screens", content
    )


def _change_section(path: str, state: str, *, before: str = "", after: str = "") -> str:
    title = escape(_title(path))

    def image(label: str, source: str) -> str:
        if not source:
            return f"<article><h3>{label}</h3><p>Not present.</p></article>"
        source = escape(source, quote=True)
        return (
            f'<article><h3>{label}</h3><a href="{source}" target="_blank" rel="noopener">'
            f'<img loading="lazy" src="{source}" alt="{title}, {label.lower()}"></a></article>'
        )

    return (
        f'<section><h2>{title} <small>{state}</small></h2><div class="shots pair">'
        f"{image('Before', before)}{image('After', after)}</div></section>"
    )


def _change_summary(changes: Changes) -> str:
    if not changes:
        return "No screen changed"
    counts = (
        (len(changes.changed), "changed"),
        (len(changes.added), "new"),
        (len(changes.removed), "removed"),
    )
    return "Screens: " + ", ".join(f"{count} {label}" for count, label in counts if count)


def _title(path: str) -> str:
    return PurePosixPath(path).name.removesuffix(".png").replace("-", " ").capitalize()


def _write_page(path: Path, title: str, content: str) -> None:
    path.write_text(page_html(title, content), encoding="utf-8")


def _comment(base_url: str, gallery: Gallery) -> str:
    pull, run, artifact = gallery.pull, gallery.run, gallery.artifact
    url = f"{base_url}/{gallery.path}"
    run_url = f"https://github.com/{REPOSITORY}/actions/runs/{run['id']}"
    lines = [
        COMMENT_MARKER,
        "### UI previews",
        "",
        f"Rendered commit: `{run['head_sha'][:7]}` · CI: **{run['conclusion'] or 'unknown'}**",
        "",
        f"[Open the full gallery]({url}/) · "
        f"[Download all images]({run_url}/artifacts/{artifact['id']}) · [CI run]({run_url})",
        "",
        "Generated with synthetic data, without Tobii hardware or real Windows input.",
    ]
    if run["head_sha"] != pull["head"]["sha"]:
        lines.extend(["", "These previews are from an earlier commit in this PR."])
    lines.extend(["", "Resolutions: " + " · ".join(_resolution_links(url, gallery.images))])
    if gallery.baseline is None or gallery.changes is None:
        lines.extend(["", _no_baseline_text(pull)])
        lines.extend(_preview_section(url, gallery.images))
    else:
        lines.extend(_changes_section(url, gallery, gallery.baseline.run, gallery.changes))
    return "\n".join(lines)


def _no_baseline_text(pull: dict) -> str:
    return (
        f"No `{pull['base']['ref']}` screenshots are available for the commit CI merged "
        "this PR into, so changed screens cannot be shown. "
        "The main screenshots are shown instead."
    )


def _changes_section(url: str, gallery: Gallery, run: dict, changes: Changes) -> list[str]:
    base = f"`{run['head_branch']}` at `{run['head_sha'][:7]}`"
    if not changes:
        return ["", f"**No screen changed** compared with {base}."]
    lines = [
        "",
        f"**{_change_summary(changes)}** compared with {base} · "
        f"[Before and after]({url}/changes.html)",
    ]
    rows = [
        *(
            f"| {_title(path)} | ![{_title(path)} before]({url}/before/{path}) | "
            f"![{_title(path)} after]({url}/{path}) |"
            for path in changes.changed
        ),
        *(
            f"| {_title(path)} (new) | — | ![{_title(path)} after]({url}/{path}) |"
            for path in changes.added
        ),
    ]
    if rows:
        lines.extend(
            ["", "| Screen | Before | After |", "| --- | --- | --- |", *rows[:MAX_COMMENT_CHANGES]]
        )
    if len(rows) > MAX_COMMENT_CHANGES:
        lines.extend(
            [
                "",
                f"{len(rows) - MAX_COMMENT_CHANGES} more on the [before and after page]({url}/changes.html).",
            ]
        )
    if changes.removed:
        lines.extend(["", "Removed: " + ", ".join(f"`{_title(path)}`" for path in changes.removed)])
    if gallery.run["conclusion"] != "success":
        lines.extend(
            ["", "CI did not pass, so screens it did not render are not listed as removed."]
        )
    return lines


def _resolution_links(url: str, images: dict[str, bytes]) -> list[str]:
    return [
        f"[{resolution}]({url}/{resolution}/)"
        for resolution in RESOLUTIONS
        if any(path.startswith(f"{resolution}/") for path in images)
    ]


def _preview_section(url: str, images: dict[str, bytes]) -> list[str]:
    previews = []
    for name, title in PREVIEWS:
        image = next(
            (f"{size}/{name}" for size in reversed(RESOLUTIONS) if f"{size}/{name}" in images),
            None,
        )
        if image:
            previews.append(f"**{title}**\n\n![{title}]({url}/{image})")
    if not previews:
        return []
    return [
        "",
        "<details>",
        "<summary>View main UI screenshots</summary>",
        "",
        "\n\n".join(previews),
        "",
        "</details>",
    ]


class GitHub:
    """Use the runner's GitHub CLI with each job's scoped token."""

    def get(self, path: str) -> dict:
        return json.loads(self._request(path))

    def items(self, path: str, key: str | None = None) -> list:
        pages = json.loads(self._request(path, "--paginate", "--slurp"))
        return [item for page in pages for item in (page[key] if key else page)]

    def download(self, artifact_id: int) -> bytes:
        return self._request(f"actions/artifacts/{artifact_id}/zip")

    def write(self, method: str, path: str, body: dict) -> None:
        self._request(path, "--method", method, "--input", "-", body=body)

    def _request(self, path: str, *options: str, body: dict | None = None) -> bytes:
        endpoint = f"repos/{REPOSITORY}" + (f"/{path}" if path else "")
        return subprocess.run(
            ["gh", "api", endpoint, *options],
            check=True,
            input=json.dumps(body).encode("utf-8") if body is not None else None,
            stdout=subprocess.PIPE,
            timeout=120,
        ).stdout


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    build = commands.add_parser("build", help="Prepare the Pages site with a read-only token.")
    build.add_argument("--output", type=Path, required=True)
    build.add_argument("--comments", type=Path, required=True)
    build.add_argument("--base-url", required=True)
    comment = commands.add_parser("comment", help="Update gallery comments after deployment.")
    comment.add_argument("--comments", type=Path, required=True)
    comment.add_argument("--publication-run-id", type=int)
    status = commands.add_parser(
        "status", help="Refresh an existing comment without publishing images."
    )
    status.add_argument("--publication", choices=("preparing", "failed"), required=True)
    status.add_argument("--publication-run-id", type=int, required=True)
    status.add_argument("--ci-run-id", type=int)
    status.add_argument("--ci-attempt", type=int)
    arguments = parser.parse_args()
    if arguments.command == "status" and (arguments.ci_run_id is None) != (
        arguments.ci_attempt is None
    ):
        parser.error("--ci-run-id and --ci-attempt must be provided together")
    if arguments.command == "build":
        comments = prepare_site(GitHub(), arguments.output, arguments.base_url)
        arguments.comments.parent.mkdir(parents=True, exist_ok=True)
        arguments.comments.write_text(json.dumps(comments), encoding="utf-8")
    elif arguments.command == "comment":
        update_comments(
            GitHub(),
            json.loads(arguments.comments.read_text(encoding="utf-8")),
            arguments.publication_run_id,
        )
    else:
        update_status(
            GitHub(),
            arguments.publication,
            arguments.publication_run_id,
            arguments.ci_run_id,
            arguments.ci_attempt,
        )


if __name__ == "__main__":
    main()
