"""/feedback end to end: real dispatcher and handlers, a fake Telegram session, and a fake hub over HTTP."""

import asyncio
import io
import itertools
import json
import logging
import re
import threading
from datetime import datetime, timezone
from email import message_from_bytes
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from aiogram import Bot
from aiogram.client.session.base import BaseSession
from aiogram.exceptions import TelegramBadRequest, TelegramNetworkError
from aiogram.methods import CopyMessage, DeleteMessage, EditMessageText, GetFile, SendMessage
from aiogram.types import CallbackQuery, Chat, Document, File, Message, MessageId, PhotoSize, Update, User
from PIL import Image, PngImagePlugin

from englishbot import db, feedback, feedback_handlers, training_handlers
from englishbot.bot import dispatcher
from englishbot.command_registry import FEEDBACK_COMMAND, MENU_COMMANDS, build_bot_commands, get_registered_commands
from englishbot.config import get_report_hub_token, get_report_hub_url
from englishbot.families import add_family_member, create_family
from englishbot.i18n import SUPPORTED_LANGUAGE_CODES, TRANSLATIONS, translate


HUB_TOKEN = "hub-secret-token-42"
USER_IDS = itertools.count(901_000_001)  # new people in every test: aiogram-dialog keeps a lock per person
ACCEPTED = (201, {}, b'{"id": "abc", "duplicate": false}')


def picture(fmt: str = "PNG", size: tuple[int, int] = (40, 30), color: str = "red", **save) -> bytes:
    output = io.BytesIO()
    Image.new("RGB", size, color).save(output, format=fmt, **save)
    return output.getvalue()


class FakeHub:
    """Answers with the queued replies (then 201) and keeps parsed requests."""

    def __init__(self) -> None:
        self.replies: list[tuple[int, dict[str, str], bytes]] = []
        self.requests: list[dict] = []
        hub = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                body = self.rfile.read(int(self.headers["Content-Length"]))
                form = message_from_bytes(b"Content-Type: " + self.headers["Content-Type"].encode() + b"\r\n\r\n" + body)
                parts = [
                    (part.get_param("name", header="content-disposition"), part.get_filename(), part.get_payload(decode=True))
                    for part in form.get_payload()
                ]
                hub.requests.append({
                    "path": self.path, "authorization": self.headers["Authorization"], "size": len(body), "raw": body,
                    "manifest": json.loads(next(data for name, _, data in parts if name == "manifest")),
                    "events": next(data for name, _, data in parts if name == "events"),
                    "screenshots": [(filename, data) for name, filename, data in parts if name == "screenshots"],
                })
                status, headers, reply = hub.replies.pop(0) if hub.replies else ACCEPTED
                self.send_response(status)
                for key, value in {**headers, "Content-Length": str(len(reply))}.items():
                    self.send_header(key, value)
                self.end_headers()
                self.wfile.write(reply)

            def log_message(self, *args) -> None:
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_port}"

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


class FakeTelegram(BaseSession):
    """The Bot API: keeps visible bot messages and serves files by id."""

    def __init__(self) -> None:
        super().__init__()
        self.files: dict[str, bytes] = {}
        self.slow_files: dict[str, float] = {}
        self.visible: dict[int, SendMessage | EditMessageText] = {}
        self.copied: list[int] = []
        self.deleted_by_user: set[int] = set()
        self.next_id = 5000

    async def close(self) -> None:
        pass

    async def make_request(self, bot, method, timeout=None):
        if isinstance(method, SendMessage):
            self.next_id += 1
            self.visible[self.next_id] = method
            return Message(message_id=self.next_id, date=datetime.now(timezone.utc), chat=Chat(id=method.chat_id, type="private"), text=method.text).as_(bot)
        if isinstance(method, EditMessageText):
            self.visible[method.message_id] = method
        elif isinstance(method, DeleteMessage):
            self.visible.pop(method.message_id, None)
        elif isinstance(method, GetFile):
            if method.file_id not in self.files:
                raise TelegramNetworkError(method, "no connection")
            await asyncio.sleep(self.slow_files.get(method.file_id, 0))
            return File(file_id=method.file_id, file_unique_id=method.file_id, file_path=method.file_id)
        elif isinstance(method, CopyMessage):
            if method.message_id in self.deleted_by_user:
                raise TelegramBadRequest(method, "message to copy not found")
            self.copied.append(method.message_id)
            return MessageId(message_id=1)
        return True

    async def stream_content(self, url, headers=None, timeout=30, chunk_size=65536, raise_for_status=True):
        yield self.files[url.rsplit("/", 1)[-1]]


