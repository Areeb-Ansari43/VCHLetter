"""Fetch a driving licence from a Google Drive file link (server side only).

Security rules:
- Only drive.google.com file links are accepted (/file/d/<ID>/... or open?id=<ID>).
  The pasted URL itself is never fetched: only the extracted file ID is passed
  to the Google Drive API.
- Access is through a Google service account with the drive.readonly scope.
  Files stay private: the licences folder is shared with the service
  account's email as a Viewer. Nothing needs to be public.
- Only JPG, PNG, WebP and PDF up to 10 MB are accepted, checked from the
  file's actual bytes, not its name.
- Credentials come from a server-side secret / environment variable and are
  never logged; error messages never include them.
"""
from __future__ import annotations

import json
import os
import re
from urllib.parse import parse_qs, urlparse

DRIVE_SCOPES = ["https://www.googleapis.com/auth/drive.readonly"]
MAX_BYTES = 10 * 1024 * 1024
ALLOWED_TYPES = {"jpg": "image/jpeg", "png": "image/png", "webp": "image/webp", "pdf": "application/pdf"}
_ID_RE = re.compile(r"^[A-Za-z0-9_-]{10,200}$")


class DriveLicenceError(Exception):
    """A user-facing problem. `code` is one of the ERROR_MESSAGES keys."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


ERROR_MESSAGES = {
    "invalid_link": "That isn't a Google Drive file link. Use the file's \"Share → Copy link\" "
                    "(it looks like drive.google.com/file/d/…).",
    "not_configured": "Google Drive isn't connected yet — the service account secret is missing on the server.",
    "not_shared": "The app can't open that file. Share the licences folder (or the file) with the "
                  "service account email as a Viewer, then try again.",
    "wrong_type": "That file type isn't supported. Use a JPG, PNG, WebP or PDF of the licence.",
    "too_large": "That file is larger than 10 MB. Use a smaller photo or scan.",
    "unreadable": "The licence couldn't be read from that file. Check it's a clear photo of the front of the licence.",
    "drive_error": "Google Drive didn't respond properly. Please try again in a moment.",
    "not_authorised": "Please sign in again to fetch licences.",
    "reader_busy": "The licence reader (Azure) is busy right now. Wait a moment and press Fetch licence again.",
}


def extract_drive_file_id(link: str) -> str:
    """Return the Drive file ID from a drive.google.com file link, or raise invalid_link."""
    text = str(link or "").strip()
    if not text or len(text) > 2000 or any(c.isspace() for c in text):
        raise DriveLicenceError("invalid_link")
    if not re.match(r"^https?://", text, re.I):
        text = "https://" + text
    try:
        u = urlparse(text)
    except ValueError:
        raise DriveLicenceError("invalid_link")
    if u.scheme.lower() not in ("http", "https") or (u.hostname or "").lower() != "drive.google.com":
        raise DriveLicenceError("invalid_link")
    if u.username or u.password or (u.port not in (None, 443, 80)):
        raise DriveLicenceError("invalid_link")
    # /file/d/<ID>  or  /file/u/0/d/<ID>  (with optional /view, /edit, …)
    m = re.match(r"^/file/(?:u/\d+/)?d/([^/]+)(?:/.*)?$", u.path)
    file_id = m.group(1) if m else None
    if file_id is None and u.path.rstrip("/") == "/open":
        ids = parse_qs(u.query).get("id") or []
        file_id = ids[0] if len(ids) == 1 else None
    if not file_id or not _ID_RE.match(file_id):
        raise DriveLicenceError("invalid_link")
    return file_id


def detect_file_type(data: bytes) -> str | None:
    """Real file type from the first bytes: 'jpg', 'png', 'webp', 'pdf' or None."""
    if data[:3] == b"\xff\xd8\xff":
        return "jpg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    if data[:5] == b"%PDF-":
        return "pdf"
    return None


def load_service_account_info(secret_json=None, secret_file=None) -> dict | None:
    """Service-account key from a secret / env var (JSON text or a table) or a key file path."""
    for value in (secret_json, os.environ.get("GDRIVE_SERVICE_ACCOUNT_JSON")):
        if not value:
            continue
        try:
            if isinstance(value, str):
                info = json.loads(value)
            elif hasattr(value, "to_dict"):
                info = value.to_dict()
            else:
                info = dict(value)
        except Exception:
            return None
        return info if info.get("type") == "service_account" else None
    for path in (secret_file, os.environ.get("GDRIVE_SERVICE_ACCOUNT_FILE")):
        if path and os.path.isfile(path):
            try:
                with open(path, "r", encoding="utf-8") as f:
                    info = json.load(f)
            except Exception:
                return None
            return info if info.get("type") == "service_account" else None
    return None


def build_drive_service(info: dict):
    from google.oauth2 import service_account
    from googleapiclient.discovery import build
    creds = service_account.Credentials.from_service_account_info(info, scopes=DRIVE_SCOPES)
    return build("drive", "v3", credentials=creds, cache_discovery=False)


def _http_status(exc: Exception) -> int | None:
    resp = getattr(exc, "resp", None)
    status = getattr(resp, "status", None)
    try:
        return int(status) if status is not None else None
    except (TypeError, ValueError):
        return None


def fetch_licence_file(service, file_id: str) -> tuple[bytes, str, str, list]:
    """Download a licence file by ID. Returns (bytes, file_type, file_name, parent_ids).

    Raises DriveLicenceError with not_shared / wrong_type / too_large / drive_error.
    """
    files = service.files()
    try:
        meta = files.get(fileId=file_id, fields="id,name,mimeType,size,parents", supportsAllDrives=True).execute()
    except Exception as e:
        status = _http_status(e)
        raise DriveLicenceError("not_shared" if status in (403, 404) else "drive_error") from None
    mime = str(meta.get("mimeType", ""))
    if mime.startswith("application/vnd.google-apps."):
        raise DriveLicenceError("wrong_type")  # Google Docs / folders aren't licence files
    try:
        size = int(meta.get("size") or 0)
    except (TypeError, ValueError):
        size = 0
    if size > MAX_BYTES:
        raise DriveLicenceError("too_large")
    try:
        data = files.get_media(fileId=file_id, supportsAllDrives=True).execute()
    except Exception as e:
        status = _http_status(e)
        raise DriveLicenceError("not_shared" if status in (403, 404) else "drive_error") from None
    if isinstance(data, str):
        data = data.encode("latin-1")
    if not data or len(data) > MAX_BYTES:
        raise DriveLicenceError("too_large" if data else "drive_error")
    kind = detect_file_type(data)
    if kind is None:
        raise DriveLicenceError("wrong_type")
    name = re.sub(r"[^\w .()-]", "", str(meta.get("name") or "licence"))[:80] or "licence"
    return data, kind, name, list(meta.get("parents") or [])


def folder_names(service, parent_ids: list, max_levels: int = 6) -> list[str]:
    """Names of the folders above a file, nearest first.

    Stops at the top of what the service account can see (the shared folder).
    """
    names, seen = [], set()
    parents = list(parent_ids or [])
    while parents and len(names) < max_levels:
        pid = parents[0]
        if pid in seen:
            break
        seen.add(pid)
        try:
            meta = service.files().get(fileId=pid, fields="id,name,parents", supportsAllDrives=True).execute()
        except Exception:
            break
        names.append(str(meta.get("name") or ""))
        parents = list(meta.get("parents") or [])
    return names


_UK_REG = re.compile(r"(?<![A-Z0-9])([A-Z]{2}\d{2}\s?[A-Z]{3})(?![A-Z0-9])")


def reg_from_folder_names(names: list[str], fleet_lookup=None) -> str:
    """The car registration in a list of folder names (nearest folder first).

    A folder matching a fleet car wins (spacing, case and O/0 look-alikes are
    ignored by fleet_lookup); otherwise the nearest folder that looks like a
    current UK reg (AB12 CDE) is used.
    """
    if fleet_lookup:
        for name in names:
            text = str(name or "").upper()
            candidates = [re.sub(r"[^A-Z0-9]", "", text)]
            candidates += [re.sub(r"[^A-Z0-9]", "", m.group(1)) for m in _UK_REG.finditer(text)]
            for cand in candidates:
                if 5 <= len(cand) <= 8:
                    found = fleet_lookup(cand)
                    if found:
                        return found
    for name in names:
        m = _UK_REG.search(str(name or "").upper())
        if m:
            compact = re.sub(r"\s", "", m.group(1))
            return f"{compact[:4]} {compact[4:]}"
    return ""
