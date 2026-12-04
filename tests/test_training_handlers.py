import asyncio
import sqlite3
import sys
from pathlib import Path
from types import SimpleNamespace

from aiogram_dialog import ShowMode, StartMode
from aiogram.types import User

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from englishbot import db
from englishbot.assets import (
    PRIMARY_IMAGE_ROLE,
    TELEGRAM_MEDIA_KIND_AUDIO,
    TELEGRAM_MEDIA_KIND_PHOTO,
    TELEGRAM_MEDIA_KIND_VOICE,
    cache_telegram_file_id,
    get_learning_item_tts_variant,
    create_asset,
    get_cached_telegram_file_id,
    link_asset_to_learning_item,
)
from englishbot.families import (
    add_family_member,
    create_family,
    create_family_learning_item,
    create_homework_assignment as create_family_homework_assignment,
)
from englishbot.homework import start_assignment_training_session
from englishbot.learner_training_dialog import (
    LearnerTrainingDialogSG,
    _listen_to_current_word,
    _select_voice,
    _submit_easy_answer,
    get_quiz_window_data,
    get_voice_window_data,
    start_training_dialog,
)
from englishbot.training import get_active_training_session, get_current_question, submit_training_answer
from englishbot.training_handlers import (
    TRAINING_EASY_CALLBACK_PREFIX,
    TRAINING_HARD_SKIP_CALLBACK,
    TRAINING_LISTEN_CALLBACK,
    TRAINING_MEDIUM_ADD_CALLBACK_PREFIX,
    TRAINING_MEDIUM_BACKSPACE_CALLBACK,
    TRAINING_MEDIUM_CHECK_CALLBACK,
    answer_training_easy,
    answer_training_hard_skip,
    answer_training_medium_add,
    answer_training_medium_backspace,
    answer_training_medium_check,
    answer_training_question,
    learn as learn_command,
    play_training_tts,
    render_started_training_session,
)
from englishbot.tts import TTSUnavailableError, TTSVoice, TTSVoiceCatalog
from englishbot.user_profiles import get_user_tts_voice_id, set_user_hint_language
from englishbot.vocabulary import create_learning_item_translation, create_lexeme


class FakeBot:
    def __init__(self) -> None:
        self.edited_messages: list[dict[str, object]] = []
        self.edited_media: list[dict[str, object]] = []
        self.deleted_messages: list[dict[str, object]] = []
        self.fail_delete = False
        self.fail_edit_media_message: str | None = None
        self.fail_edit_media_file_ids: set[str] = set()

    async def edit_message_text(
        self,
        *,
        chat_id: int,
        message_id: int,
        text: str,
        reply_markup=None,
    ) -> None:
        self.edited_messages.append(
            {
                "chat_id": chat_id,
                "message_id": message_id,
                "text": text,
                "reply_markup": reply_markup,
            }
        )

    async def edit_message_media(
        self,
        *,
        chat_id: int,
        message_id: int,
        media,
        reply_markup=None,
    ) -> SimpleNamespace:
        if self.fail_edit_media_message is not None:
            raise RuntimeError(self.fail_edit_media_message)
        media_value = getattr(media, "media", None)
        if isinstance(media_value, str) and media_value in self.fail_edit_media_file_ids:
            raise RuntimeError("Bad Request: wrong file identifier/HTTP URL specified")
        self.edited_media.append(
            {
                "chat_id": chat_id,
                "message_id": message_id,
                "media": media,
                "reply_markup": reply_markup,
            }
        )
        return SimpleNamespace(
            photo=(SimpleNamespace(file_id=f"edited-photo-{message_id}"),)
        )

    async def delete_message(self, *, chat_id: int, message_id: int) -> None:
        self.deleted_messages.append({"chat_id": chat_id, "message_id": message_id})
        if self.fail_delete:
            raise RuntimeError("delete failed")


class FakeMessage:
    def __init__(self, user: User, text: str | None = None, bot: FakeBot | None = None) -> None:
        self.from_user = user
        self.text = text
        self.bot = bot or FakeBot()
        self.chat = SimpleNamespace(id=user.id)
        self.answers: list[dict[str, object]] = []
        self.photo_answers: list[dict[str, object]] = []
        self.voice_answers: list[dict[str, object]] = []
        self.voice_attempts: list[object] = []
        self.photo_attempts: list[object] = []
        self.fail_photo_file_ids: set[str] = set()
        self.fail_voice_file_ids: set[str] = set()
        self.fail_voice = False
        self._next_message_id = 1
        self.message_id = 0

    async def answer(self, text: str, **kwargs: object) -> SimpleNamespace:
        message = SimpleNamespace(message_id=self._next_message_id)
        self._next_message_id += 1
        self.answers.append({"text": text, "kwargs": kwargs, "message_id": message.message_id})
        return message

    async def answer_photo(self, photo, **kwargs: object) -> SimpleNamespace:
        self.photo_attempts.append(photo)
        if isinstance(photo, str) and photo in self.fail_photo_file_ids:
            raise RuntimeError("Bad Request: wrong file identifier/HTTP URL specified")
        message = SimpleNamespace(message_id=self._next_message_id)
        self._next_message_id += 1
        if isinstance(photo, str):
            file_id = photo
        else:
            file_id = f"uploaded-photo-{message.message_id}"
        message.photo = [SimpleNamespace(file_id=file_id)]
        self.photo_answers.append({"photo": photo, "kwargs": kwargs, "message_id": message.message_id})
        return message

    async def answer_voice(self, voice, **kwargs: object) -> SimpleNamespace:
        self.voice_attempts.append(voice)
        if self.fail_voice:
            raise RuntimeError("voice failed")
        if isinstance(voice, str) and voice in self.fail_voice_file_ids:
            raise RuntimeError("Bad Request: wrong file identifier/HTTP URL specified")
        message = SimpleNamespace(message_id=self._next_message_id)
        self._next_message_id += 1
        if isinstance(voice, str):
            file_id = voice
        else:
            file_id = f"uploaded-voice-{message.message_id}"
        message.voice = SimpleNamespace(file_id=file_id)
        self.voice_answers.append({"voice": voice, "kwargs": kwargs, "message_id": message.message_id})
        return message


class FakeTuplePhotoMessage(FakeMessage):
    async def answer_photo(self, photo, **kwargs: object) -> SimpleNamespace:
        self.photo_attempts.append(photo)
        if isinstance(photo, str) and photo in self.fail_photo_file_ids:
            raise RuntimeError("Bad Request: wrong file identifier/HTTP URL specified")
        message = SimpleNamespace(message_id=self._next_message_id)
        self._next_message_id += 1
        if isinstance(photo, str):
            file_id = photo
        else:
            file_id = f"uploaded-photo-{message.message_id}"
        message.photo = (SimpleNamespace(file_id=file_id),)
        self.photo_answers.append({"photo": photo, "kwargs": kwargs, "message_id": message.message_id})
        return message


class FakeCallback:
    def __init__(self, user: User, data: str, message: FakeMessage) -> None:
        self.from_user = user
        self.data = data
        self.message = message
        self.answered = False

    async def answer(self) -> None:
        self.answered = True


class FakeDialogManager:
    def __init__(self, user: User) -> None:
        self.event = SimpleNamespace(from_user=user, chat=SimpleNamespace(id=user.id))
        self.dialog_data: dict[str, object] = {}
        self.start_data = None
        self.start_calls: list[dict[str, object]] = []
        self.switch_calls: list[dict[str, object]] = []
        self.done_calls: list[dict[str, object]] = []

    async def start(self, state, mode=None, show_mode=None, data=None) -> None:
        self.start_data = data
        if data:
            self.dialog_data.update(data)
        self.start_calls.append({"state": state, "mode": mode, "show_mode": show_mode})

    async def switch_to(self, state, show_mode=None) -> None:
        self.switch_calls.append({"state": state, "show_mode": show_mode})

    async def done(self, result=None, show_mode=None) -> None:
        self.done_calls.append({"result": result, "show_mode": show_mode})

    async def update(self, data=None, **kwargs) -> None:
        if data:
            self.dialog_data.update(data)


def make_user(user_id: int, first_name: str) -> User:
    return User(id=user_id, is_bot=False, first_name=first_name, username=first_name.lower())


def setup_db(tmp_path: Path) -> None:
    db.DB_PATH = tmp_path / "training_handlers.sqlite3"
    db.init_db()


def seed_learning_items(item_count: int, *, user: User | None = None) -> User:
    teacher = user or make_user(499, "Teacher")
    db.save_user(teacher)
    family = create_family("Home", teacher.id)
    for index in range(item_count):
        lexeme_id = create_lexeme(f"word-{index + 1}")
        learning_item_id = create_family_learning_item(
            int(family["id"]),
            lexeme_id,
            f"text-{index + 1}",
        )
        create_learning_item_translation(learning_item_id, "ru", f"слово-{index + 1}")
    return teacher


def attach_primary_image(learning_item_id: int, image_path: Path) -> None:
    asset_id = create_asset("image", local_path=str(image_path))
    link_asset_to_learning_item(learning_item_id, asset_id, PRIMARY_IMAGE_ROLE)


