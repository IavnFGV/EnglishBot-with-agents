import asyncio
import hashlib
import json
import logging
import time
from pathlib import Path
from typing import Final
from urllib.parse import urlsplit

from .build_info import BuildInfo


STATUS_SERVER_HOST: Final[str] = "0.0.0.0"
STATUS_SERVER_PORT: Final[int] = 8080
logger = logging.getLogger(__name__)
MINI_APP_DIR = Path(__file__).parent / "mini_app_static"
_mini_app_bot = None


def set_mini_app_bot(bot) -> None:
    global _mini_app_bot
    _mini_app_bot = bot


def build_status_payload(build_info: BuildInfo) -> dict[str, str]:
    return {
        "service": "englishbot",
        "status": "ok",
        "version": build_info.version,
        "commit": build_info.git_commit,
        "build_time_utc": build_info.build_time_utc,
        "build_ref": build_info.build_ref,
        "env": build_info.env_name,
    }


def build_status_response(path: str, build_info: BuildInfo) -> tuple[int, bytes]:
    if path not in {"/", "/healthz", "/version"}:
        return 404, json.dumps({"error": "not_found"}).encode("utf-8")

    payload = build_status_payload(build_info)
    if path == "/version":
        payload.pop("status")

    return 200, json.dumps(payload, sort_keys=True).encode("utf-8")


def _build_http_response(status_code: int, body: bytes) -> bytes:
    reason = "OK" if status_code == 200 else "Not Found"
    headers = [
        f"HTTP/1.1 {status_code} {reason}",
        "Content-Type: application/json; charset=utf-8",
        f"Content-Length: {len(body)}",
        "Connection: close",
        "",
        "",
    ]
    return "\r\n".join(headers).encode("utf-8") + body


def _response(status: int, body: bytes, content_type: str = "application/json; charset=utf-8", cache: str = "no-store") -> bytes:
    reason = {200: "OK", 400: "Bad Request", 401: "Unauthorized", 403: "Forbidden", 404: "Not Found", 405: "Method Not Allowed", 409: "Conflict", 413: "Payload Too Large", 500: "Internal Server Error", 503: "Service Unavailable"}.get(status, "Error")
    headers = [
        f"HTTP/1.1 {status} {reason}", f"Content-Type: {content_type}",
        f"Content-Length: {len(body)}", f"Cache-Control: {cache}",
        "X-Content-Type-Options: nosniff", "Connection: close", "", "",
    ]
    return "\r\n".join(headers).encode() + body


def _json_response(status: int, value: dict[str, object]) -> bytes:
    return _response(status, json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode())