class Chatting:
    """One person's private chat with the bot."""

    def __init__(self, user_id: int, telegram: FakeTelegram) -> None:
        self.user = User(id=user_id, is_bot=False, first_name="Teia", username="teia_secret_name", language_code="en")
        self.telegram = telegram
        self.bot = Bot("123456:telegram-token", session=telegram)
        self.message_id = 100

    def message(self, **fields) -> Message:
        self.message_id += 1
        fields.setdefault("message_id", self.message_id)
        return Message(date=datetime.now(timezone.utc), chat=Chat(id=self.user.id, type="private"), from_user=self.user, **fields)

    def photo(self, file_id: str, content: bytes | None = None, **fields) -> Message:
        if content is not None:
            self.telegram.files[file_id] = content
        sizes = [
            PhotoSize(file_id=f"{file_id}-small", file_unique_id="s", width=9, height=9),
            PhotoSize(file_id=file_id, file_unique_id="b", width=90, height=90),
        ]
        return self.message(photo=sizes, **fields)

    async def feed(self, *messages: Message) -> None:
        # Polling handles updates concurrently, album parts included.
        await asyncio.gather(*(dispatcher.feed_update(self.bot, Update(update_id=m.message_id, message=m)) for m in messages))
        await self.settle()

    async def settle(self) -> None:
        while feedback_handlers._background_tasks:
            await asyncio.gather(*feedback_handlers._background_tasks)

    async def say(self, text: str) -> None:
        await self.feed(self.message(text=text))

    @property
    def screen(self) -> str:
        return self.telegram.visible[max(self.telegram.visible)].text

    @property
    def buttons(self) -> dict[str, str]:
        markup = self.telegram.visible[max(self.telegram.visible)].reply_markup
        return {row[0].callback_data.split(":")[1]: row[0].callback_data for row in markup.inline_keyboard} if markup else {}

    async def press(self, action: str, data: str | None = None) -> None:
        control = Message(message_id=max(self.telegram.visible), date=datetime.now(timezone.utc), chat=Chat(id=self.user.id, type="private"), text="x")
        await dispatcher.feed_update(self.bot, Update(update_id=1, callback_query=CallbackQuery(
            id="1", from_user=self.user, chat_instance="1", message=control, data=data or self.buttons[action],
        )))
        await self.settle()


@pytest.fixture
def hub():
    fake = FakeHub()
    yield fake
    fake.close()


@pytest.fixture
def kid(tmp_path: Path, monkeypatch, hub: FakeHub) -> Chatting:
    db.DB_PATH = tmp_path / "feedback.sqlite3"
    db.init_db()
    mom, child = next(USER_IDS), next(USER_IDS)
    for user_id in (mom, child):
        db.save_user(User(id=user_id, is_bot=False, first_name="Teia"))
    add_family_member(int(create_family("Home", mom)["id"]), child)
    monkeypatch.setenv("ENGLISHBOT_REPORT_HUB_URL", hub.url)
    monkeypatch.setenv("ENGLISHBOT_REPORT_HUB_TOKEN", HUB_TOKEN)
    monkeypatch.setenv("ENGLISHBOT_VERSION", "main-77")
    monkeypatch.setenv("ENGLISHBOT_GIT_COMMIT", "a" * 40)
    monkeypatch.setattr(feedback_handlers, "ALBUM_DELAY_SECONDS", 0.05)
    feedback_handlers._sessions.clear()
    feedback_handlers._user_locks.clear()
    return Chatting(child, FakeTelegram())


def en(key: str, **params: object) -> str:
    return translate(key, "en", **params)


# Sending