def seed_family_parent_and_child() -> tuple[User, User, int]:
    parent = make_user(498, "Parent")
    child = make_user(497, "Child")
    db.save_user(parent)
    db.save_user(child)
    family = create_family("Home", parent.id)
    add_family_member(int(family["id"]), child.id)
    return parent, child, int(family["id"])


async def learn(message, dialog_manager=None):
    from englishbot.training import create_training_session_for_learning_items
    if get_active_training_session(message.from_user.id) is None:
        with db.get_connection() as connection:
            ids = [row[0] for row in connection.execute("SELECT id FROM learning_items ORDER BY id")]
        create_training_session_for_learning_items(message.from_user.id, ids)
    await learn_command(message, dialog_manager)


def set_stage(user_id, stage):
    session = get_active_training_session(user_id)
    with db.get_connection() as connection:
        connection.execute("UPDATE training_session_items SET current_stage = ? WHERE session_id = ?", (stage, int(session["id"])))


def _find_keyboard_index_by_label(keyboard, label: str) -> int:
    for index, row in enumerate(keyboard.inline_keyboard):
        if row[0].text == label:
            return index
    raise AssertionError(f"Option {label!r} not found")


def test_dialog_based_learn_starts_quiz_state_with_shared_tts_controls(
    tmp_path: Path,
    monkeypatch,
) -> None:
    setup_db(tmp_path)
    user = make_user(430, "Learner")
    seed_learning_items(3, user=user)
    message = FakeMessage(user)
    manager = FakeDialogManager(user)

    monkeypatch.setattr("englishbot.learner_training_dialog.is_tts_enabled", lambda: True)

    asyncio.run(learn(message, manager))
    view = asyncio.run(get_quiz_window_data(manager))

    assert manager.start_calls == [
        {
            "state": LearnerTrainingDialogSG.quiz,
            "mode": StartMode.RESET_STACK,
            "show_mode": ShowMode.SEND,
        }
    ]
    assert message.answers == [
        {
            "text": "Item 1/3\nDone 0/3\nStage: easy",
            "kwargs": {},
            "message_id": 1,
        }
    ]
    assert view["show_tts_controls"] is True
    assert view["listen_label"] == "🔊 Listen"
    assert view["voice_label"] == "🎤 Voice"
    assert view["screen_text"] == "слово-1"


def test_homework_quiz_dialog_uses_same_tts_control_block(
    tmp_path: Path,
    monkeypatch,
) -> None:
    setup_db(tmp_path)
    parent, child, family_id = seed_family_parent_and_child()
    assignment_id = create_family_homework_assignment(
        family_id,
        parent.id,
        child.id,
        [create_family_learning_item(family_id, create_lexeme("dialog-word"), "dialog-word")],
        title="Dialog homework",
    )
    create_learning_item_translation(1, "ru", "слово-1")
    start_assignment_training_session(child.id, f"family:{assignment_id}")
    message = FakeMessage(child)
    manager = FakeDialogManager(child)

    monkeypatch.setattr("englishbot.learner_training_dialog.is_tts_enabled", lambda: True)

    started = asyncio.run(start_training_dialog(message, manager, child.id))
    view = asyncio.run(get_quiz_window_data(manager))

    assert started is True
    assert view["show_tts_controls"] is True
    assert view["listen_label"] == "🔊 Listen"
    assert view["voice_label"] == "🎤 Voice"


def test_dialog_voice_selection_persists_and_listen_uses_selected_voice(
    tmp_path: Path,
    monkeypatch,
) -> None:
    setup_db(tmp_path)
    user = make_user(431, "Learner")
    seed_learning_items(1, user=user)
    message = FakeMessage(user)
    manager = FakeDialogManager(user)
    captured: dict[str, str] = {}

    class FakeClient:
        def fetch_voices(self):
            return TTSVoiceCatalog(
                default_voice_id="en_US_lessac",
                voices=(
                    TTSVoice(voice_id="en_US_lessac", label="Emma"),
                    TTSVoice(voice_id="en_GB_alan", label="Alan"),
                ),
            )

        def synthesize(self, *, text: str, voice_id: str) -> bytes:
            captured["text"] = text
            captured["voice_id"] = voice_id
            return b"ogg-bytes"

    monkeypatch.setattr("englishbot.training_handlers.build_tts_client", lambda: FakeClient())
    monkeypatch.setattr("englishbot.learner_training_dialog.build_tts_client", lambda: FakeClient())
    monkeypatch.setattr("englishbot.learner_training_dialog.is_tts_enabled", lambda: True)

    asyncio.run(learn(message, manager))
    voice_view = asyncio.run(get_voice_window_data(manager))
    assert "Choose pronunciation voice:" in voice_view["screen_text"]

    callback = FakeCallback(user, "voice", message)
    asyncio.run(_select_voice(callback, None, manager, "en_GB_alan"))
    asyncio.run(_listen_to_current_word(callback, None, manager))

    assert get_user_tts_voice_id(user.id) == "en_GB_alan"
    assert captured == {"text": "word-1", "voice_id": "en_GB_alan"}
    assert len(message.voice_answers) == 1
    # The word keeps the picked voice even after the listener's own voice changes.
    from englishbot.assets import get_learning_item_tts_voice_id
    from englishbot.user_profiles import set_user_tts_voice_id

    assert get_learning_item_tts_voice_id(1) == "en_GB_alan"
    set_user_tts_voice_id(user.id, "en_US_lessac")
    assert "Alan" in str(asyncio.run(get_voice_window_data(manager))["screen_text"])


def test_dialog_listen_failure_keeps_active_question(
    tmp_path: Path,
    monkeypatch,
) -> None:
    setup_db(tmp_path)
    user = make_user(432, "Learner")
    seed_learning_items(1, user=user)
    message = FakeMessage(user)
    manager = FakeDialogManager(user)

    class FakeClient:
        def fetch_voices(self):
            return TTSVoiceCatalog(
                default_voice_id="en_US_lessac",
                voices=(TTSVoice(voice_id="en_US_lessac", label="Emma"),),
            )

        def synthesize(self, *, text: str, voice_id: str) -> bytes:
            raise TTSUnavailableError("down")

    monkeypatch.setattr("englishbot.training_handlers.build_tts_client", lambda: FakeClient())
    monkeypatch.setattr("englishbot.learner_training_dialog.is_tts_enabled", lambda: True)

    asyncio.run(learn(message, manager))
    current_question = get_current_question(user.id)
    assert current_question is not None

    callback = FakeCallback(user, "listen", message)
    asyncio.run(_listen_to_current_word(callback, None, manager))

    assert get_current_question(user.id)["learning_item_id"] == current_question["learning_item_id"]
    assert message.answers[-1]["text"] == "Could not play audio right now. Please try again."


def test_dialog_answer_transition_cleans_up_previous_voice_message(
    tmp_path: Path,
    monkeypatch,
) -> None:
    setup_db(tmp_path)
    user = make_user(433, "Learner")
    seed_learning_items(3, user=user)
    message = FakeMessage(user)
    manager = FakeDialogManager(user)

    class FakeClient:
        def fetch_voices(self):
            return TTSVoiceCatalog(
                default_voice_id="en_US_lessac",
                voices=(TTSVoice(voice_id="en_US_lessac", label="Emma"),),
            )

        def synthesize(self, *, text: str, voice_id: str) -> bytes:
            return b"ogg-bytes"

    monkeypatch.setattr("englishbot.training_handlers.build_tts_client", lambda: FakeClient())
    monkeypatch.setattr("englishbot.learner_training_dialog.is_tts_enabled", lambda: True)

    asyncio.run(learn(message, manager))
    callback = FakeCallback(user, "listen", message)
    asyncio.run(_listen_to_current_word(callback, None, manager))
    session = get_active_training_session(user.id)
    assert session is not None
    assert session["voice_message_id"] == 2

    question = get_current_question(user.id)
    assert question is not None
    option_index = str(question["options"].index(question["expected_answer"]))
    asyncio.run(_submit_easy_answer(callback, None, manager, option_index))

    session = get_active_training_session(user.id)
    assert session is not None
    assert session["voice_message_id"] is None
    assert message.bot.deleted_messages[-1] == {"chat_id": user.id, "message_id": 2}


def test_learn_renders_one_progress_message_and_one_easy_question(tmp_path: Path) -> None:
    setup_db(tmp_path)
    user = make_user(401, "Learner")
    seed_learning_items(3, user=user)
    message = FakeMessage(user)

    asyncio.run(learn(message))

    assert [answer["text"] for answer in message.answers] == [
        "Item 1/3\nDone 0/3\nStage: easy",
        "слово-1",
    ]
    keyboard = message.answers[1]["kwargs"]["reply_markup"]
    assert keyboard is not None
    assert len(keyboard.inline_keyboard) == 3
    assert sum(len(row) for row in keyboard.inline_keyboard) == 3
    session = get_active_training_session(user.id)
    assert session is not None
    assert session["progress_message_id"] == 1
    assert session["current_question_message_id"] == 2


