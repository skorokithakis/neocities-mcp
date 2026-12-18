#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.12"
# dependencies = [
#     "httpx",
#     "mcp>=2",
# ]
# ///

import hashlib
import html
import os
import posixpath
import re
import sys
import threading
from collections.abc import Callable
from contextlib import ExitStack
from datetime import datetime
from email.utils import parsedate_to_datetime
from functools import wraps
from pathlib import Path
from typing import Any, NoReturn
from urllib.parse import quote

import httpx
from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import BaseModel

API_KEY = os.environ.get("NEOCITIES_API_KEY")
if not API_KEY:
    sys.stderr.write("Error: NEOCITIES_API_KEY environment variable is required.\n")
    raise SystemExit(1)

INDEX_PATH = os.environ.get("NEOCITIES_INDEX_PATH") or None
if INDEX_PATH is not None:
    INDEX_PATH = posixpath.normpath(INDEX_PATH).lstrip("/")
    if INDEX_PATH in ("", ".") or INDEX_PATH.startswith(".."):
        sys.stderr.write("Error: NEOCITIES_INDEX_PATH must be a valid site path.\n")
        raise SystemExit(1)
API_BASE_URL = "https://neocities.org/api/"
NAME_PATTERN = re.compile(r"^[a-z0-9-]+$")
MAX_UPLOAD_BYTES = 100_000_000
# Reserve room for multipart headers and boundaries so a batch stays under Neocities' 100 MB request limit.
MULTIPART_OVERHEAD_PER_FILE = 1024

mcp = MCPServer("Neocities")

_client = httpx.Client(
    base_url=API_BASE_URL,
    headers={"Authorization": f"Bearer {API_KEY}"},
    timeout=300.0,
)
# Neocities asks clients not to issue requests in parallel, and multi-step tools like publish_site
# must not interleave with other tool calls.
_tool_lock = threading.Lock()
_sitename: str | None = None


class FileUpload(BaseModel):
    local_path: str
    remote_path: str


def _serialized(function: Callable[..., Any]) -> Callable[..., Any]:
    @wraps(function)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        with _tool_lock:
            return function(*args, **kwargs)

    return wrapper


def _error_text(payload: dict[str, Any]) -> str:
    error_type = payload.get("error_type", "unknown_error")
    message = payload.get("message", "unknown error")
    return f"{error_type}: {message}"


def _raise_api_error(response: httpx.Response) -> NoReturn:
    raise ToolError(f"Neocities API error ({_error_text(response.json())})")


def _check_api_result(response: httpx.Response) -> dict[str, Any]:
    payload = response.json()
    if payload.get("result") != "success":
        raise ToolError(f"Neocities API error ({_error_text(payload)})")
    return payload


def _request(method: str, endpoint: str, **kwargs: Any) -> httpx.Response:
    return _client.request(method, endpoint, **kwargs)


def _api_request(method: str, endpoint: str, **kwargs: Any) -> dict[str, Any]:
    return _check_api_result(_request(method, endpoint, **kwargs))


def _get_sitename() -> str:
    global _sitename
    if _sitename is None:
        payload = _api_request("GET", "info")
        _sitename = payload["info"]["sitename"]
    return _sitename


def _sha1_hex(path: Path) -> str:
    digest = hashlib.sha1()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _raise_walk_error(error: OSError) -> NoReturn:
    raise error


def _collect_local_files(root: Path) -> tuple[dict[str, Path], set[str]]:
    files: dict[str, Path] = {}
    directories: set[str] = set()
    for directory, dirnames, filenames in os.walk(root, onerror=_raise_walk_error):
        base = Path(directory)
        dirnames[:] = sorted(
            name
            for name in dirnames
            if not name.startswith(".") and not (base / name).is_symlink()
        )
        current = base.relative_to(root)
        for dirname in dirnames:
            directories.add((current / dirname).as_posix())
        for filename in sorted(filenames):
            entry_path = base / filename
            if filename.startswith(".") or entry_path.is_symlink() or not entry_path.is_file():
                continue
            relative_path = (current / filename).as_posix()
            files[relative_path] = entry_path
    return files, directories


def _send_upload_batch(batch: list[tuple[str, Path, int]]) -> None:
    with ExitStack() as stack:
        files = []
        for remote_path, local_path, _ in batch:
            handle = stack.enter_context(local_path.open("rb"))
            files.append((remote_path, (local_path.name, handle, "application/octet-stream")))
        _api_request("POST", "upload", files=files)