def test_nothing_is_sent_before_the_button_and_the_preview_shows_everything(kid: Chatting, hub: FakeHub) -> None:
    async def scenario() -> None:
        await kid.say("/feedback")
        assert kid.screen == en("feedback.intro", max_pictures=5)
        assert set(kid.buttons) == {"cancel"}
        await kid.say("The ball {game} freezes")
        await kid.feed(kid.photo("file-id", picture(), caption="look here"))
        assert hub.requests == []
        assert "The ball {game} freezes\nlook here" in kid.screen
        assert "Pictures: 1" in kid.screen
        assert en("feedback.picture_warning") in kid.screen
        assert set(kid.buttons) == {"send", "remove_pictures", "cancel"}
        assert len(kid.telegram.visible) == 1  # one screen, redrawn
        await kid.press("send")
        assert kid.screen == en("feedback.sent")
        assert kid.buttons == {}

    asyncio.run(scenario())

    [request] = hub.requests
    assert request["path"] == "/v1/reports"
    assert request["authorization"] == f"Bearer {HUB_TOKEN}"
    manifest = request["manifest"]
    datetime.fromisoformat(manifest.pop("created_utc"))
    assert manifest == {
        "format": 1, "app": "englishbot", "version": "main-77", "kind": "feedback",
        "description": "The ball {game} freezes\nlook here",
        "source": {"repo": "IavnFGV/EnglishBot-with-agents", "commit": "a" * 40},
    }
    assert request["events"].strip() == b""
    assert [name for name, _ in request["screenshots"]] == ["01.png"]
    for private in (b"Teia", b"teia_secret_name", str(kid.user.id).encode(), b"file-id"):
        assert private not in request["raw"]
    assert feedback.get_draft(kid.user.id) is None


def test_album_is_one_report_with_the_first_five_pictures_in_chat_order(kid: Chatting, hub: FakeHub) -> None:
    colors = ["red", "green", "blue", "white", "black", "yellow", "gray"]

    async def scenario() -> None:
        await kid.say("/feedback")
        album = [
            kid.photo(f"p{i}", picture(color=color), media_group_id="album", caption="all at once" if i == 0 else None)
            for i, color in enumerate(colors)
        ]
        kid.telegram.slow_files["p0"] = 0.02  # downloads finish out of order
        await kid.feed(*album)
        assert "Pictures: 5" in kid.screen
        assert en("feedback.notice.too_many_pictures", max_pictures=5) in kid.screen
        assert "all at once" in kid.screen
        await kid.press("send")

    asyncio.run(scenario())

    [request] = hub.requests
    assert [name for name, _ in request["screenshots"]] == [f"0{n}.png" for n in range(1, 6)]
    assert [data for _, data in request["screenshots"]] == [feedback.prepare_picture(picture(color=c)) for c in colors[:5]]


def test_picture_without_words_is_a_report(kid: Chatting, hub: FakeHub) -> None:
    async def scenario() -> None:
        await kid.say("/feedback")
        await kid.feed(kid.photo("p", picture()))
        assert en("feedback.no_text") in kid.screen
        await kid.press("send")

    asyncio.run(scenario())
    assert hub.requests[0]["manifest"]["description"] == ""
    assert len(hub.requests[0]["screenshots"]) == 1


def test_old_button_never_sends_what_was_not_shown(kid: Chatting, hub: FakeHub) -> None:
    async def scenario() -> None:
        await kid.say("/feedback")
        await kid.say("first")
        old_button = kid.buttons["send"]
        await kid.say("second")
        await kid.press("send", old_button)
        assert hub.requests == []
        assert "first\nsecond" in kid.screen
        await kid.press("send")
        await kid.press("send", old_button)  # late second tap changes nothing
        assert kid.screen == en("feedback.sent")

    asyncio.run(scenario())
    assert len(hub.requests) == 1


def test_double_tap_sends_once(kid: Chatting, hub: FakeHub) -> None:
    async def scenario() -> None:
        await kid.say("/feedback")
        await kid.say("broken")
        button = kid.buttons["send"]
        await asyncio.gather(kid.press("send", button), kid.press("send", button))
        assert kid.screen == en("feedback.sent")

    asyncio.run(scenario())
    assert len(hub.requests) == 1


# Hub trouble


def test_refused_picture_does_not_lose_the_text(kid: Chatting, hub: FakeHub) -> None:
    hub.replies = [(422, {}, b'{"detail": "screenshot 1 is not a picture"}')]

    async def scenario() -> None:
        await kid.say("/feedback")
        await kid.feed(kid.photo("p", picture(), caption="broken"))
        await kid.press("send")
        assert kid.screen == en("feedback.sent_without_pictures")

    asyncio.run(scenario())
    assert [len(request["screenshots"]) for request in hub.requests] == [1, 0]
    assert hub.requests[1]["manifest"]["description"] == "broken"