def test_learn_with_mini_app_offers_choice_and_resumes_session(tmp_path: Path, monkeypatch) -> None:
    setup_db(tmp_path)
    user = make_user(404, "Learner")
    seed_learning_items(3, user=user)
    monkeypatch.setenv("ENGLISHBOT_MINI_APP_URL", "https://example.test/mini-app")
    first_message = FakeMessage(user)
    asyncio.run(learn(first_message))
    first_session = get_active_training_session(user.id)
    assert first_session is not None
    assert first_message.answers[0]["text"] == "Choose a training mode:"
    assert first_message.answers[0]["kwargs"]["reply_markup"].inline_keyboard[0][0].web_app is not None
    second_message = FakeMessage(user)
    asyncio.run(learn(second_message))
    second_session = get_active_training_session(user.id)
    assert second_session is not None
    assert second_session["id"] == first_session["id"]
    assert second_message.answers[0]["text"] == "Choose a training mode:"


def test_old_telegram_button_is_stale_after_mini_app_answer(tmp_path: Path, monkeypatch) -> None:
    setup_db(tmp_path)
    user = make_user(405, "Learner")
    seed_learning_items(3, user=user)
    monkeypatch.setenv("ENGLISHBOT_MINI_APP_URL", "https://example.test/mini-app")
    from englishbot.mini_app import apply_action, question_token
    from englishbot.training_handlers import _build_easy_options_keyboard
    from englishbot.training import create_training_session
    create_training_session(user.id)
    question = get_current_question(user.id)
    keyboard = _build_easy_options_keyboard(question)
    stale_data = keyboard.inline_keyboard[0][0].callback_data
    apply_action(user.id, int(question["session_id"]), question_token(question), "easy", 0)
    before = get_current_question(user.id)
    callback = FakeCallback(user, stale_data, FakeMessage(user))
    asyncio.run(answer_training_easy(callback))
    after = get_current_question(user.id)
    assert after["question_version"] == before["question_version"]


def test_telegram_choice_uses_existing_session_and_dialog(tmp_path: Path, monkeypatch) -> None:
    setup_db(tmp_path)
    user = make_user(406, "Learner")
    seed_learning_items(3, user=user)
    monkeypatch.setenv("ENGLISHBOT_MINI_APP_URL", "https://example.test/mini-app")
    from englishbot.mini_app_handlers import choose_telegram_training
    from englishbot.training import create_training_session
    session_id = int(create_training_session(user.id)["session_id"])
    message = FakeMessage(user)
    callback = FakeCallback(user, f"mini:telegram:{session_id}", message)
    manager = FakeDialogManager(user)
    asyncio.run(choose_telegram_training(callback, manager))
    assert manager.start_calls[0]["state"] == LearnerTrainingDialogSG.quiz
    assert get_active_training_session(user.id)["id"] == session_id


def test_learn_renders_question_photo_when_learning_item_has_image(tmp_path: Path) -> None:
    setup_db(tmp_path)
    user = make_user(411, "Learner")
    seed_learning_items(3, user=user)
    image_path = tmp_path / "card-1.png"
    image_path.write_bytes(b"fake image")
    attach_primary_image(1, image_path)
    message = FakeMessage(user)

    asyncio.run(learn(message))

    assert [answer["text"] for answer in message.answers] == ["Item 1/3\nDone 0/3\nStage: easy"]
    assert len(message.photo_answers) == 1
    assert message.photo_answers[0]["kwargs"]["caption"] == "слово-1"
    keyboard = message.photo_answers[0]["kwargs"]["reply_markup"]
    assert keyboard is not None
    assert len(keyboard.inline_keyboard) == 3
    assert get_cached_telegram_file_id(1, TELEGRAM_MEDIA_KIND_PHOTO) == "uploaded-photo-2"


def test_learn_caches_question_photo_file_id_from_tuple_shaped_telegram_photo(
    tmp_path: Path,
) -> None:
    setup_db(tmp_path)
    user = make_user(422, "Learner")
    seed_learning_items(1, user=user)
    image_path = tmp_path / "card-1.png"
    image_path.write_bytes(b"fake image")
    attach_primary_image(1, image_path)
    message = FakeTuplePhotoMessage(user)

    asyncio.run(learn(message))

    assert get_cached_telegram_file_id(1, TELEGRAM_MEDIA_KIND_PHOTO) == "uploaded-photo-2"


def test_second_question_send_prefers_cached_telegram_photo_file_id(tmp_path: Path) -> None:
    setup_db(tmp_path)
    user = make_user(418, "Learner")
    seed_learning_items(1, user=user)
    image_path = tmp_path / "card-1.png"
    image_path.write_bytes(b"fake image")
    attach_primary_image(1, image_path)

    first_message = FakeMessage(user)
    asyncio.run(learn(first_message))
    cached_file_id = get_cached_telegram_file_id(1, TELEGRAM_MEDIA_KIND_PHOTO)
    assert cached_file_id == "uploaded-photo-2"

    second_message = FakeMessage(user)
    asyncio.run(learn(second_message))

    assert len(second_message.photo_answers) == 1
    assert second_message.photo_attempts[0] == "uploaded-photo-2"
    assert second_message.photo_answers[0]["photo"] == "uploaded-photo-2"


def test_invalid_cached_question_photo_file_id_retries_local_upload_and_refreshes_cache(
    tmp_path: Path,
) -> None:
    setup_db(tmp_path)
    user = make_user(419, "Learner")
    seed_learning_items(1, user=user)
    image_path = tmp_path / "card-1.png"
    image_path.write_bytes(b"fake image")
    attach_primary_image(1, image_path)
    cache_telegram_file_id(1, TELEGRAM_MEDIA_KIND_PHOTO, "stale-photo-file-id")

    message = FakeMessage(user)
    message.fail_photo_file_ids.add("stale-photo-file-id")
    asyncio.run(learn(message))

    assert message.photo_attempts[0] == "stale-photo-file-id"
    assert len(message.photo_answers) == 1
    assert message.photo_answers[0]["photo"].__class__.__name__ == "FSInputFile"
    assert get_cached_telegram_file_id(1, TELEGRAM_MEDIA_KIND_PHOTO) == "uploaded-photo-2"


def test_invalid_cached_photo_file_id_during_edit_replaces_message_and_refreshes_cache(
    tmp_path: Path,
) -> None:
    setup_db(tmp_path)
    user = make_user(420, "Learner")
    seed_learning_items(1, user=user)
    image_path = tmp_path / "card-1.png"
    image_path.write_bytes(b"fake image")
    attach_primary_image(1, image_path)
    first_message = FakeMessage(user)
    asyncio.run(learn(first_message))

    set_stage(user.id, "medium" if 2 == 2 else "hard")
    asyncio.run(render_started_training_session(first_message, user.id))
    cache_telegram_file_id(1, TELEGRAM_MEDIA_KIND_PHOTO, "stale-photo-file-id")

    session = get_active_training_session(user.id)
    assert session is not None
    first_message.message_id = int(session["current_question_message_id"])
    first_message.bot.fail_edit_media_file_ids.add("stale-photo-file-id")

    asyncio.run(
        answer_training_medium_add(
            FakeCallback(user, f"{TRAINING_MEDIUM_ADD_CALLBACK_PREFIX}0", first_message)
        )
    )

    assert first_message.bot.deleted_messages[-1] == {"chat_id": user.id, "message_id": 3}
    assert first_message.photo_answers[-1]["message_id"] == 4
    assert get_cached_telegram_file_id(1, TELEGRAM_MEDIA_KIND_PHOTO) == "uploaded-photo-4"


def test_invalid_question_image_falls_back_to_text_only_card(tmp_path: Path) -> None:
    setup_db(tmp_path)
    user = make_user(412, "Learner")
    seed_learning_items(3, user=user)
    attach_primary_image(1, tmp_path / "missing.png")
    message = FakeMessage(user)

    asyncio.run(learn(message))

    assert len(message.photo_answers) == 0
    assert message.answers[-1]["text"] == "слово-1"


def test_listen_button_is_added_to_training_question_when_tts_enabled(
    tmp_path: Path,
    monkeypatch,
) -> None:
    setup_db(tmp_path)
    user = make_user(423, "Learner")
    seed_learning_items(1, user=user)
    message = FakeMessage(user)
    monkeypatch.setattr("englishbot.training_handlers.is_tts_enabled", lambda: True)

    asyncio.run(learn(message))

    keyboard = message.answers[1]["kwargs"]["reply_markup"]
    assert keyboard.inline_keyboard[-1][0].text == "🔊 Listen"
    assert keyboard.inline_keyboard[-1][0].callback_data == TRAINING_LISTEN_CALLBACK


def test_listen_callback_sends_voice_for_current_expected_answer(tmp_path: Path, monkeypatch) -> None:
    setup_db(tmp_path)
    user = make_user(424, "Learner")
    seed_learning_items(1, user=user)
    message = FakeMessage(user)

    class FakeCatalog:
        def resolve_voice_id(self, preferred_voice_id: str | None) -> str:
            assert preferred_voice_id is None
            return "en_US_lessac"

    class FakeClient:
        def fetch_voices(self):
            return FakeCatalog()

        def synthesize(self, *, text: str, voice_id: str) -> bytes:
            assert text == "word-1"
            assert voice_id == "en_US_lessac"
            return b"ogg-bytes"

    monkeypatch.setattr("englishbot.training_handlers.is_tts_enabled", lambda: True)
    monkeypatch.setattr("englishbot.training_handlers.build_tts_client", lambda: FakeClient())
    asyncio.run(learn(message))

    asyncio.run(play_training_tts(FakeCallback(user, TRAINING_LISTEN_CALLBACK, message)))

    session = get_active_training_session(user.id)
    assert session is not None
    assert len(message.voice_answers) == 1
    assert message.voice_answers[0]["voice"].filename.endswith(".ogg")
    assert session["voice_message_id"] == 3
    # The voice is named on every listen; ids without a Kokoro name show as-is.
    assert "en_US_lessac" in str(message.voice_answers[0]["kwargs"]["caption"])
    variant = get_learning_item_tts_variant(
        1,
        voice_id="en_US_lessac",
        tts_model_key="internal-tts",
        source_text="word-1",
    )
    assert variant is not None
    assert get_cached_telegram_file_id(int(variant["asset_id"]), TELEGRAM_MEDIA_KIND_VOICE) == (
        "uploaded-voice-3"
    )


