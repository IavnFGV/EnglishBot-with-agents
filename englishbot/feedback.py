"""Optional messages to the developer through Report Hub: drafts, picture checks and the upload itself.

The report holds only what the person typed or attached and saw in the preview, plus the bot version
and the time. No names, Telegram ids, words, answers or logs are ever added here.
"""

import json
import logging
import math
import re
import sqlite3
import urllib.error
import urllib.request
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from http.client import HTTPException
from io import BytesIO

from PIL import Image, ImageOps

from .build_info import load_build_info
from .config import get_report_hub_token, get_report_hub_url
from .db import get_connection


logger = logging.getLogger(__name__)

HUB_APP_ID = "englishbot"
SOURCE_REPO = "IavnFGV/EnglishBot-with-agents"
REQUEST_TIMEOUT_SECONDS = 30
DEFAULT_RETRY_AFTER_SECONDS = 600

# In UTF-16 units, as Telegram counts: the whole text must fit into one 4096-unit preview message.
MAX_TEXT_LENGTH = 2700
MAX_PICTURES = 5
# The hub takes 5 MB per picture and 20 MB per request; five pictures of this size meet both limits.
MAX_PICTURE_BYTES = 3_800_000
MAX_PICTURE_SIDE = 2560
MAX_PICTURE_PIXELS = 50_000_000
# Telegram does not let bots download larger files.
MAX_SOURCE_BYTES = 20 * 1024 * 1024
PICTURE_FORMATS = ("PNG", "JPEG", "WEBP")

NOTICE_TEXT_CUT = "text_cut"
NOTICE_TOO_MANY_PICTURES = "too_many_pictures"

SENT = "sent"
SENT_WITHOUT_PICTURES = "sent_without_pictures"
PICTURES_REJECTED = "pictures_rejected"
BUSY = "busy"
FAILED = "failed"


@dataclass(frozen=True)
class Draft:
    """One unsent message; `revision` changes with the content, so a button can only send what it showed."""

    user_id: int
    revision: str
    changed_utc: str
    control_message_id: int | None
    entries: tuple[dict[str, object], ...]

    @property
    def text(self) -> str:
        return _join_text(self.entries)

    @property
    def pictures(self) -> tuple[dict[str, object], ...]:
        return tuple(entry for entry in self.entries if entry.get("file_id"))

    @property
    def is_empty(self) -> bool:
        return not self.text and not self.pictures


@dataclass(frozen=True)
class SendResult:
    status: str
    retry_after_seconds: int | None = None


def is_feedback_configured() -> bool:
    return get_report_hub_url() is not None and get_report_hub_token() is not None


# Drafts


def _join_text(entries: Sequence[dict[str, object]]) -> str:
    return "\n".join(str(entry["text"]) for entry in entries if entry.get("text"))