def test_refused_picture_without_text_asks_for_words(kid: Chatting, hub: FakeHub) -> None:
    refusal = (422, {}, b"{}")
    hub.replies = [refusal, refusal]

    async def scenario() -> None:
        await kid.say("/feedback")
        await kid.feed(kid.photo("p", picture()))
        await kid.press("send")
        assert en("feedback.failed.pictures") in kid.screen
        assert len(hub.requests) == 1
        await kid.say("in words")
        await kid.press("send")
        assert kid.screen == en("feedback.sent_without_pictures")

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("reply", "key", "params"),
    [
        ((429, {"Retry-After": "601"}, b"{}"), "feedback.failed.busy", {"minutes": 11}),
        ((500, {}, b""), "feedback.failed", {}),
        ((401, {}, b""), "feedback.failed", {}),
        ((200, {}, b"<html>some other site</html>"), "feedback.failed", {}),
        ((302, {"Location": "/elsewhere"}, b""), "feedback.failed", {}),
    ],
)
def test_failed_sending_keeps_the_message_and_repeats_it_exactly(kid: Chatting, hub: FakeHub, reply, key, params) -> None:
    hub.replies = [reply]

    async def scenario() -> None:
        await kid.say("/feedback")
        await kid.feed(kid.photo("p", picture("JPEG"), caption="keep me"))
        await kid.press("send")
        assert en(key, **params) in kid.screen
        assert "keep me" in kid.screen
        await kid.press("send")
        assert kid.screen == en("feedback.sent")

    asyncio.run(scenario())
    first, second = hub.requests
    # Same content, so the hub recognizes a repeat if the first upload did arrive.
    assert first["manifest"] == second["manifest"]
    assert first["screenshots"] == second["screenshots"]


def test_timeout_and_no_network_keep_the_message_even_after_a_restart(kid: Chatting, hub: FakeHub, monkeypatch, caplog) -> None:
    caplog.set_level(logging.DEBUG)
    errors = [TimeoutError("timed out"), OSError("no route"), ValueError(f"Invalid header value b'Bearer {HUB_TOKEN}'")]
    real_post = feedback._post

    def failing_post(*args):
        raise errors.pop(0)

    async def scenario() -> None:
        await kid.say("/feedback")
        await kid.say("keep me")
        monkeypatch.setattr(feedback, "_post", failing_post)
        while errors:
            await kid.press("send")
            assert en("feedback.failed") in kid.screen
        feedback_handlers._sessions.clear()  # what a restart loses
        monkeypatch.setattr(feedback, "_post", real_post)
        await kid.say("/feedback")
        assert "keep me" in kid.screen
        await kid.press("send")

    asyncio.run(scenario())
    assert hub.requests[0]["manifest"]["description"] == "keep me"
    assert HUB_TOKEN not in caplog.text
    assert "keep me" not in "".join(r.getMessage() for r in caplog.records if r.name.startswith("englishbot.feedback"))


def test_picture_lost_by_telegram_is_not_dropped_silently(kid: Chatting, hub: FakeHub) -> None:
    async def scenario() -> None:
        await kid.say("/feedback")
        await kid.feed(kid.photo("missing", None, caption="words"))
        assert en("feedback.notice.picture_unavailable") in kid.screen
        await kid.feed(kid.photo("p", picture()))
        content = kid.telegram.files.pop("p")
        await kid.press("send")
        assert en("feedback.failed.download") in kid.screen
        assert hub.requests == []
        kid.telegram.files["p"] = content
        await kid.press("send")
        assert kid.screen == en("feedback.sent")

    asyncio.run(scenario())
    assert len(hub.requests[0]["screenshots"]) == 1


# Leaving the screen


def test_cancel_button_and_command_drop_the_draft(kid: Chatting, hub: FakeHub) -> None:
    async def scenario() -> None:
        await kid.say("/feedback")
        await kid.say("never mind")
        await kid.press("cancel")
        assert kid.screen == en("feedback.cancelled")
        assert feedback.get_draft(kid.user.id) is None
        await kid.say("/feedback")
        await kid.say("again")
        await kid.say("/cancel")
        assert kid.screen == en("flow.cancelled")
        assert feedback.get_draft(kid.user.id) is None
        await kid.say("/cancel")
        assert kid.screen == en("flow.nothing_to_cancel")

    asyncio.run(scenario())
    assert hub.requests == []