def test_second_listen_reuses_persisted_tts_variant_without_resynthesizing(
    tmp_path: Path,
    monkeypatch,
) -> None:
    setup_db(tmp_path)
    user = make_user(434, "Learner")
    seed_learning_items(1, user=user)
    message = FakeMessage(user)
    synthesize_calls: list[tuple[str, str]] = []

    class FakeCatalog:
        def resolve_voice_id(self, preferred_voice_id: str | None) -> str:
            return "en_US_lessac"

    class FakeClient:
        def fetch_voices(self):
            return FakeCatalog()

        def synthesize(self, *, text: str, voice_id: str) -> bytes:
            synthesize_calls.append((text, voice_id))
            return b"ogg-bytes"

    monkeypatch.setattr("englishbot.training_handlers.is_tts_enabled", lambda: True)
    monkeypatch.setattr("englishbot.training_handlers.build_tts_client", lambda: FakeClient())
    asyncio.run(learn(message))

    asyncio.run(play_training_tts(FakeCallback(user, TRAINING_LISTEN_CALLBACK, message)))
    asyncio.run(play_training_tts(FakeCallback(user, TRAINING_LISTEN_CALLBACK, message)))

    assert synthesize_calls == [("word-1", "en_US_lessac")]
    variant = get_learning_item_tts_variant(
        1,
        voice_id="en_US_lessac",
        tts_model_key="internal-tts",
        source_text="word-1",
    )
    assert variant is not None
    assert len(message.voice_answers) == 2
    assert message.voice_attempts[1] == "uploaded-voice-3"
    assert get_cached_telegram_file_id(int(variant["asset_id"]), TELEGRAM_MEDIA_KIND_VOICE) == (
        "uploaded-voice-3"
    )


def test_different_voice_ids_create_distinct_persisted_tts_variants(
    tmp_path: Path,
    monkeypatch,
) -> None:
    setup_db(tmp_path)
    user = make_user(435, "Learner")
    seed_learning_items(1, user=user)
    message = FakeMessage(user)

    class FakeCatalog:
        def __init__(self) -> None:
            self.next_voice_id = "en_US_lessac"

        def resolve_voice_id(self, preferred_voice_id: str | None) -> str:
            return self.next_voice_id

    catalog = FakeCatalog()

    class FakeClient:
        def fetch_voices(self):
            return catalog

        def synthesize(self, *, text: str, voice_id: str) -> bytes:
            return f"ogg-{voice_id}".encode("utf-8")

    monkeypatch.setattr("englishbot.training_handlers.is_tts_enabled", lambda: True)
    monkeypatch.setattr("englishbot.training_handlers.build_tts_client", lambda: FakeClient())
    asyncio.run(learn(message))

    asyncio.run(play_training_tts(FakeCallback(user, TRAINING_LISTEN_CALLBACK, message)))
    catalog.next_voice_id = "en_GB_alan"
    asyncio.run(play_training_tts(FakeCallback(user, TRAINING_LISTEN_CALLBACK, message)))

    first_variant = get_learning_item_tts_variant(
        1,
        voice_id="en_US_lessac",
        tts_model_key="internal-tts",
        source_text="word-1",
    )
    second_variant = get_learning_item_tts_variant(
        1,
        voice_id="en_GB_alan",
        tts_model_key="internal-tts",
        source_text="word-1",
    )
    assert first_variant is not None
    assert second_variant is not None
    assert first_variant["asset_id"] != second_variant["asset_id"]


def test_different_model_keys_create_distinct_persisted_tts_variants(
    tmp_path: Path,
    monkeypatch,
) -> None:
    setup_db(tmp_path)
    user = make_user(436, "Learner")
    seed_learning_items(1, user=user)
    message = FakeMessage(user)

    class FakeCatalog:
        def resolve_voice_id(self, preferred_voice_id: str | None) -> str:
            return "en_US_lessac"

    class FakeClient:
        def __init__(self, model_key: str) -> None:
            self.model_key = model_key

        def fetch_voices(self):
            return FakeCatalog()

        def synthesize(self, *, text: str, voice_id: str) -> bytes:
            return f"{self.model_key}:{voice_id}".encode("utf-8")

    clients = iter([FakeClient("internal-tts-v1"), FakeClient("internal-tts-v2")])
    monkeypatch.setattr("englishbot.training_handlers.is_tts_enabled", lambda: True)
    monkeypatch.setattr("englishbot.training_handlers.build_tts_client", lambda: next(clients))
    asyncio.run(learn(message))

    asyncio.run(play_training_tts(FakeCallback(user, TRAINING_LISTEN_CALLBACK, message)))
    asyncio.run(play_training_tts(FakeCallback(user, TRAINING_LISTEN_CALLBACK, message)))

    first_variant = get_learning_item_tts_variant(
        1,
        voice_id="en_US_lessac",
        tts_model_key="internal-tts-v1",
        source_text="word-1",
    )
    second_variant = get_learning_item_tts_variant(
        1,
        voice_id="en_US_lessac",
        tts_model_key="internal-tts-v2",
        source_text="word-1",
    )
    assert first_variant is not None
    assert second_variant is not None
    assert first_variant["asset_id"] != second_variant["asset_id"]


def test_changed_source_text_creates_safe_tts_variant_miss(
    tmp_path: Path,
    monkeypatch,
) -> None:
    setup_db(tmp_path)
    user = make_user(437, "Learner")
    seed_learning_items(1, user=user)
    message = FakeMessage(user)
    synthesize_calls: list[str] = []

    class FakeCatalog:
        def resolve_voice_id(self, preferred_voice_id: str | None) -> str:
            return "en_US_lessac"

    class FakeClient:
        def fetch_voices(self):
            return FakeCatalog()

        def synthesize(self, *, text: str, voice_id: str) -> bytes:
            synthesize_calls.append(text)
            return text.encode("utf-8")

    monkeypatch.setattr("englishbot.training_handlers.is_tts_enabled", lambda: True)
    monkeypatch.setattr("englishbot.training_handlers.build_tts_client", lambda: FakeClient())
    asyncio.run(learn(message))
    asyncio.run(play_training_tts(FakeCallback(user, TRAINING_LISTEN_CALLBACK, message)))

    with db.get_connection() as connection:
        connection.execute(
            """
            UPDATE lexemes
            SET lemma = ?, updated_at = ?
            WHERE id = 1
            """,
            ("word-1-new", db.utc_now()),
        )

    current_question = get_current_question(user.id)
    assert current_question is not None
    assert current_question["expected_answer"] == "word-1"

    with db.get_connection() as connection:
        connection.execute(
            """
            UPDATE training_sessions
            SET status = ?, updated_at = ?
            WHERE telegram_user_id = ?
            """,
            ("completed", db.utc_now(), user.id),
        )

    restart_message = FakeMessage(user)
    asyncio.run(learn(restart_message))
    restarted_question = get_current_question(user.id)
    assert restarted_question is not None
    assert restarted_question["expected_answer"] == "word-1-new"

    asyncio.run(play_training_tts(FakeCallback(user, TRAINING_LISTEN_CALLBACK, restart_message)))

    assert synthesize_calls == ["word-1", "word-1-new"]
    old_variant = get_learning_item_tts_variant(
        1,
        voice_id="en_US_lessac",
        tts_model_key="internal-tts",
        source_text="word-1",
    )
    new_variant = get_learning_item_tts_variant(
        1,
        voice_id="en_US_lessac",
        tts_model_key="internal-tts",
        source_text="word-1-new",
    )
    assert old_variant is not None
    assert new_variant is not None
    assert old_variant["asset_id"] != new_variant["asset_id"]


def test_stale_cached_tts_voice_file_id_falls_back_to_local_upload_and_refreshes_cache(
    tmp_path: Path,
    monkeypatch,
) -> None:
    setup_db(tmp_path)
    user = make_user(438, "Learner")
    seed_learning_items(1, user=user)
    first_message = FakeMessage(user)

    class FakeCatalog:
        def resolve_voice_id(self, preferred_voice_id: str | None) -> str:
            return "en_US_lessac"

    class FakeClient:
        def fetch_voices(self):
            return FakeCatalog()

        def synthesize(self, *, text: str, voice_id: str) -> bytes:
            return b"ogg-bytes"

    monkeypatch.setattr("englishbot.training_handlers.is_tts_enabled", lambda: True)
    monkeypatch.setattr("englishbot.training_handlers.build_tts_client", lambda: FakeClient())
    asyncio.run(learn(first_message))
    asyncio.run(play_training_tts(FakeCallback(user, TRAINING_LISTEN_CALLBACK, first_message)))

    variant = get_learning_item_tts_variant(
        1,
        voice_id="en_US_lessac",
        tts_model_key="internal-tts",
        source_text="word-1",
    )
    assert variant is not None
    asset_id = int(variant["asset_id"])
    cache_telegram_file_id(asset_id, TELEGRAM_MEDIA_KIND_VOICE, "stale-voice-file-id")

    second_message = FakeMessage(user)
    second_message.fail_voice_file_ids.add("stale-voice-file-id")
    asyncio.run(play_training_tts(FakeCallback(user, TRAINING_LISTEN_CALLBACK, second_message)))

    assert second_message.voice_attempts[0] == "stale-voice-file-id"
    assert second_message.voice_answers[0]["voice"].filename.endswith(".ogg")
    assert get_cached_telegram_file_id(asset_id, TELEGRAM_MEDIA_KIND_VOICE) == "uploaded-voice-1"


