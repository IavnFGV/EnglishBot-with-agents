"""Telegram flow for /feedback: collect text and pictures, show exactly what will be sent, send on a button."""

import asyncio
import contextlib
import logging
from collections.abc import Coroutine
from dataclasses import dataclass, field

from aiogram import Bot, F
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.filters import Command
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from .command_registry import CANCEL_COMMAND, FEEDBACK_COMMAND
from .db import save_user
from .families import get_user_family
from .feedback import (
    BUSY,
    FAILED,
    MAX_PICTURES,
    MAX_SOURCE_BYTES,
    PICTURES_REJECTED,
    SENT,
    SENT_WITHOUT_PICTURES,
    Draft,
    add_to_draft,
    delete_draft,
    get_draft,
    is_feedback_configured,
    open_draft,
    prepare_picture,
    remove_pictures,
    retry_minutes,
    send_draft,
    set_draft_control_message,
)
from .i18n import translate_for_user
from .runtime import dispatcher, priority_router


logger = logging.getLogger(__name__)

CALLBACK_PREFIX = "feedback:"
# Album pictures come as separate messages; wait for the rest before redrawing the preview.
ALBUM_DELAY_SECONDS = 1.0

NOTICE_BAD_PICTURE = "bad_picture"
NOTICE_PICTURE_UNAVAILABLE = "picture_unavailable"
NOTICE_PICTURE_GONE = "picture_gone"
NOTICE_UNSUPPORTED = "unsupported"


@dataclass
class _Session:
    """The person is writing feedback now: plain messages go to the draft instead of the training."""

    changes: int = 0
    sent: bool = False
    notices: set[str] = field(default_factory=set)


# Drafts live in SQLite; after a restart only this "writing now" mode is lost, and /feedback reopens the draft.
_sessions: dict[int, _Session] = {}
_user_locks: dict[int, asyncio.Lock] = {}
_background_tasks: set[asyncio.Task] = set()


def _spawn(work: Coroutine) -> None:
    """aiogram-dialog handles updates of one person strictly in turn, so downloads, waiting for an album,
    and the upload must not hold a handler."""

    async def run() -> None:
        try:
            await work
        except Exception:
            logger.exception("Feedback screen update failed; the draft is kept")

    task = asyncio.create_task(run())
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)


def _lock(user_id: int) -> asyncio.Lock:
    return _user_locks.setdefault(user_id, asyncio.Lock())


def _keyboard(user_id: int, draft: Draft, *, retry: bool = False) -> InlineKeyboardMarkup:
    actions = ["cancel"]
    if draft.pictures:
        actions.insert(0, "remove_pictures")
    if not draft.is_empty:
        actions.insert(0, "send")
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(
            text=translate_for_user(user_id, "feedback.button.retry" if retry and action == "send" else f"feedback.button.{action}"),
            callback_data=f"{CALLBACK_PREFIX}{action}:{draft.revision}",
        )]
        for action in actions
    ])


def _screen_text(user_id: int, draft: Draft, notes: list[str]) -> str:
    if draft.is_empty:
        blocks = [*notes, translate_for_user(user_id, "feedback.intro", max_pictures=MAX_PICTURES)]
    else:
        blocks = [
            *notes,
            translate_for_user(
                user_id,
                "feedback.preview",
                text=draft.text or translate_for_user(user_id, "feedback.no_text"),
                pictures=len(draft.pictures),
            ),
        ]
        if draft.pictures:
            blocks.append(translate_for_user(user_id, "feedback.picture_warning"))
        blocks.append(translate_for_user(user_id, "feedback.preview_hint"))
    return "\n\n".join(blocks)


async def _show_draft(bot: Bot, user_id: int, notices: set[str] | None = None) -> None:
    """Redraw the single feedback screen under the latest message (the chat is private: chat id = user id)."""
    draft = open_draft(user_id)
    notes = [
        translate_for_user(user_id, f"feedback.notice.{notice}", max_pictures=MAX_PICTURES)
        for notice in sorted(notices or ())
    ]
    if draft.control_message_id is not None:
        with contextlib.suppress(TelegramBadRequest):
            await bot.delete_message(chat_id=user_id, message_id=draft.control_message_id)
    control = await bot.send_message(
        chat_id=user_id, text=_screen_text(user_id, draft, notes), reply_markup=_keyboard(user_id, draft)
    )
    set_draft_control_message(user_id, control.message_id)


@priority_router.message(Command(FEEDBACK_COMMAND.name), F.chat.type == "private", lambda _: is_feedback_configured())
async def feedback_command(message: Message) -> None:
    if message.from_user is None:
        return
    user_id = message.from_user.id
    save_user(message.from_user)
    if get_user_family(user_id) is None:
        await message.answer(translate_for_user(user_id, "bot.start.pending_access", telegram_user_id=user_id))
        return
    async with _lock(user_id):
        _sessions[user_id] = _Session()
        notices = set()
        # The pictures of an older draft may be far above in the chat: show them again before "Send".
        for picture in open_draft(user_id).pictures:
            try:
                await message.bot.copy_message(chat_id=user_id, from_chat_id=user_id, message_id=int(picture["message_id"]))
            except TelegramBadRequest:
                remove_pictures(user_id, [int(picture["message_id"])])
                notices.add(NOTICE_PICTURE_GONE)
        await _show_draft(message.bot, user_id, notices)


def is_feedback_message(message: Message) -> bool:
    # Forwarded messages are someone else's words; they keep going to the homework import.
    return (
        message.from_user is not None
        and message.from_user.id in _sessions
        and message.chat.type == "private"
        and message.forward_origin is None
        and not (message.text or "").startswith("/")
    )