@pytest.mark.parametrize("leave", ["command", "button"])
def test_answers_are_not_taken_for_feedback_after_leaving(kid: Chatting, hub: FakeHub, leave: str) -> None:
    async def scenario() -> None:
        await kid.say("/feedback")
        await kid.say("unfinished")
        if leave == "command":
            await kid.say("/help")
        else:
            await kid.press("", data="settings:bot-language")
        await kid.say("dragon")
        assert feedback.get_draft(kid.user.id).text == "unfinished"
        await kid.say("/feedback")
        assert "unfinished" in kid.screen
        assert "dragon" not in kid.screen

    asyncio.run(scenario())


def test_feedback_text_is_not_a_training_answer(kid: Chatting, monkeypatch) -> None:
    looked_up = []
    monkeypatch.setattr(training_handlers, "get_active_training_session", lambda user_id: looked_up.append(user_id))

    async def scenario() -> None:
        await kid.say("/feedback")
        await kid.say("the button is broken")
        assert looked_up == []
        await kid.press("cancel")
        await kid.say("dragon")
        assert looked_up == [kid.user.id]

    asyncio.run(scenario())


def test_reopened_draft_shows_its_pictures_again(kid: Chatting, hub: FakeHub) -> None:
    async def scenario() -> None:
        await kid.say("/feedback")
        await kid.feed(kid.photo("a", picture(), message_id=201))
        await kid.feed(kid.photo("b", picture(), message_id=202, caption="caption stays"))
        kid.telegram.deleted_by_user.add(202)
        await kid.say("/feedback")
        assert kid.telegram.copied == [201]
        assert "Pictures: 1" in kid.screen
        assert "caption stays" in kid.screen
        assert en("feedback.notice.picture_gone") in kid.screen
        await kid.press("remove_pictures")
        assert "Pictures: 0" in kid.screen
        assert set(kid.buttons) == {"send", "cancel"}

    asyncio.run(scenario())


# What can be attached


def test_unfit_files_and_messages_are_refused_with_a_word(kid: Chatting) -> None:
    def document(file_id: str, content: bytes, size: int | None = None) -> Message:
        kid.telegram.files[file_id] = content
        return kid.message(document=Document(file_id=file_id, file_unique_id=file_id, mime_type="image/png", file_size=size))

    async def scenario() -> None:
        await kid.say("/feedback")
        await kid.feed(document("fake", b"%PDF-1.4 not a picture"))  # the declared type is not trusted
        assert en("feedback.notice.bad_picture") in kid.screen
        await kid.feed(document("huge", picture(), size=21 * 1024 * 1024))
        assert en("feedback.notice.bad_picture") in kid.screen
        await kid.feed(kid.message())  # a sticker, a voice message...
        assert en("feedback.notice.unsupported") in kid.screen
        await kid.feed(document("fine", picture("WEBP")))
        assert "Pictures: 1" in kid.screen

    asyncio.run(scenario())


def test_long_text_is_cut_visibly_and_the_preview_fits_one_message(kid: Chatting, hub: FakeHub) -> None:
    async def scenario() -> None:
        await kid.say("/feedback")
        await kid.say("\N{GRINNING FACE}" * 1000)
        await kid.say("x" * 4000)
        assert en("feedback.notice.text_cut") in kid.screen
        await kid.press("send")

    asyncio.run(scenario())
    text = hub.requests[0]["manifest"]["description"]
    assert text == "\N{GRINNING FACE}" * 1000 + "\n" + "x" * 699
    for language in SUPPORTED_LANGUAGE_CODES:
        longest = [value for key, value in TRANSLATIONS[language].items() if re.match(r"feedback\.(notice|failed|preview|picture_warning)", key)]
        assert sum(feedback._text_length(value) + 2 for value in longest) + feedback.MAX_TEXT_LENGTH < 4096