def test_next_training_question_deletes_previous_tts_voice_message(tmp_path: Path, monkeypatch) -> None:
    setup_db(tmp_path)
    user = make_user(426, "Learner")
    seed_learning_items(3, user=user)
    message = FakeMessage(user)

    class FakeCatalog:
        def resolve_voice_id(self, preferred_voice_id: str | None) -> str:
            return "en_US_lessac"

    class FakeClient:
        def fetch_voices(self):
            return FakeCatalog()

        def synthesize(self, *, text: str, voice_id: str) -> bytes:
            return b"ogg-bytes"

    monkeypatch.setattr("englishbot.training_handlers.is_tts_enabled", lambda: True)
    monkeypatch.setattr("englishbot.training_handlers.build_tts_client", lambda: FakeClient())
    asyncio.run(learn(message))
    asyncio.run(play_training_tts(FakeCallback(user, TRAINING_LISTEN_CALLBACK, message)))

    question = get_current_question(user.id)
    assert question is not None
    keyboard = message.answers[1]["kwargs"]["reply_markup"]
    correct_index = _find_keyboard_index_by_label(keyboard, str(question["expected_answer"]))
    asyncio.run(answer_training_easy(FakeCallback(user, f"{TRAINING_EASY_CALLBACK_PREFIX}{correct_index}", message)))

    session = get_active_training_session(user.id)
    assert session is not None
    assert {"chat_id": user.id, "message_id": 3} in message.bot.deleted_messages
    assert session["voice_message_id"] is None


def test_listen_callback_fails_closed_when_tts_unavailable(tmp_path: Path, monkeypatch) -> None:
    setup_db(tmp_path)
    user = make_user(425, "Learner")
    seed_learning_items(1, user=user)
    message = FakeMessage(user)

    class FakeClient:
        def fetch_voices(self):
            raise RuntimeError("tts down")

    monkeypatch.setattr("englishbot.training_handlers.is_tts_enabled", lambda: True)
    monkeypatch.setattr("englishbot.training_handlers.build_tts_client", lambda: FakeClient())
    asyncio.run(learn(message))

    asyncio.run(play_training_tts(FakeCallback(user, TRAINING_LISTEN_CALLBACK, message)))

    assert len(message.voice_answers) == 0
    assert message.answers[-1]["text"] == "Could not play audio right now. Please try again."


def test_telegram_photo_cache_table_stays_separate_from_assets_and_supports_future_media_kinds(
    tmp_path: Path,
) -> None:
    setup_db(tmp_path)
    user = make_user(421, "Teacher")
    seed_learning_items(1, user=user)
    image_path = tmp_path / "card-1.png"
    image_path.write_bytes(b"fake image")
    attach_primary_image(1, image_path)
    cache_telegram_file_id(1, TELEGRAM_MEDIA_KIND_PHOTO, "photo-file-id")
    cache_telegram_file_id(1, TELEGRAM_MEDIA_KIND_AUDIO, "audio-file-id")
    cache_telegram_file_id(1, TELEGRAM_MEDIA_KIND_VOICE, "voice-file-id")

    with sqlite3.connect(db.DB_PATH) as connection:
        asset_columns = {
            row[1] for row in connection.execute("PRAGMA table_info(assets)").fetchall()
        }
        cache_rows = connection.execute(
            """
            SELECT telegram_media_kind, telegram_file_id
            FROM telegram_asset_file_cache
            WHERE asset_id = 1
            ORDER BY telegram_media_kind
            """
        ).fetchall()

    assert "telegram_file_id" not in asset_columns
    assert "file_id" not in asset_columns
    assert [(row[0], row[1]) for row in cache_rows] == [
        ("audio", "audio-file-id"),
        ("photo", "photo-file-id"),
        ("voice", "voice-file-id"),
    ]


def test_tts_variant_table_stays_separate_from_learning_items_and_telegram_cache(
    tmp_path: Path,
    monkeypatch,
) -> None:
    setup_db(tmp_path)
    user = make_user(439, "Learner")
    seed_learning_items(1, user=user)
    message = FakeMessage(user)

    class FakeCatalog:
        def resolve_voice_id(self, preferred_voice_id: str | None) -> str:
            return "en_US_lessac"

    class FakeClient:
        model_key = "internal-tts-v1"

        def fetch_voices(self):
            return FakeCatalog()

        def synthesize(self, *, text: str, voice_id: str) -> bytes:
            return b"ogg-bytes"

    monkeypatch.setattr("englishbot.training_handlers.is_tts_enabled", lambda: True)
    monkeypatch.setattr("englishbot.training_handlers.build_tts_client", lambda: FakeClient())
    asyncio.run(learn(message))
    asyncio.run(play_training_tts(FakeCallback(user, TRAINING_LISTEN_CALLBACK, message)))

    with sqlite3.connect(db.DB_PATH) as connection:
        learning_item_columns = {
            row[1] for row in connection.execute("PRAGMA table_info(learning_items)").fetchall()
        }
        variant_columns = {
            row[1]
            for row in connection.execute(
                "PRAGMA table_info(learning_item_tts_variants)"
            ).fetchall()
        }
        variant_rows = connection.execute(
            """
            SELECT learning_item_id, voice_id, tts_model_key, source_text
            FROM learning_item_tts_variants
            """
        ).fetchall()

    assert "voice_asset_id" not in learning_item_columns
    assert "telegram_file_id" not in learning_item_columns
    assert {"learning_item_id", "asset_id", "voice_id", "tts_model_key", "source_text_hash"}.issubset(
        variant_columns
    )
    assert [tuple(row) for row in variant_rows] == [
        (1, "en_US_lessac", "internal-tts-v1", "word-1")
    ]


def test_easy_callback_delegates_selected_option_to_training_logic(tmp_path: Path, monkeypatch) -> None:
    setup_db(tmp_path)
    user = make_user(402, "Learner")
    message = FakeMessage(user)
    callback = FakeCallback(user, f"{TRAINING_EASY_CALLBACK_PREFIX}1", message)
    captured: dict[str, object] = {}

    monkeypatch.setattr(
        "englishbot.training_handlers.get_current_question",
        lambda user_id: {
            "session_id": 7,
            "prompt": "слово",
            "options": ["alpha", "beta", "gamma"],
        },
    )
    monkeypatch.setattr(
        "englishbot.training_handlers.get_active_training_session",
        lambda user_id: {
            "id": 7,
            "progress_message_id": None,
            "current_question_message_id": None,
            "voice_message_id": None,
        },
    )

    def fake_submit_training_answer(user_id: int, answer_text: str) -> dict[str, object]:
        captured["user_id"] = user_id
        captured["answer_text"] = answer_text
        return {
            "is_correct": True,
            "expected_answer": "beta",
            "status": "completed",
            "summary": {"total_questions": 1, "correct_answers": 1},
            "total_questions": 1,
        }

    monkeypatch.setattr(
        "englishbot.training_handlers.submit_training_answer",
        fake_submit_training_answer,
    )
    monkeypatch.setattr(
        "englishbot.training_handlers.set_training_session_progress_message_id",
        lambda session_id, message_id: None,
    )
    monkeypatch.setattr(
        "englishbot.training_handlers.set_training_session_current_question_message_id",
        lambda session_id, message_id: None,
    )

    asyncio.run(answer_training_easy(callback))

    assert callback.answered is True
    assert captured == {"user_id": user.id, "answer_text": "beta"}


def test_easy_callback_reuses_progress_message_and_replaces_question_message(tmp_path: Path) -> None:
    setup_db(tmp_path)
    user = make_user(403, "Learner")
    seed_learning_items(3, user=user)
    message = FakeMessage(user)

    asyncio.run(learn(message))

    keyboard = message.answers[1]["kwargs"]["reply_markup"]
    correct_index = _find_keyboard_index_by_label(keyboard, "word-1")
    callback = FakeCallback(user, f"{TRAINING_EASY_CALLBACK_PREFIX}{correct_index}", message)

    asyncio.run(answer_training_easy(callback))

    session = get_active_training_session(user.id)
    assert session is not None
    assert session["progress_message_id"] == 1
    assert session["current_question_message_id"] == 2
    assert message.bot.edited_messages[0] == {
        "chat_id": user.id,
        "message_id": 1,
        "text": "Item 2/3\nDone 1/3\nStage: easy",
        "reply_markup": None,
    }
    assert message.bot.edited_messages[1]["message_id"] == 2
    assert message.bot.edited_messages[1]["text"] == "Correct.\nслово-2"
    assert message.bot.deleted_messages == []
    assert len(message.bot.edited_messages) == 2