async def _mini_app_response(method: str, path: str, headers: dict[str, str], reader: asyncio.StreamReader, bot) -> bytes:
    from .config import load_config, get_tts_base_url
    from .assets import NO_IMAGE_PLACEHOLDER_PATH, resolve_runtime_asset_path, set_learning_item_tts_voice_id
    from .mini_app import MiniAppError, apply_action, authorize_session, claim_completion_notification, heroine_pose_path, interface_labels, safe_media_path, session_state, validate_init_data
    from .training import get_current_question, get_training_session
    from .tts import build_tts_client, get_or_create_learning_item_tts_variant, TTSClientError
    from .user_profiles import get_user_tts_voice_id
    from .i18n import translate_for_user

    if path in {"/mini-app", "/mini-app/"} and method == "GET":
        page = (MINI_APP_DIR / "index.html").read_bytes()
        for name in ("app.js", "style.css"):
            digest = hashlib.sha256((MINI_APP_DIR / name).read_bytes()).hexdigest()[:12]
            page = page.replace(f"/mini-app/{name}\"".encode(), f"/mini-app/{name}?v={digest}\"".encode())
        return _response(200, page, "text/html; charset=utf-8")
    if path in {"/mini-app/editor", "/mini-app/editor/"} and method == "GET":
        page = (MINI_APP_DIR / "editor.html").read_bytes()
        for name in ("editor.js", "editor.css"):
            digest = hashlib.sha256((MINI_APP_DIR / name).read_bytes()).hexdigest()[:12]
            page = page.replace(f"/mini-app/{name}\"".encode(), f"/mini-app/{name}?v={digest}\"".encode())
        return _response(200, page, "text/html; charset=utf-8")
    if path in {"/mini-app/app.js", "/mini-app/style.css", "/mini-app/editor.js", "/mini-app/editor.css"} and method == "GET":
        name = path.rsplit("/", 1)[-1]
        content_type = "text/javascript; charset=utf-8" if name.endswith(".js") else "text/css; charset=utf-8"
        return _response(200, (MINI_APP_DIR / name).read_bytes(), content_type)
    if path == "/mini-app/no-image.png" and method == "GET":
        placeholder_path = resolve_runtime_asset_path(NO_IMAGE_PLACEHOLDER_PATH)
        try:
            image_bytes = await asyncio.to_thread(placeholder_path.read_bytes)
        except OSError as exc:
            raise MiniAppError("media_not_found", 404) from exc
        return _response(200, image_bytes, "image/png", "public, max-age=3600")
    parts = path.strip("/").split("/")
    if parts[:3] == ["mini-app", "api", "editor"]:
        return await _editor_api_response(method, parts[3:], headers, reader)
    if len(parts) < 4 or parts[:3] != ["mini-app", "api", "sessions"]:
        raise MiniAppError("session_not_found", 404)
    try:
        session_id = int(parts[3])
    except ValueError as exc:
        raise MiniAppError("session_not_found", 404) from exc
    user_id = validate_init_data(headers.get("x-telegram-init-data", ""), load_config())
    authorize_session(user_id, session_id)
    if len(parts) == 4 and method == "GET":
        state = session_state(user_id, session_id)
        state["labels"] = interface_labels(user_id)
        return _json_response(200, state)
    if len(parts) == 5 and parts[4] == "answer" and method == "POST":
        try:
            length = int(headers.get("content-length", "0"))
            if length < 1 or length > 4096:
                raise MiniAppError("invalid_answer")
            payload = json.loads(await asyncio.wait_for(reader.readexactly(length), timeout=5))
            if not isinstance(payload, dict):
                raise ValueError
            state = apply_action(user_id, session_id, str(payload.get("token", "")), str(payload.get("action", "")), payload.get("value"))
        except (ValueError, UnicodeDecodeError, asyncio.IncompleteReadError):
            raise MiniAppError("invalid_answer")
        if state["status"] == "completed" and claim_completion_notification(session_id):
            summary = state["summary"]
            session = get_training_session(session_id)
            assignment_id = session["family_homework_assignment_id"] if session else None
            title = translate_for_user(user_id, "training.title")
            if assignment_id is not None:
                from .homework import get_assignment
                assignment = get_assignment(int(assignment_id))
                title = str(assignment["title"]) if assignment and assignment["title"] else translate_for_user(user_id, "homework.default_title")
            text = translate_for_user(user_id, "training.round_summary", feedback="", title=title,
                                      completed=summary["completed"], total=summary["total"],
                                      deferred=summary["deferred"], assisted=summary["assisted"])
            if assignment_id is not None:
                from .homework import pending_paper_task_count

                pending = pending_paper_task_count(int(assignment_id))
                if pending:
                    text += "\n\n" + translate_for_user(user_id, "homework.task.paper_left", count=pending)
            try:
                await bot.send_message(user_id, text)
            except Exception:
                logger.exception("Mini App completion notification failed for session %s", session_id)
        return _json_response(200, state)
    if len(parts) == 6 and parts[4] == "media" and parts[5].isdigit() and method == "GET":
        file_path, content_type = safe_media_path(user_id, session_id, int(parts[5]), "image")
        return _response(200, await asyncio.to_thread(file_path.read_bytes), content_type, "private, max-age=3600")
    if len(parts) == 6 and parts[4] == "heroine" and method == "GET":
        file_path = heroine_pose_path(parts[5])
        return _response(200, await asyncio.to_thread(file_path.read_bytes), "image/webp", "private, max-age=86400")
    if len(parts) == 5 and parts[4] == "voices" and method == "GET":
        if get_tts_base_url() is None:
            raise MiniAppError("tts_unavailable", 503)
        try:
            catalog = await asyncio.to_thread(build_tts_client().fetch_voices)
            current = catalog.resolve_voice_id(get_user_tts_voice_id(user_id))
        except TTSClientError:
            raise MiniAppError("tts_unavailable", 503)
        index = next((position for position, voice in enumerate(catalog.voices) if voice.voice_id == current), 0)
        return _json_response(200, {
            "voices": [voice.display_name for voice in catalog.voices],
            "details": [voice.subtitle for voice in catalog.voices],
            "ids": [voice.voice_id for voice in catalog.voices],
            "current": index,
        })
    if len(parts) == 5 and parts[4] == "voice" and method == "POST":
        # The voice picked for the current word is kept for this word next time.
        try:
            length = int(headers.get("content-length", "0"))
            if length < 1 or length > 1024:
                raise ValueError
            payload = json.loads(await asyncio.wait_for(reader.readexactly(length), timeout=5))
            index = int(payload["voice"]) if isinstance(payload, dict) else -1
        except (ValueError, KeyError, TypeError, UnicodeDecodeError, asyncio.IncompleteReadError):
            raise MiniAppError("invalid_voice")
        question = get_current_question(user_id)
        if question is None or int(question["session_id"]) != session_id:
            raise MiniAppError("session_not_found", 404)
        if get_tts_base_url() is None:
            raise MiniAppError("tts_unavailable", 503)
        try:
            voices = (await asyncio.to_thread(build_tts_client().fetch_voices)).voices
        except TTSClientError:
            raise MiniAppError("tts_unavailable", 503)
        if not 0 <= index < len(voices):
            raise MiniAppError("invalid_voice")
        await asyncio.to_thread(set_learning_item_tts_voice_id, int(question["learning_item_id"]), voices[index].voice_id)
        return _json_response(200, {"voice_id": voices[index].voice_id})
    if len(parts) in {5, 6} and parts[4] == "tts" and method == "GET":
        if len(parts) == 6 and not parts[5].isdigit():
            raise MiniAppError("invalid_voice")
        if get_tts_base_url() is None:
            raise MiniAppError("tts_unavailable", 503)
        question = get_current_question(user_id)
        if question is None or int(question["session_id"]) != session_id:
            raise MiniAppError("session_not_found", 404)
        client = build_tts_client()
        try:
            voice_id = get_user_tts_voice_id(user_id)
            if len(parts) == 6:
                # A one-off voice picked in the Mini App; the saved setting stays as is.
                voices = (await asyncio.to_thread(client.fetch_voices)).voices
                if int(parts[5]) >= len(voices):
                    raise MiniAppError("invalid_voice")
                voice_id = voices[int(parts[5])].voice_id
            variant = await asyncio.to_thread(get_or_create_learning_item_tts_variant, client=client, learning_item_id=int(question["learning_item_id"]), text=str(question.get("speech_text") or question["expected_answer"]), preferred_voice_id=voice_id)
            file_path = resolve_runtime_asset_path(str(variant["local_path"])).resolve()
            file_path.relative_to(resolve_runtime_asset_path("assets").resolve())
            if not file_path.is_file() or file_path.suffix.lower() not in {".mp3", ".ogg", ".wav"}:
                raise ValueError
        except (TTSClientError, ValueError, KeyError, OSError):
            raise MiniAppError("tts_unavailable", 503)
        content_type = {".mp3": "audio/mpeg", ".ogg": "audio/ogg", ".wav": "audio/wav"}[file_path.suffix.lower()]
        return _response(200, await asyncio.to_thread(file_path.read_bytes), content_type, "private, max-age=3600")
    raise MiniAppError("session_not_found", 404)