def _upload_local_files(uploads: list[tuple[str, Path, int]]) -> None:
    for remote_path, _, size in uploads:
        if size + MULTIPART_OVERHEAD_PER_FILE > MAX_UPLOAD_BYTES:
            raise ToolError(
                f"File {remote_path!r} is {size} bytes and cannot fit in a single "
                f"{MAX_UPLOAD_BYTES} byte upload request."
            )
    batch: list[tuple[str, Path, int]] = []
    batch_bytes = 0
    for upload in uploads:
        _, _, size = upload
        projected_bytes = batch_bytes + size + MULTIPART_OVERHEAD_PER_FILE
        if batch and projected_bytes > MAX_UPLOAD_BYTES:
            _send_upload_batch(batch)
            batch = []
            batch_bytes = 0
        batch.append(upload)
        batch_bytes += size + MULTIPART_OVERHEAD_PER_FILE
    if batch:
        _send_upload_batch(batch)


def _render_listing(directories: list[tuple[str, datetime]]) -> str:
    ordered = sorted(directories, key=lambda entry: entry[1], reverse=True)
    items = []
    for path, updated_at in ordered:
        href = "/" + quote(path) + "/"
        updated = updated_at.strftime("%Y-%m-%d")
        items.append(
            f'<li><a href="{html.escape(href)}">{html.escape(path)}</a>'
            f' <time datetime="{updated}">{updated}</time></li>'
        )
    lines = [
        "<!DOCTYPE html>",
        '<html lang="en">',
        "<head>",
        '<meta charset="utf-8">',
        "<title>Directories</title>",
        "</head>",
        "<body>",
        "<h1>Directories</h1>",
        "<ul>",
        *items,
        "</ul>",
        "</body>",
        "</html>",
    ]
    return "\n".join(lines) + "\n"


def _rebuild_listing() -> None:
    if INDEX_PATH is None:
        return
    payload = _api_request("GET", "list")
    records = payload["files"]
    newest_by_top_level: dict[str, datetime] = {}
    top_level_directories: set[str] = set()
    for entry in records:
        if entry["path"] == INDEX_PATH:
            continue
        top_level = entry["path"].split("/", 1)[0]
        updated_at = parsedate_to_datetime(entry["updated_at"])
        if top_level not in newest_by_top_level or updated_at > newest_by_top_level[top_level]:
            newest_by_top_level[top_level] = updated_at
        if entry["is_directory"] and "/" not in entry["path"]:
            top_level_directories.add(entry["path"])
    directories = [(path, newest_by_top_level[path]) for path in sorted(top_level_directories)]
    document = _render_listing(directories).encode("utf-8")
    digest = hashlib.sha1(document).hexdigest()
    listing_entry = next(
        (
            entry
            for entry in records
            if entry["path"] == INDEX_PATH and not entry["is_directory"]
        ),
        None,
    )
    if listing_entry is not None and listing_entry.get("sha1_hash") == digest:
        return
    _api_request(
        "POST",
        "upload",
        files=[(INDEX_PATH, (Path(INDEX_PATH).name, document, "text/html"))],
    )