def test_easy_callback_image_to_image_updates_question_photo_in_place(tmp_path: Path) -> None:
    setup_db(tmp_path)
    user = make_user(413, "Learner")
    seed_learning_items(3, user=user)
    for index in range(2):
        image_path = tmp_path / f"card-{index}.png"
        image_path.write_bytes(b"fake image")
        attach_primary_image(index + 1, image_path)
    message = FakeMessage(user)

    asyncio.run(learn(message))

    keyboard = message.photo_answers[0]["kwargs"]["reply_markup"]
    correct_index = _find_keyboard_index_by_label(keyboard, "word-1")
    callback = FakeCallback(user, f"{TRAINING_EASY_CALLBACK_PREFIX}{correct_index}", message)

    asyncio.run(answer_training_easy(callback))

    session = get_active_training_session(user.id)
    assert session is not None
    assert session["current_question_message_id"] == 2
    assert len(message.photo_answers) == 1
    assert message.bot.deleted_messages == []
    assert message.bot.edited_media[-1]["message_id"] == 2
    assert message.bot.edited_media[-1]["media"].caption == "Correct.\nслово-2"
    assert message.bot.edited_media[-1]["media"].media.__class__.__name__ == "FSInputFile"
    assert get_cached_telegram_file_id(2, TELEGRAM_MEDIA_KIND_PHOTO) == "edited-photo-2"

    asyncio.run(render_started_training_session(message, user.id))

    assert message.photo_attempts[-1] == "edited-photo-2"
    assert message.photo_answers[-1]["photo"] == "edited-photo-2"


def test_easy_callback_no_image_to_image_replaces_text_question_with_photo(tmp_path: Path) -> None:
    setup_db(tmp_path)
    user = make_user(414, "Learner")
    seed_learning_items(3, user=user)
    image_path = tmp_path / "card-2.png"
    image_path.write_bytes(b"fake image")
    attach_primary_image(2, image_path)
    message = FakeMessage(user)

    asyncio.run(learn(message))

    keyboard = message.answers[1]["kwargs"]["reply_markup"]
    correct_index = _find_keyboard_index_by_label(keyboard, "word-1")
    callback = FakeCallback(user, f"{TRAINING_EASY_CALLBACK_PREFIX}{correct_index}", message)

    asyncio.run(answer_training_easy(callback))

    session = get_active_training_session(user.id)
    assert session is not None
    assert session["current_question_message_id"] == 3
    assert message.bot.deleted_messages == [{"chat_id": user.id, "message_id": 2}]
    assert len(message.photo_answers) == 1
    assert message.photo_answers[-1]["message_id"] == 3
    assert message.photo_answers[-1]["kwargs"]["caption"] == "Correct.\nслово-2"


def test_easy_callback_image_to_no_image_replaces_photo_question_with_text(tmp_path: Path) -> None:
    setup_db(tmp_path)
    user = make_user(415, "Learner")
    seed_learning_items(3, user=user)
    image_path = tmp_path / "card-1.png"
    image_path.write_bytes(b"fake image")
    attach_primary_image(1, image_path)
    message = FakeMessage(user)

    asyncio.run(learn(message))

    keyboard = message.photo_answers[0]["kwargs"]["reply_markup"]
    correct_index = _find_keyboard_index_by_label(keyboard, "word-1")
    callback = FakeCallback(user, f"{TRAINING_EASY_CALLBACK_PREFIX}{correct_index}", message)

    asyncio.run(answer_training_easy(callback))

    session = get_active_training_session(user.id)
    assert session is not None
    assert session["current_question_message_id"] == 3
    assert message.bot.deleted_messages == [{"chat_id": user.id, "message_id": 2}]
    assert message.answers[-1]["message_id"] == 3
    assert message.answers[-1]["text"] == "Correct.\nслово-2"


def test_question_deletion_failures_are_tolerated_safely(tmp_path: Path) -> None:
    setup_db(tmp_path)
    user = make_user(404, "Learner")
    seed_learning_items(3, user=user)
    message = FakeMessage(user)

    asyncio.run(learn(message))
    message.bot.fail_delete = True

    keyboard = message.answers[1]["kwargs"]["reply_markup"]
    correct_index = _find_keyboard_index_by_label(keyboard, "word-1")
    callback = FakeCallback(user, f"{TRAINING_EASY_CALLBACK_PREFIX}{correct_index}", message)

    asyncio.run(answer_training_easy(callback))

    session = get_active_training_session(user.id)
    assert session is not None
    assert session["current_question_message_id"] == 2
    assert message.answers[-1]["message_id"] == 2


def test_text_answers_are_ignored_for_medium_stage(tmp_path: Path) -> None:
    setup_db(tmp_path)
    user = make_user(405, "Learner")
    seed_learning_items(1, user=user)
    message = FakeMessage(user)

    asyncio.run(learn(message))
    set_stage(user.id, "medium" if 2 == 2 else "hard")

    medium_answer = FakeMessage(user, text="word-1", bot=message.bot)
    medium_answer._next_message_id = message._next_message_id
    asyncio.run(answer_training_question(medium_answer))

    assert medium_answer.answers == []


def test_medium_callbacks_assemble_and_remove_letters(tmp_path: Path) -> None:
    setup_db(tmp_path)
    user = make_user(409, "Learner")
    seed_learning_items(1, user=user)
    message = FakeMessage(user)

    asyncio.run(learn(message))
    set_stage(user.id, "medium" if 2 == 2 else "hard")
    asyncio.run(render_started_training_session(message, user.id))

    session = get_active_training_session(user.id)
    assert session is not None
    message.message_id = int(session["current_question_message_id"])
    question = get_current_question(user.id)
    assert question is not None
    jumbled_letters = str(question["jumbled_letters"])
    first_letter_index = 0
    callback = FakeCallback(user, f"{TRAINING_MEDIUM_ADD_CALLBACK_PREFIX}{first_letter_index}", message)

    asyncio.run(answer_training_medium_add(callback))

    assert callback.answered is True
    assert "Answer: " in message.bot.edited_messages[-1]["text"]
    
    # Check keyboard layout stability: selected letter becomes placeholder
    edited = message.bot.edited_messages[-1]
    reply_markup = edited["reply_markup"]
    assert reply_markup is not None
    keyboard = reply_markup.inline_keyboard
    letter_buttons = []
    for row in keyboard[:-1]:  # exclude backspace/check row
        for btn in row:
            if (btn.callback_data and btn.callback_data.startswith(TRAINING_MEDIUM_ADD_CALLBACK_PREFIX)) or btn.text == "·":
                letter_buttons.append(btn)
    assert len(letter_buttons) == len(jumbled_letters)
    # First letter should be placeholder
    assert letter_buttons[0].text == "·"
    assert letter_buttons[0].callback_data == "placeholder"
    
    asyncio.run(answer_training_medium_backspace(FakeCallback(user, TRAINING_MEDIUM_BACKSPACE_CALLBACK, message)))
    assert "_ _ _ _ _ _" in message.bot.edited_messages[-1]["text"]
    
    # Check keyboard after backspace: letter restored
    edited2 = message.bot.edited_messages[-1]
    reply_markup2 = edited2["reply_markup"]
    assert reply_markup2 is not None
    keyboard2 = reply_markup2.inline_keyboard
    letter_buttons2 = []
    for row in keyboard2[:-1]:
        for btn in row:
            if (btn.callback_data and btn.callback_data.startswith(TRAINING_MEDIUM_ADD_CALLBACK_PREFIX)) or btn.text == "·":
                letter_buttons2.append(btn)
    assert len(letter_buttons2) == len(jumbled_letters)
    # First letter should be restored
    assert letter_buttons2[0].text == jumbled_letters[0]
    assert letter_buttons2[0].callback_data == f"{TRAINING_MEDIUM_ADD_CALLBACK_PREFIX}0"


def test_medium_question_with_image_updates_photo_caption_and_keyboard(tmp_path: Path) -> None:
    setup_db(tmp_path)
    user = make_user(416, "Learner")
    seed_learning_items(1, user=user)
    image_path = tmp_path / "medium-card.png"
    image_path.write_bytes(b"fake image")
    attach_primary_image(1, image_path)
    message = FakeMessage(user)

    asyncio.run(learn(message))
    set_stage(user.id, "medium" if 2 == 2 else "hard")
    asyncio.run(render_started_training_session(message, user.id))

    session = get_active_training_session(user.id)
    assert session is not None
    message.message_id = int(session["current_question_message_id"])
    question = get_current_question(user.id)
    assert question is not None

    asyncio.run(
        answer_training_medium_add(
            FakeCallback(user, f"{TRAINING_MEDIUM_ADD_CALLBACK_PREFIX}0", message)
        )
    )

    assert message.bot.edited_media[-1]["message_id"] == int(session["current_question_message_id"])
    assert "Answer: " in message.bot.edited_media[-1]["media"].caption
    assert message.bot.edited_media[-1]["reply_markup"] is not None