def test_pictures_are_reencoded_without_metadata_and_within_limits() -> None:
    exif = Image.Exif()
    exif[0x010E] = "secret place"
    info = PngImagePlugin.PngInfo()
    info.add_text("Author", "secret name")
    photo = feedback.prepare_picture(picture("JPEG", exif=exif, comment=b"secret comment"))
    screenshot = feedback.prepare_picture(picture("PNG", pnginfo=info))
    assert photo.startswith(b"\xff\xd8\xff") and screenshot.startswith(b"\x89PNG")
    assert b"secret" not in photo + screenshot
    assert feedback.prepare_picture(picture("PNG", pnginfo=info)) == screenshot

    noise = Image.effect_noise((3000, 2600), 200).convert("RGB")
    output = io.BytesIO()
    noise.save(output, format="PNG")
    assert output.tell() > 5 * 1024 * 1024
    shrunk = feedback.prepare_picture(output.getvalue())
    assert shrunk.startswith(b"\xff\xd8\xff")
    assert len(shrunk) <= feedback.MAX_PICTURE_BYTES
    assert max(Image.open(io.BytesIO(shrunk)).size) <= 2560

    assert feedback.prepare_picture(b"GIF89a nope") is None
    assert feedback.prepare_picture(picture("GIF")) is None
    assert feedback.prepare_picture(picture()[:60]) is None
    assert feedback.prepare_picture(picture(size=(10_000, 6_000))) is None


def test_five_largest_pictures_fit_into_one_request() -> None:
    largest = [b"\xff\xd8\xff" + bytes(feedback.MAX_PICTURE_BYTES - 3)] * feedback.MAX_PICTURES
    body, _ = feedback._encode_form({"description": "\N{GRINNING FACE}" * feedback.MAX_TEXT_LENGTH}, largest)
    assert len(body) < 20 * 1024 * 1024
    assert feedback.MAX_PICTURE_BYTES < 5 * 1024 * 1024


# Configuration and access


@pytest.mark.parametrize("missing", ["ENGLISHBOT_REPORT_HUB_URL", "ENGLISHBOT_REPORT_HUB_TOKEN"])
def test_without_configuration_the_bot_works_as_before(kid: Chatting, monkeypatch, missing: str) -> None:
    assert [command.command for command in build_bot_commands("ru")][-1] == "feedback"
    monkeypatch.delenv(missing)

    async def scenario() -> None:
        await kid.say("/feedback")
        assert kid.telegram.visible == {}
        await kid.say("/help")
        assert kid.screen == en("bot.help.owner")

    asyncio.run(scenario())
    assert get_registered_commands() == MENU_COMMANDS
    assert FEEDBACK_COMMAND not in MENU_COMMANDS
    assert feedback.get_draft(kid.user.id) is None


def test_menu_texts_mention_feedback_when_it_is_on(kid: Chatting) -> None:
    async def scenario() -> None:
        for command in ("/start", "/help"):
            await kid.say(command)
            assert kid.screen.endswith("\n" + en("bot.menu.feedback"))

    asyncio.run(scenario())


def test_people_outside_the_family_cannot_write(kid: Chatting, hub: FakeHub) -> None:
    stranger = Chatting(next(USER_IDS), kid.telegram)
    db.save_user(stranger.user)

    async def scenario() -> None:
        await stranger.say("/feedback")
        assert stranger.screen == en("bot.start.pending_access", telegram_user_id=stranger.user.id)
        await stranger.say("spam")

    asyncio.run(scenario())
    assert feedback.get_draft(stranger.user.id) is None


def test_hub_address_and_token_are_checked(monkeypatch, caplog) -> None:
    for value, expected in {
        "https://hub.example.com/": "https://hub.example.com",
        "http://report-hub-app:8080": "http://report-hub-app:8080",
        "http://hub.example.com": None,  # the token would travel in the open
        "https://user:pass@hub.example.com": None,
        "https://hub.example.com/v1/reports": None,
        "hub.example.com": None,
        "": None,
    }.items():
        monkeypatch.setenv("ENGLISHBOT_REPORT_HUB_URL", value)
        assert get_report_hub_url() == expected, value
    monkeypatch.setenv("ENGLISHBOT_REPORT_HUB_TOKEN", "secret\nline")
    assert get_report_hub_token() is None
    assert "secret" not in caplog.text


def test_token_is_not_sent_after_a_redirect(hub: FakeHub) -> None:
    hub.replies = [(302, {"Location": f"{hub.url}/v1/reports"}, b"")]
    status, _, _ = feedback._post(hub.url, HUB_TOKEN, *feedback._encode_form({}, []))
    assert status == 302
    assert len(hub.requests) == 1


def test_every_language_has_all_feedback_texts() -> None:
    keys = {key for key in TRANSLATIONS["en"] if "feedback" in key}
    for language in SUPPORTED_LANGUAGE_CODES:
        assert keys <= set(TRANSLATIONS[language]), language