@mcp.tool()
@_serialized
def publish_site(local_directory: str, name: str, overwrite: bool = False) -> str:
    """Publish a local directory to `<name>/` on Neocities.

    Skips dotfiles and dot-directories, uploads only changed files, and mirrors
    deletions when overwrite is true. If `<name>/` already exists, ask the user
    to confirm the directory belongs to them before retrying with overwrite=true.
    """
    if not NAME_PATTERN.fullmatch(name):
        raise ToolError(f"Invalid name {name!r}: must match ^[a-z0-9-]+$.")
    if INDEX_PATH is not None:
        reserved_name = INDEX_PATH.split("/", 1)[0]
        if name == reserved_name:
            raise ToolError(f"Name {name!r} is reserved for NEOCITIES_INDEX_PATH ({INDEX_PATH}).")
    local_root = Path(local_directory)
    if not local_root.is_dir():
        raise ToolError(f"Local directory does not exist or is not a directory: {local_directory}")

    local_files, local_dirs = _collect_local_files(local_root)
    payload = _api_request("GET", "list")
    records = payload["files"]
    prefix = f"{name}/"
    directory_exists = any(
        (entry["is_directory"] and entry["path"] == name)
        or entry["path"].startswith(prefix)
        for entry in records
    )
    if directory_exists and not overwrite:
        raise ToolError(
            f"Directory '{name}/' already exists on your Neocities site. "
            "Confirm with the user that it is their own directory before retrying "
            "with overwrite=true."
        )

    remote_entries = [
        (entry["path"][len(prefix):], entry["is_directory"])
        for entry in records
        if entry["path"].startswith(prefix)
    ]
    remote_dirs = {relative_path for relative_path, is_directory in remote_entries if is_directory}

    uploads: list[tuple[str, Path, int]] = []
    skipped = 0
    if local_files:
        if directory_exists:
            hashes = {prefix + relative_path: _sha1_hex(path) for relative_path, path in local_files.items()}
            hash_payload = _api_request("POST", "upload_hash", data=hashes)
            remote_hashes = hash_payload["files"]
            for relative_path, path in local_files.items():
                remote_path = prefix + relative_path
                if remote_hashes.get(remote_path) is True:
                    skipped += 1
                else:
                    uploads.append((remote_path, path, path.stat().st_size))
        else:
            for relative_path, path in local_files.items():
                uploads.append((prefix + relative_path, path, path.stat().st_size))

    _upload_local_files(uploads)

    empty_dirs = [
        relative_path
        for relative_path in sorted(local_dirs)
        if relative_path not in remote_dirs
        and not any(
            file_path == relative_path or file_path.startswith(relative_path + "/")
            for file_path in local_files
        )
    ]
    for relative_path in empty_dirs:
        _api_request("POST", "create_directory", data={"path": prefix + relative_path})

    if not local_files and not local_dirs and not directory_exists:
        _api_request("POST", "create_directory", data={"path": name})

    deleted = 0
    if overwrite:
        extra_paths: list[str] = []
        for relative_path, is_directory in remote_entries:
            if is_directory:
                if relative_path not in local_dirs:
                    extra_paths.append(prefix + relative_path)
            elif relative_path not in local_files:
                extra_paths.append(prefix + relative_path)
        deleted = len(extra_paths)
        delete_paths = [
            path
            for path in extra_paths
            if not any(path.startswith(other + "/") for other in extra_paths if other != path)
        ]
        if delete_paths:
            _api_request("POST", "delete", data={"filenames[]": delete_paths})

    _rebuild_listing()

    sitename = _get_sitename()
    uploaded = len(uploads)
    return (
        f"https://{sitename}.neocities.org/{name}/\n"
        f"uploaded: {uploaded}, skipped: {skipped}, deleted: {deleted}"
    )


@mcp.tool()
@_serialized
def upload_files(files: list[FileUpload]) -> str:
    """Upload local files to remote paths, batching under the 100 MB request limit."""
    uploads: list[tuple[str, Path, int]] = []
    for item in files:
        local_path = Path(item.local_path)
        if not local_path.is_file():
            raise ToolError(f"Local file does not exist or is not a file: {item.local_path}")
        uploads.append((item.remote_path, local_path, local_path.stat().st_size))
    _upload_local_files(uploads)
    return f"Uploaded {len(uploads)} file(s)."


@mcp.tool()
@_serialized
def create_directory(path: str) -> str:
    """Create a directory on the Neocities site."""
    payload = _api_request("POST", "create_directory", data={"path": path})
    _rebuild_listing()
    return payload["message"]


@mcp.tool()
@_serialized
def rename(path: str, new_path: str) -> str:
    """Rename or move a file or directory on the Neocities site."""
    payload = _api_request("POST", "rename", data={"path": path, "new_path": new_path})
    _rebuild_listing()
    return payload["message"]


@mcp.tool(annotations=ToolAnnotations(destructive_hint=True))
@_serialized
def delete(paths: list[str]) -> str:
    """Delete files or directories from the Neocities site. Deletion cannot be undone."""
    if not paths:
        raise ToolError("paths must contain at least one path.")
    payload = _api_request("POST", "delete", data={"filenames[]": paths})
    _rebuild_listing()
    return payload["message"]


@mcp.tool(name="list")
@_serialized
def list_files(path: str | None = None) -> list[dict[str, Any]]:
    """List files and directories on the Neocities site."""
    params = {"path": path} if path is not None else None
    payload = _api_request("GET", "list", params=params)
    return payload["files"]


@mcp.tool()
@_serialized
def download(remote_path: str, local_path: str) -> str:
    """Download a file from the Neocities site to a local path."""
    response = _request("GET", "download", params={"path": remote_path})
    if response.is_error:
        _raise_api_error(response)
    destination = Path(local_path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_bytes(response.content)
    return f"Downloaded {len(response.content)} bytes to {destination}."


@mcp.tool()
@_serialized
def info(sitename: str | None = None) -> dict[str, Any]:
    """Get information about a Neocities site, or the authenticated site when sitename is omitted."""
    global _sitename
    params = {"sitename": sitename} if sitename is not None else None
    payload = _api_request("GET", "info", params=params)
    result = payload["info"]
    if sitename is None:
        _sitename = result["sitename"]
    return result


if __name__ == "__main__":
    mcp.run()