def test_medium_check_uses_assembled_answer_and_advances(tmp_path: Path) -> None:
    setup_db(tmp_path)
    user = make_user(410, "Learner")
    seed_learning_items(1, user=user)
    message = FakeMessage(user)

    asyncio.run(learn(message))
    set_stage(user.id, "medium" if 2 == 2 else "hard")
    asyncio.run(render_started_training_session(message, user.id))
    session = get_active_training_session(user.id)
    assert session is not None
    message.message_id = int(session["current_question_message_id"])
    question = get_current_question(user.id)
    assert question is not None
    remaining_indexes = list(enumerate(str(question["jumbled_letters"])))
    for character in str(question["expected_answer"]):
        for position, candidate in remaining_indexes:
            if candidate == character:
                asyncio.run(
                    answer_training_medium_add(
                        FakeCallback(user, f"{TRAINING_MEDIUM_ADD_CALLBACK_PREFIX}{position}", message)
                    )
                )
                remaining_indexes.remove((position, candidate))
                break

    asyncio.run(answer_training_medium_check(FakeCallback(user, TRAINING_MEDIUM_CHECK_CALLBACK, message)))

    updated_question = get_current_question(user.id)
    assert updated_question is None


def test_homework_medium_check_completion_shows_summary(tmp_path: Path) -> None:
    setup_db(tmp_path)
    parent, child, family_id = seed_family_parent_and_child()
    lexeme_id = create_lexeme("always")
    learning_item_id = create_family_learning_item(family_id, lexeme_id, "always")
    create_learning_item_translation(learning_item_id, "ru", "всегда")
    assignment_id = create_family_homework_assignment(
        family_id,
        parent.id,
        child.id,
        [learning_item_id],
        title="Always homework",
    )
    start_assignment_training_session(child.id, f"family:{assignment_id}")
    message = FakeMessage(child)

    asyncio.run(render_started_training_session(message, child.id))
    set_stage(child.id, "hard")
    asyncio.run(render_started_training_session(message, child.id))

    session = get_active_training_session(child.id)
    assert session is not None
    message.message_id = int(session["current_question_message_id"])
    session = get_active_training_session(child.id)
    assert session is not None
    message.message_id = int(session["current_question_message_id"])
    asyncio.run(answer_training_hard_skip(FakeCallback(child, TRAINING_HARD_SKIP_CALLBACK, message)))

    session = get_active_training_session(child.id)
    assert session is not None
    message.message_id = int(session["current_question_message_id"])
    question = get_current_question(child.id)
    assert question is not None
    assert question["current_stage"] == "medium"
    remaining_indexes = list(enumerate(str(question["jumbled_letters"])))
    for character in str(question["expected_answer"]):
        for position, candidate in remaining_indexes:
            if candidate == character:
                asyncio.run(
                    answer_training_medium_add(
                        FakeCallback(child, f"{TRAINING_MEDIUM_ADD_CALLBACK_PREFIX}{position}", message)
                    )
                )
                remaining_indexes.remove((position, candidate))
                break

    asyncio.run(answer_training_medium_check(FakeCallback(child, TRAINING_MEDIUM_CHECK_CALLBACK, message)))

    assert get_active_training_session(child.id) is None
    assert message.answers[-1]["text"] == (
        'Correct.\nAlways homework\nCompleted: 1/1\nRepeat later: 0\nWith help: 1'
    )


def test_medium_stage_with_space_in_answer_does_not_expose_space_as_selectable_letter(
    tmp_path: Path,
) -> None:
    setup_db(tmp_path)
    user = make_user(423, "Learner")
    teacher = user
    db.save_user(teacher)
    family = create_family("Home", teacher.id)
    lexeme_id = create_lexeme("action figure")
    learning_item_id = create_family_learning_item(
        int(family["id"]),
        lexeme_id,
        "action figure",
    )
    create_learning_item_translation(learning_item_id, "ru", "фигурка")
    message = FakeMessage(user)

    asyncio.run(learn(message))
    set_stage(user.id, "medium" if 2 == 2 else "hard")
    asyncio.run(render_started_training_session(message, user.id))

    question = get_current_question(user.id)
    assert question is not None
    assert question["exercise_type"] == "jumbled_letters"
    assert " " not in str(question["jumbled_letters"])
    assert question["medium_answer_mask"].count("_") == len("actionfigure")

    remaining_indexes = list(enumerate(str(question["jumbled_letters"])))
    for character in "actionfigure":
        for position, candidate in remaining_indexes:
            if candidate == character:
                asyncio.run(
                    answer_training_medium_add(
                        FakeCallback(user, f"{TRAINING_MEDIUM_ADD_CALLBACK_PREFIX}{position}", message)
                    )
                )
                remaining_indexes.remove((position, candidate))
                break

    completed_question = get_current_question(user.id)
    assert completed_question is not None
    assert completed_question["medium_answer"] == "actionfigure"
    assert completed_question["medium_answer_mask"].replace(" ", "") == "actionfigure"


def test_medium_check_with_space_in_answer_treats_space_as_auto_filled(
    tmp_path: Path,
) -> None:
    setup_db(tmp_path)
    user = make_user(424, "Learner")
    db.save_user(user)
    family = create_family("Home", user.id)
    lexeme_id = create_lexeme("action figure")
    learning_item_id = create_family_learning_item(
        int(family["id"]),
        lexeme_id,
        "action figure",
    )
    create_learning_item_translation(learning_item_id, "ru", "фигурка")
    message = FakeMessage(user)

    asyncio.run(learn(message))
    set_stage(user.id, "medium" if 2 == 2 else "hard")
    asyncio.run(render_started_training_session(message, user.id))
    session = get_active_training_session(user.id)
    assert session is not None
    message.message_id = int(session["current_question_message_id"])
    question = get_current_question(user.id)
    assert question is not None

    remaining_indexes = list(enumerate(str(question["jumbled_letters"])))
    for character in "actionfigure":
        for position, candidate in remaining_indexes:
            if candidate == character:
                asyncio.run(
                    answer_training_medium_add(
                        FakeCallback(user, f"{TRAINING_MEDIUM_ADD_CALLBACK_PREFIX}{position}", message)
                    )
                )
                remaining_indexes.remove((position, candidate))
                break

    asyncio.run(answer_training_medium_check(FakeCallback(user, TRAINING_MEDIUM_CHECK_CALLBACK, message)))

    updated_question = get_current_question(user.id)
    assert updated_question is None


def test_text_answers_render_hint_and_first_letter_for_hard_stage(tmp_path: Path) -> None:
    setup_db(tmp_path)
    user = make_user(406, "Learner")
    seed_learning_items(1, user=user)
    start_message = FakeMessage(user)

    from englishbot.training import create_training_session_for_learning_items
    create_training_session_for_learning_items(user.id, [1], training_mode="hard")
    asyncio.run(learn(start_message))

    assert "Hint: слово-1" in start_message.answers[-1]["text"]
    assert "First letter: w" in start_message.answers[-1]["text"]


def test_hard_stage_with_image_keeps_photo_question_card_and_skip_keyboard(tmp_path: Path) -> None:
    setup_db(tmp_path)
    user = make_user(417, "Learner")
    seed_learning_items(1, user=user)
    image_path = tmp_path / "hard-card.png"
    image_path.write_bytes(b"fake image")
    attach_primary_image(1, image_path)
    start_message = FakeMessage(user)

    asyncio.run(learn(start_message))
    set_stage(user.id, "medium" if 4 == 2 else "hard")
    asyncio.run(render_started_training_session(start_message, user.id))

    assert len(start_message.photo_answers) >= 2
    hard_card = start_message.photo_answers[-1]
    assert "Hint: слово-1" in hard_card["kwargs"]["caption"]
    assert "First letter: w" in hard_card["kwargs"]["caption"]
    keyboard = hard_card["kwargs"]["reply_markup"]
    assert keyboard is not None
    assert keyboard.inline_keyboard[0][0].callback_data == TRAINING_HARD_SKIP_CALLBACK


def test_session_completion_sends_summary_and_stops_question_rendering(tmp_path: Path) -> None:
    setup_db(tmp_path)
    user = make_user(408, "Learner")
    seed_learning_items(1, user=user)
    start_message = FakeMessage(user)

    asyncio.run(learn(start_message))

    set_stage(user.id, "medium" if 4 == 2 else "hard")
    session = get_active_training_session(user.id)
    assert session is not None
    start_message.message_id = int(session["current_question_message_id"])
    answer = FakeMessage(user, text="word-1", bot=start_message.bot)
    asyncio.run(answer_training_question(answer))

    assert get_active_training_session(user.id) is None
    assert answer.answers[-1]["text"] == "Correct.\nPractice\nCompleted: 1/1\nRepeat later: 0\nWith help: 0"
    assert start_message.bot.edited_messages[-1]["text"] == "Item 1/1\nDone 1/1\nStage: completed"
    assert start_message.bot.deleted_messages == [
        {"chat_id": user.id, "message_id": 2},
        {"chat_id": user.id, "message_id": 1},
    ]


def test_learn_renders_hint_prompt_from_persisted_hint_language(tmp_path: Path) -> None:
    setup_db(tmp_path)
    user = make_user(407, "Learner")
    seed_learning_items(3, user=user)
    set_user_hint_language(user.id, "bg")
    create_learning_item_translation(1, "bg", "дума-1")
    message = FakeMessage(user)

    asyncio.run(learn(message))

    assert message.answers[1]["text"] == "дума-1"