def _text_length(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def _cut_text(text: str, length: int) -> str:
    return text.encode("utf-16-le")[: max(0, length) * 2].decode("utf-16-le", "ignore")


def _load(connection: sqlite3.Connection, user_id: int) -> Draft | None:
    row = connection.execute("SELECT * FROM feedback_drafts WHERE telegram_user_id = ?", (user_id,)).fetchone()
    if row is None:
        return None
    return Draft(
        user_id=user_id,
        revision=str(row["revision"]),
        changed_utc=str(row["changed_utc"]),
        control_message_id=row["control_message_id"],
        entries=tuple(json.loads(row["entries_json"])),
    )


def _store_entries(connection: sqlite3.Connection, user_id: int, entries: Sequence[dict[str, object]]) -> None:
    connection.execute(
        """
        INSERT INTO feedback_drafts (telegram_user_id, revision, changed_utc, entries_json) VALUES (?, ?, ?, ?)
        ON CONFLICT (telegram_user_id) DO UPDATE SET
            revision = excluded.revision, changed_utc = excluded.changed_utc, entries_json = excluded.entries_json
        """,
        (
            user_id,
            uuid.uuid4().hex[:16],
            datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
            json.dumps(list(entries), ensure_ascii=False),
        ),
    )


def get_draft(user_id: int) -> Draft | None:
    with get_connection() as connection:
        return _load(connection, user_id)


def open_draft(user_id: int) -> Draft:
    """The unsent draft of this person, or a new empty one."""
    with get_connection() as connection:
        if _load(connection, user_id) is None:
            _store_entries(connection, user_id, [])
        return _load(connection, user_id)


def add_to_draft(user_id: int, message_id: int, *, text: str | None = None, file_id: str | None = None) -> set[str]:
    """Add one Telegram message, keeping the order of the chat. Returns notices about what did not fit."""
    notices: set[str] = set()
    with get_connection() as connection:
        draft = _load(connection, user_id)
        entries = list(draft.entries) if draft is not None else []
        entry: dict[str, object] = {"message_id": message_id, "text": (text or "").strip(), "file_id": file_id}
        entries = sorted([*entries, entry], key=lambda item: int(item["message_id"]))
        excess = _text_length(_join_text(entries)) - MAX_TEXT_LENGTH
        if entry["text"] and excess > 0:
            entry["text"] = _cut_text(str(entry["text"]), _text_length(str(entry["text"])) - excess).strip()
            notices.add(NOTICE_TEXT_CUT)
        # Album parts may finish downloading in any order: the first five of the chat stay.
        for extra in [item for item in entries if item["file_id"]][MAX_PICTURES:]:
            extra["file_id"] = None
            notices.add(NOTICE_TOO_MANY_PICTURES)
        _store_entries(connection, user_id, [item for item in entries if item["text"] or item["file_id"]])
    return notices


def remove_pictures(user_id: int, message_ids: Sequence[int] | None = None) -> None:
    """Take pictures out of the draft (all, or those of the given messages); captions stay."""
    with get_connection() as connection:
        draft = _load(connection, user_id)
        if draft is None:
            return
        entries = [
            {**entry, "file_id": None} if message_ids is None or entry["message_id"] in message_ids else entry
            for entry in draft.entries
        ]
        _store_entries(connection, user_id, [entry for entry in entries if entry["text"] or entry["file_id"]])


def set_draft_control_message(user_id: int, message_id: int) -> None:
    with get_connection() as connection:
        connection.execute(
            "UPDATE feedback_drafts SET control_message_id = ? WHERE telegram_user_id = ?", (message_id, user_id)
        )


def delete_draft(user_id: int) -> None:
    with get_connection() as connection:
        connection.execute("DELETE FROM feedback_drafts WHERE telegram_user_id = ?", (user_id,))


# Pictures


def prepare_picture(content: bytes) -> bytes | None:
    """Re-encode a PNG, JPEG or WebP (told by content) without metadata and within the limits; None = not usable.

    The same input gives the same bytes, so the hub recognizes a repeated upload.
    """
    try:
        with Image.open(BytesIO(content), formats=PICTURE_FORMATS) as source:
            if source.width * source.height > MAX_PICTURE_PIXELS:
                return None
            keep_png = source.format == "PNG"
            upright = ImageOps.exif_transpose(source).convert("RGBA")
    except Exception:  # Pillow raises many kinds of errors on broken files
        return None
    # A new image carries only pixels: no EXIF, coordinates, comments or color profile.
    image = Image.new("RGB", upright.size, "white")
    image.paste(upright, mask=upright.getchannel("A"))
    if keep_png and max(image.size) <= MAX_PICTURE_SIDE:
        output = BytesIO()
        image.save(output, format="PNG")
        if output.tell() <= MAX_PICTURE_BYTES:
            return output.getvalue()
    image.thumbnail((MAX_PICTURE_SIDE, MAX_PICTURE_SIDE))
    for quality in (90, 75, 50):
        output = BytesIO()
        image.save(output, format="JPEG", quality=quality)
        if output.tell() <= MAX_PICTURE_BYTES:
            return output.getvalue()
    return None


# Upload


def build_manifest(draft: Draft) -> dict[str, object]:
    build_info = load_build_info()
    source = {"repo": SOURCE_REPO}
    if re.fullmatch(r"[0-9a-f]{40}", build_info.git_commit):
        source["commit"] = build_info.git_commit
    return {
        "format": 1,
        "app": HUB_APP_ID,
        "version": build_info.version[:64],
        "kind": "feedback",
        "description": draft.text,
        "created_utc": draft.changed_utc,
        "source": source,
    }


def _encode_form(manifest: dict[str, object], pictures: Sequence[bytes]) -> tuple[bytes, str]:
    boundary = uuid.uuid4().hex
    # There are no operations to report. A blank line instead of an empty field makes the hub
    # store the report as an archive, and only archives are recognized when sent twice.
    parts: list[tuple[str, bytes]] = [
        ('name="manifest"', json.dumps(manifest, ensure_ascii=False).encode("utf-8")),
        ('name="events"', b"\n"),
    ]
    for number, picture in enumerate(pictures, 1):
        extension, mime_type = ("png", "image/png") if picture.startswith(b"\x89PNG") else ("jpg", "image/jpeg")
        parts.append((
            f'name="screenshots"; filename="{number:02}.{extension}"\r\nContent-Type: {mime_type}',
            picture,
        ))
    body = b"".join(
        f"--{boundary}\r\nContent-Disposition: form-data; {header}\r\n\r\n".encode("ascii") + content + b"\r\n"
        for header, content in parts
    )
    return body + f"--{boundary}--\r\n".encode("ascii"), f"multipart/form-data; boundary={boundary}"


class _NoRedirects(urllib.request.HTTPRedirectHandler):
    """A redirect would turn the POST into a GET and could carry the token to another host."""

    def redirect_request(self, *args, **kwargs):
        return None


def _post(url: str, token: str, body: bytes, content_type: str) -> tuple[int, dict[str, str], bytes]:
    request = urllib.request.Request(
        f"{url}/v1/reports",
        data=body,
        headers={"Authorization": f"Bearer {token}", "Content-Type": content_type},
        method="POST",
    )
    try:
        with urllib.request.build_opener(_NoRedirects).open(request, timeout=REQUEST_TIMEOUT_SECONDS) as response:
            return response.status, {}, response.read(65536)
    except urllib.error.HTTPError as exc:
        with exc:
            return exc.code, {key.lower(): value for key, value in exc.headers.items()}, b""


def _is_accepted(status: int, body: bytes) -> bool:
    """The hub answers 201 (or 200 for a repeated upload) with the report id; any other page is not the hub."""
    if status not in (200, 201):
        return False
    try:
        payload = json.loads(body)
    except ValueError:
        return False
    return isinstance(payload, dict) and bool(payload.get("id"))


def _retry_after(headers: dict[str, str]) -> int:
    try:
        return max(1, int(headers["retry-after"]))
    except (KeyError, ValueError):
        return DEFAULT_RETRY_AFTER_SECONDS


def send_draft(draft: Draft, pictures: Sequence[bytes]) -> SendResult:
    """Upload the draft. Never raises for hub or network trouble and never logs the text or the token."""
    url, token = get_report_hub_url(), get_report_hub_token()
    if url is None or token is None:
        return SendResult(FAILED)
    manifest = build_manifest(draft)
    attempts = [list(pictures)]
    if pictures and draft.text:
        attempts.append([])  # the text must not be lost because of a refused picture
    for attempt in attempts:
        try:
            status, headers, body = _post(url, token, *_encode_form(manifest, attempt))
        except (OSError, HTTPException, ValueError) as exc:
            # Only the type: messages of these errors may quote request headers.
            logger.warning("Report Hub is unreachable: %s", type(exc).__name__)
            return SendResult(FAILED)
        if _is_accepted(status, body):
            logger.info("Feedback sent to Report Hub: pictures=%s of %s", len(attempt), len(pictures))
            return SendResult(SENT if len(attempt) == len(pictures) else SENT_WITHOUT_PICTURES)
        logger.warning("Report Hub refused the feedback: status=%s pictures=%s", status, len(attempt))
        if status == 429:
            return SendResult(BUSY, _retry_after(headers))
        if status not in (413, 422) or not attempt:
            return SendResult(FAILED)
    return SendResult(PICTURES_REJECTED)


def retry_minutes(result: SendResult) -> int:
    return math.ceil((result.retry_after_seconds or DEFAULT_RETRY_AFTER_SECONDS) / 60)