EDITOR_JSON_BODY_LIMIT: Final[int] = 128 * 1024  # a draft carries the tutor text of every task
EDITOR_IMAGE_BODY_LIMIT: Final[int] = 15 * 1024 * 1024


async def _send_homework_notifications(notifications: list[dict[str, object]]) -> None:
    from .homework_handlers import build_homework_button
    from .i18n import translate_for_user

    if _mini_app_bot is None:
        return
    for notification in notifications:
        chat_id = int(notification["chat_id"])
        try:
            await _mini_app_bot.send_message(
                chat_id=chat_id,
                text=translate_for_user(chat_id, "homework.notification.assigned", title=notification["title"]),
                reply_markup=build_homework_button(chat_id),
            )
        except Exception:
            logger.exception("Could not notify homework recipient: chat_id=%s", chat_id)


async def _editor_api_response(method: str, parts: list[str], headers: dict[str, str], reader: asyncio.StreamReader) -> bytes:
    from .config import load_config
    from .dictionary_editor import route_editor_request
    from .mini_app import MiniAppError, validate_init_data

    user_id = validate_init_data(headers.get("x-telegram-init-data", ""), load_config())
    body = b""
    if method == "POST":
        limit = EDITOR_IMAGE_BODY_LIMIT if parts[-1:] in (["image"], ["photos"], ["word-picture"]) else EDITOR_JSON_BODY_LIMIT
        try:
            length = int(headers.get("content-length", "0"))
        except ValueError as exc:
            raise MiniAppError("invalid_request") from exc
        if length < 0 or length > limit:
            raise MiniAppError("request_too_large", 413)
        if length:
            try:
                body = await asyncio.wait_for(reader.readexactly(length), timeout=60)
            except (asyncio.IncompleteReadError, asyncio.TimeoutError) as exc:
                raise MiniAppError("invalid_request") from exc
    result = await asyncio.to_thread(route_editor_request, method, parts, user_id, body)
    if isinstance(result, dict) and "_notify" in result:
        await _send_homework_notifications(result.pop("_notify"))
    if isinstance(result, tuple):
        content, content_type = result
        return _response(200, content, content_type, "private, max-age=86400")
    return _json_response(200, result)


