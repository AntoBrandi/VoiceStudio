"""Deliver finished renders to the user's own cloud folder through rclone.

Opt-in and off until the user sets a destination: nothing is uploaded while
no root is configured. The destination is an rclone ``remote:path`` (for
example ``GDrive:LearnByDoing/Audio``) that the user already authorised with
``rclone config``; VoiceStudio holds no cloud credentials of its own.

An agent may only choose the episode folder and the file name below that
root. Both are single, validated path segments, so a tool call can never
write outside the root the user configured in Settings.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import subprocess
from typing import Optional

logger = logging.getLogger("omnivoice.drive_upload")

ENV_ROOT = "OMNIVOICE_DRIVE_ROOT"
ENV_RCLONE = "OMNIVOICE_RCLONE"
PREF_KEY = "claude_connector"
ROOT_FIELD = "drive_root"

# An rclone remote name, a colon, then an optional path. Remote names are
# letters, digits, "_", "-", "." and " " (not leading "-" or " ").
_ROOT_RE = re.compile(r"^[A-Za-z0-9_.][A-Za-z0-9_. -]{0,63}:[^\x00-\x1f]{0,400}$")
# One folder or file name: no separators, no traversal, no hidden files, no
# leading "-" that rclone could read as a flag.
_SEGMENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 _.()+-]{0,99}$")
_LIST_TIMEOUT_S = 60.0
_UPLOAD_TIMEOUT_S = 600.0
_ERROR_CHARS = 300
# rclone's documented exit code for "directory not found".
_RCLONE_DIR_NOT_FOUND = 3


class DriveError(RuntimeError):
    """A Drive delivery failure with an agent- and user-legible message."""


def validate_root(raw: object) -> str:
    """The normalised ``remote:path`` root, or ``ValueError`` saying why not."""
    if not isinstance(raw, str):
        raise ValueError("The Drive destination must be text like GDrive:Folder/Audio.")
    root = raw.strip().rstrip("/")
    if not _ROOT_RE.fullmatch(root):
        raise ValueError(
            "The Drive destination must be an rclone remote and folder, like GDrive:Folder/Audio."
        )
    remote, _, path = root.partition(":")
    if remote != remote.rstrip(" ") or any(part in (".", "..") for part in path.split("/")):
        raise ValueError("The Drive destination may not contain '.' or '..' folders.")
    return root


def safe_segment(raw: object, what: str) -> str:
    """One validated folder or file name, or ``ValueError`` naming ``what``."""
    value = raw.strip() if isinstance(raw, str) else ""
    if not _SEGMENT_RE.fullmatch(value) or ".." in value or value.endswith((".", " ")):
        raise ValueError(
            f"{what} must be 1-100 characters of letters, digits, spaces, '_', '-', '.', '(', ')' "
            "or '+', starting with a letter or digit, with no '/' or '..'."
        )
    return value


def configured_root() -> Optional[str]:
    """The validated destination root, or None when Drive delivery is off.

    ``OMNIVOICE_DRIVE_ROOT`` wins over the Settings value, matching how other
    preferences treat explicit environment overrides. An invalid value is
    treated as unset (and logged) rather than used.
    """
    raw = os.environ.get(ENV_ROOT, "").strip()
    if not raw:
        from core import prefs

        stored = prefs.get(PREF_KEY, {})
        raw = stored.get(ROOT_FIELD, "") if isinstance(stored, dict) else ""
    if not raw:
        return None
    try:
        return validate_root(raw)
    except ValueError:
        logger.warning("Ignoring an invalid Drive destination; Drive delivery is off")
        return None


def root_from_env() -> bool:
    return bool(os.environ.get(ENV_ROOT, "").strip())


def set_root(raw: Optional[str]) -> Optional[str]:
    """Persist (or clear, with an empty value) the Settings destination."""
    from core import prefs

    root = validate_root(raw) if raw and str(raw).strip() else ""
    prefs.update_mapping(PREF_KEY, {ROOT_FIELD: root})
    return root or None


def rclone_binary() -> Optional[str]:
    override = os.environ.get(ENV_RCLONE, "").strip()
    if override:
        return override if os.path.isfile(override) else None
    return shutil.which("rclone")


def require_ready() -> tuple[str, str]:
    root = configured_root()
    if root is None:
        raise DriveError(
            "Drive delivery is off. Set a destination in VoiceStudio Settings → Sharing → Claude connector "
            f"(or {ENV_ROOT})."
        )
    binary = rclone_binary()
    if binary is None:
        raise DriveError("rclone was not found. Install rclone and run `rclone config` to add your Drive.")
    return root, binary


def _short(text: str) -> str:
    text = " ".join((text or "").split())
    return text[:_ERROR_CHARS] + ("…" if len(text) > _ERROR_CHARS else "")


async def _rclone(binary: str, args: list[str], timeout: float) -> subprocess.CompletedProcess:
    def run() -> subprocess.CompletedProcess:
        return subprocess.run(
            [binary, *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            stdin=subprocess.DEVNULL,
        )

    try:
        return await asyncio.to_thread(run)
    except subprocess.TimeoutExpired as exc:
        raise DriveError(f"rclone did not finish within {int(timeout)} s.") from exc
    except OSError as exc:
        raise DriveError(f"rclone could not be started: {exc.strerror or exc}") from exc


def _failure(action: str, result: subprocess.CompletedProcess) -> DriveError:
    detail = _short(result.stderr or result.stdout or "")
    logger.warning("rclone %s failed (exit %s): %s", action, result.returncode, detail)
    return DriveError(f"rclone {action} failed (exit {result.returncode}): {detail or 'no output'}")


async def list_entries(episode: Optional[str] = None) -> list[dict]:
    """Files in ``<root>/<episode>``, or the folders in the root when omitted."""
    root, binary = require_ready()
    if episode is None:
        target, kind = root, "--dirs-only"
    else:
        target, kind = f"{root}/{safe_segment(episode, 'episode')}", "--files-only"
    result = await _rclone(binary, ["lsjson", kind, "--no-mimetype", "--", target], _LIST_TIMEOUT_S)
    if result.returncode == _RCLONE_DIR_NOT_FOUND:
        return []
    if result.returncode != 0:
        raise _failure("list", result)
    try:
        entries = json.loads(result.stdout or "[]")
    except json.JSONDecodeError as exc:
        raise DriveError("rclone returned an unreadable listing.") from exc
    out = []
    for entry in entries if isinstance(entries, list) else []:
        if not isinstance(entry, dict) or not isinstance(entry.get("Name"), str):
            continue
        item = {"name": entry["Name"], "modified": entry.get("ModTime")}
        if episode is not None:
            item["size_bytes"] = entry.get("Size")
        out.append(item)
    return sorted(out, key=lambda item: item["name"])


async def upload(local_path: str, episode: str, filename: str, *, overwrite: bool = False) -> dict:
    """Copy ``local_path`` to ``<root>/<episode>/<filename>``.

    Refuses to replace an existing file unless ``overwrite`` is set, so a
    retried tool call cannot silently clobber a take the user already kept.
    """
    root, binary = require_ready()
    episode = safe_segment(episode, "episode")
    filename = safe_segment(filename, "filename")
    if not overwrite and any(item["name"] == filename for item in await list_entries(episode)):
        raise DriveError(
            f"{episode}/{filename} already exists in Drive. Pick another filename or pass overwrite=true."
        )
    destination = f"{root}/{episode}/{filename}"
    result = await _rclone(binary, ["copyto", "--", local_path, destination], _UPLOAD_TIMEOUT_S)
    if result.returncode != 0:
        raise _failure("upload", result)
    return {"drive_path": destination, "episode": episode, "filename": filename}


async def check() -> dict:
    """Create the root if needed and confirm rclone can list it."""
    root, binary = require_ready()
    made = await _rclone(binary, ["mkdir", "--", root], _LIST_TIMEOUT_S)
    if made.returncode != 0:
        raise _failure("mkdir", made)
    folders = await list_entries()
    return {"ok": True, "drive_root": root, "folders": len(folders)}


def status() -> dict:
    return {
        "drive_root": configured_root(),
        "drive_root_from_env": root_from_env(),
        "rclone_installed": rclone_binary() is not None,
    }