def test_homework_completion_uses_homework_specific_summary(tmp_path: Path) -> None:
    setup_db(tmp_path)
    parent, child, family_id = seed_family_parent_and_child()
    lexeme_id = create_lexeme("homework-word")
    learning_item_id = create_family_learning_item(family_id, lexeme_id, "homework-word")
    create_learning_item_translation(learning_item_id, "ru", "домашка")
    assignment_id = create_family_homework_assignment(
        family_id,
        parent.id,
        child.id,
        [learning_item_id],
        title="Homework set",
    )
    start_assignment_training_session(child.id, f"family:{assignment_id}")
    start_message = FakeMessage(child)
    asyncio.run(render_started_training_session(start_message, child.id))

    set_stage(child.id, "medium" if 4 == 2 else "hard")
    session = get_active_training_session(child.id)
    assert session is not None
    answer_message = FakeMessage(child, text="homework-word", bot=start_message.bot)
    answer_message.message_id = int(session["current_question_message_id"])
    asyncio.run(answer_training_question(answer_message))

    assert answer_message.answers[-1]["text"] == (
        'Correct.\nHomework set\nCompleted: 1/1\nRepeat later: 0\nWith help: 0'
    )
    assert start_message.bot.deleted_messages == [
        {"chat_id": child.id, "message_id": 2},
        {"chat_id": child.id, "message_id": 1},
    ]


def test_homework_hard_skip_returns_same_word_to_normal_flow(tmp_path: Path) -> None:
    setup_db(tmp_path)
    parent, child, family_id = seed_family_parent_and_child()
    lexeme_id = create_lexeme("homework-skip")
    learning_item_id = create_family_learning_item(family_id, lexeme_id, "homework-skip")
    create_learning_item_translation(learning_item_id, "ru", "пропуск")
    assignment_id = create_family_homework_assignment(
        family_id,
        parent.id,
        child.id,
        [learning_item_id],
        title="Homework skip",
    )
    start_assignment_training_session(child.id, f"family:{assignment_id}")
    start_message = FakeMessage(child)
    asyncio.run(render_started_training_session(start_message, child.id))

    set_stage(child.id, "medium" if 4 == 2 else "hard")
    session = get_active_training_session(child.id)
    assert session is not None
    start_message.message_id = int(session["current_question_message_id"])
    callback = FakeCallback(child, TRAINING_HARD_SKIP_CALLBACK, start_message)

    asyncio.run(answer_training_hard_skip(callback))

    active_session = get_active_training_session(child.id)
    next_question = get_current_question(child.id)

    assert active_session is not None
    assert next_question is not None
    assert next_question["current_stage"] == "medium"
    assert next_question["can_skip_hard"] is False
    assert active_session["correct_answers"] == 0


def test_homework_start_renders_one_progress_photo_and_one_question(tmp_path: Path) -> None:
    setup_db(tmp_path)
    parent, child, family_id = seed_family_parent_and_child()
    lexeme_id = create_lexeme("homework-word-family")
    learning_item_id = create_family_learning_item(family_id, lexeme_id, "homework-word")
    create_learning_item_translation(learning_item_id, "ru", "домашка")
    assignment_id = create_family_homework_assignment(
        family_id,
        parent.id,
        child.id,
        [learning_item_id],
        title="Homework set",
    )
    start_assignment_training_session(child.id, f"family:{assignment_id}")
    start_message = FakeMessage(child)

    asyncio.run(render_started_training_session(start_message, child.id))

    session = get_active_training_session(child.id)
    assert session is not None
    assert len(start_message.photo_answers) == 1
    assert len(start_message.answers) == 1
    assert session["progress_message_id"] == 1
    assert session["current_question_message_id"] == 2


def test_homework_progress_photo_updates_in_place_after_answer(tmp_path: Path) -> None:
    setup_db(tmp_path)
    parent, child, family_id = seed_family_parent_and_child()
    learning_item_ids: list[int] = []
    for index in range(3):
        lexeme_id = create_lexeme(f"homework-word-{index}")
        learning_item_id = create_family_learning_item(
            family_id,
            lexeme_id,
            f"homework-word-{index}",
        )
        create_learning_item_translation(learning_item_id, "ru", f"домашка-{index}")
        learning_item_ids.append(learning_item_id)
    assignment_id = create_family_homework_assignment(
        family_id,
        parent.id,
        child.id,
        learning_item_ids,
        title="Homework set",
    )
    start_assignment_training_session(child.id, f"family:{assignment_id}")
    start_message = FakeMessage(child)

    asyncio.run(render_started_training_session(start_message, child.id))

    keyboard = start_message.answers[0]["kwargs"]["reply_markup"]
    correct_answer = str(get_current_question(child.id)["expected_answer"])
    correct_index = _find_keyboard_index_by_label(keyboard, correct_answer)
    callback = FakeCallback(child, f"{TRAINING_EASY_CALLBACK_PREFIX}{correct_index}", start_message)

    asyncio.run(answer_training_easy(callback))

    session = get_active_training_session(child.id)
    assert session is not None
    assert len(start_message.photo_answers) == 1
    assert len(start_message.bot.edited_media) == 1
    assert start_message.bot.edited_media[0]["chat_id"] == child.id
    assert start_message.bot.edited_media[0]["message_id"] == 1
    assert session["progress_message_id"] == 1


def test_homework_progress_photo_not_modified_does_not_send_new_message(tmp_path: Path) -> None:
    setup_db(tmp_path)
    parent, child, family_id = seed_family_parent_and_child()
    learning_item_ids: list[int] = []
    for index in range(3):
        lexeme_id = create_lexeme(f"homework-word-{index}")
        learning_item_id = create_family_learning_item(
            family_id,
            lexeme_id,
            f"homework-word-{index}",
        )
        create_learning_item_translation(learning_item_id, "ru", f"домашка-{index}")
        learning_item_ids.append(learning_item_id)
    assignment_id = create_family_homework_assignment(
        family_id,
        parent.id,
        child.id,
        learning_item_ids,
        title="Homework set",
    )
    start_assignment_training_session(child.id, f"family:{assignment_id}")
    start_message = FakeMessage(child)

    asyncio.run(render_started_training_session(start_message, child.id))
    start_message.bot.fail_edit_media_message = "Bad Request: message is not modified"
    keyboard = start_message.answers[0]["kwargs"]["reply_markup"]
    correct_answer = str(get_current_question(child.id)["expected_answer"])
    correct_index = _find_keyboard_index_by_label(keyboard, correct_answer)

    asyncio.run(answer_training_easy(FakeCallback(child, f"{TRAINING_EASY_CALLBACK_PREFIX}{correct_index}", start_message)))

    session = get_active_training_session(child.id)
    assert session is not None
    assert len(start_message.photo_answers) == 1
    assert session["progress_message_id"] == 1


def test_learn_opens_mode_choice_without_creating_session(tmp_path):
    setup_db(tmp_path)
    user = seed_learning_items(3)
    message = FakeMessage(user)
    manager = FakeDialogManager(user)
    asyncio.run(learn_command(message, manager))
    assert manager.start_calls[0]["state"] == LearnerTrainingDialogSG.mode
    assert get_active_training_session(user.id) is None
    from englishbot.learner_training_dialog import get_mode_window_data, _choose_training_mode
    assert len(asyncio.run(get_mode_window_data(manager))["mode_items"]) == 3
    asyncio.run(_choose_training_mode(FakeCallback(user, "", message), None, manager, "hard"))
    assert get_current_question(user.id)["current_stage"] == "hard"
    assert manager.switch_calls[-1]["state"] == LearnerTrainingDialogSG.quiz


def test_fallback_mode_selection_starts_medium_session(tmp_path):
    setup_db(tmp_path)
    user = seed_learning_items(3)
    message = FakeMessage(user)
    asyncio.run(learn_command(message))
    assert get_active_training_session(user.id) is None
    keyboard = message.answers[0]["kwargs"]["reply_markup"]
    from englishbot.training_handlers import choose_training_mode
    asyncio.run(choose_training_mode(FakeCallback(user, keyboard.inline_keyboard[1][0].callback_data, message)))
    assert get_current_question(user.id)["current_stage"] == "medium"


def test_mode_choice_handles_topic_archived_after_picker_opened(tmp_path):
    setup_db(tmp_path)
    user = seed_learning_items(3)
    from englishbot.families import create_family_topic, get_user_family, replace_topic_items
    from englishbot.learner_training_dialog import start_training_mode_dialog, _choose_training_mode
    topic_id = create_family_topic(int(get_user_family(user.id)["id"]), "test", "Test")
    replace_topic_items(topic_id, [1, 2, 3])
    message = FakeMessage(user)
    manager = FakeDialogManager(user)
    asyncio.run(start_training_mode_dialog(message, manager, topic_id))
    with db.get_connection() as connection:
        connection.execute("UPDATE topics SET is_archived = 1 WHERE id = ?", (topic_id,))
    callback = SimpleNamespace(from_user=user, message=message)
    answers = []
    async def answer(text):
        answers.append(text)
    callback.answer = answer
    asyncio.run(_choose_training_mode(callback, None, manager, "medium"))
    assert answers
    assert get_active_training_session(user.id) is None