async def _download_picture(bot: Bot, file_id: str) -> bytes | None:
    """The picture as it will be sent; None = not a usable PNG, JPEG or WebP."""
    buffer = await bot.download(file_id)
    return await asyncio.to_thread(prepare_picture, buffer.read())


async def _read_message(message: Message) -> tuple[str | None, str | None, str | None]:
    """Text, picture file id, and a notice about a part that cannot be attached."""
    picture = message.photo[-1] if message.photo else message.document
    text = message.text or message.caption
    if picture is None:
        return text, None, None if text else NOTICE_UNSUPPORTED
    if (picture.file_size or 0) > MAX_SOURCE_BYTES:
        return text, None, NOTICE_BAD_PICTURE
    try:
        usable = await _download_picture(message.bot, picture.file_id) is not None
    except (TelegramAPIError, OSError) as exc:
        logger.warning("Feedback picture could not be downloaded: %s", type(exc).__name__)
        return text, None, NOTICE_PICTURE_UNAVAILABLE
    return (text, picture.file_id, None) if usable else (text, None, NOTICE_BAD_PICTURE)


@priority_router.message(is_feedback_message)
async def collect_feedback(message: Message) -> None:
    _spawn(_collect(message, _sessions[message.from_user.id]))


async def _collect(message: Message, session: _Session) -> None:
    user_id = message.from_user.id
    text, file_id, notice = await _read_message(message)
    async with _lock(user_id):
        if session.sent:
            # The draft went out while this message was on its way: it starts the next one.
            session = _sessions.setdefault(user_id, _Session())
        if text or file_id:
            session.notices |= add_to_draft(user_id, message.message_id, text=text, file_id=file_id)
        if notice:
            session.notices.add(notice)
        session.changes += 1
        change = session.changes
    if message.media_group_id:
        await asyncio.sleep(ALBUM_DELAY_SECONDS)
    async with _lock(user_id):
        if _sessions.get(user_id) is not session or session.changes != change:
            return
        notices, session.notices = session.notices, set()
        await _show_draft(message.bot, user_id, notices)


@priority_router.callback_query(F.data.startswith(CALLBACK_PREFIX))
async def handle_feedback_callback(callback: CallbackQuery) -> None:
    await callback.answer()
    _spawn(_handle_button(callback))


async def _handle_button(callback: CallbackQuery) -> None:
    action, _, revision = (callback.data or "").removeprefix(CALLBACK_PREFIX).partition(":")
    user_id = callback.from_user.id
    async with _lock(user_id):
        draft = get_draft(user_id)
        if draft is None or callback.message is None:
            return  # a second tap: the message is already sent or cancelled
        if action == "cancel":
            _sessions.pop(user_id, None)
            delete_draft(user_id)
            await callback.message.edit_text(translate_for_user(user_id, "feedback.cancelled"))
        elif draft.revision != revision:
            await _show_draft(callback.bot, user_id)  # something was added after this preview: show it first
        elif action == "remove_pictures":
            remove_pictures(user_id)
            await _show_draft(callback.bot, user_id)
        elif action == "send" and not draft.is_empty:
            await _send(callback, draft)


async def _send(callback: CallbackQuery, draft: Draft) -> None:
    user_id = draft.user_id
    await callback.message.edit_text(translate_for_user(user_id, "feedback.sending"))
    try:
        pictures = [await _download_picture(callback.bot, str(item["file_id"])) for item in draft.pictures]
    except (TelegramAPIError, OSError) as exc:
        logger.warning("Feedback picture could not be downloaded: %s", type(exc).__name__)
        pictures = [None]
    if None in pictures:
        note = translate_for_user(user_id, "feedback.failed.download")
    else:
        result = await asyncio.to_thread(send_draft, draft, pictures)
        if result.status in (SENT, SENT_WITHOUT_PICTURES):
            delete_draft(user_id)
            session = _sessions.pop(user_id, None)
            if session is not None:
                session.sent = True
            await callback.message.edit_text(translate_for_user(user_id, f"feedback.{result.status}"))
            return
        note = {
            BUSY: translate_for_user(user_id, "feedback.failed.busy", minutes=retry_minutes(result)),
            PICTURES_REJECTED: translate_for_user(user_id, "feedback.failed.pictures"),
            FAILED: translate_for_user(user_id, "feedback.failed"),
        }[result.status]
    await callback.message.edit_text(
        _screen_text(user_id, draft, [note]), reply_markup=_keyboard(user_id, draft, retry=True)
    )


async def cancel_feedback(bot: Bot, user_id: int) -> bool:
    """/cancel while writing feedback: drop the draft and its screen."""
    if user_id not in _sessions:
        return False
    async with _lock(user_id):
        _sessions.pop(user_id, None)
        draft = get_draft(user_id)
        delete_draft(user_id)
        if draft is not None and draft.control_message_id is not None:
            with contextlib.suppress(TelegramBadRequest):
                await bot.delete_message(chat_id=user_id, message_id=draft.control_message_id)
    return True


@dispatcher.message.outer_middleware()
async def _pause_on_other_command(handler, event: Message, data):
    """Another command means the person moved on: typed answers must reach the training again. The draft stays."""
    text = event.text or ""
    if text.startswith("/") and event.from_user is not None:
        name = text.split(maxsplit=1)[0].removeprefix("/").partition("@")[0]
        if name not in (FEEDBACK_COMMAND.name, CANCEL_COMMAND.name):
            _sessions.pop(event.from_user.id, None)
    return await handler(event, data)


@dispatcher.callback_query.outer_middleware()
async def _pause_on_other_button(handler, event: CallbackQuery, data):
    if not (event.data or "").startswith(CALLBACK_PREFIX):
        _sessions.pop(event.from_user.id, None)
    return await handler(event, data)