async def _handle_connection(
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    build_info: BuildInfo,
    bot=None,
) -> None:
    started = time.monotonic()
    try:
        request_head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=5)
    except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, asyncio.TimeoutError):
        writer.close()
        await writer.wait_closed()
        return

    request_line = request_head.splitlines()[0].decode("utf-8", errors="replace")
    parts = request_line.split(" ")
    method = parts[0] if parts else ""
    path = urlsplit(parts[1]).path if len(parts) >= 2 else "/"
    headers = {}
    for line in request_head.split(b"\r\n")[1:]:
        if b":" in line:
            key, value = line.split(b":", 1)
            headers[key.decode("ascii", "ignore").lower()] = value.strip().decode("utf-8", "replace")
    bot = bot or _mini_app_bot
    if path.startswith("/mini-app") and bot is not None:
        from .mini_app import MiniAppError
        try:
            response = await _mini_app_response(method, path, headers, reader, bot)
        except MiniAppError as exc:
            response = _json_response(exc.status, {"error": exc.code})
        except Exception:
            logger.exception("Mini App request failed")
            response = _json_response(500, {"error": "server_error"})
        elapsed_ms = (time.monotonic() - started) * 1000
        if elapsed_ms >= 500:
            logger.warning("Slow Mini App API request: method=%s duration_ms=%d", method, elapsed_ms)
    else:
        status_code, body = build_status_response(path, build_info)
        response = _build_http_response(status_code, body)
    writer.write(response)
    await writer.drain()
    writer.close()
    await writer.wait_closed()


async def start_status_server(build_info: BuildInfo, bot=None) -> asyncio.AbstractServer:
    return await asyncio.start_server(
        lambda reader, writer: _handle_connection(reader, writer, build_info, bot),
        STATUS_SERVER_HOST,
        STATUS_SERVER_PORT,
    )
