import os
import logging
from pathlib import Path
from urllib.parse import urlsplit

from dotenv import load_dotenv


DEFAULT_TTS_TIMEOUT_SECONDS = 15.0
DEFAULT_TTS_MODEL_KEY = "internal-tts"
DEFAULT_ENV_PATH = Path(".env")
DEFAULT_INFRA_RUNTIME_ENV_PATH = Path("/srv/services/englishbot/infra-runtime.env")
# Free OpenRouter models tried in order; ":free" variants never charge the account.
DEFAULT_AI_MODELS = ("particle-ai/particle-1:free", "nvidia/nemotron-3.5-super-vl:free")


def load_environment() -> None:
    load_dotenv(dotenv_path=DEFAULT_ENV_PATH)
    load_dotenv(dotenv_path=DEFAULT_INFRA_RUNTIME_ENV_PATH, override=True)


def load_config() -> str:
    token = os.getenv("TELEGRAM_BOT_TOKEN")

    if not token:
        raise RuntimeError(
            "TELEGRAM_BOT_TOKEN is not set. Add it to the environment or a .env file."
        )

    return token


def get_owner_telegram_user_id() -> int | None:
    raw_value = os.getenv("ENGLISHBOT_OWNER_TELEGRAM_USER_ID")
    if raw_value is None or not raw_value.strip():
        return None
    try:
        return int(raw_value)
    except ValueError as exc:
        raise RuntimeError(
            "ENGLISHBOT_OWNER_TELEGRAM_USER_ID must be an integer Telegram user id."
        ) from exc


def get_tts_base_url() -> str | None:
    raw_value = os.getenv("ENGLISHBOT_TTS_BASE_URL")
    if raw_value is None:
        return None
    normalized = raw_value.strip().rstrip("/")
    if not normalized:
        return None
    return normalized


def get_tts_timeout_seconds() -> float:
    raw_value = os.getenv("ENGLISHBOT_TTS_TIMEOUT_SECONDS")
    if raw_value is None or not raw_value.strip():
        return DEFAULT_TTS_TIMEOUT_SECONDS
    try:
        timeout_seconds = float(raw_value)
    except ValueError:
        return DEFAULT_TTS_TIMEOUT_SECONDS
    if timeout_seconds <= 0:
        return DEFAULT_TTS_TIMEOUT_SECONDS
    return timeout_seconds


def get_tts_model_key() -> str:
    raw_value = os.getenv("ENGLISHBOT_TTS_MODEL_KEY")
    if raw_value is None:
        return DEFAULT_TTS_MODEL_KEY
    normalized = raw_value.strip()
    if not normalized:
        return DEFAULT_TTS_MODEL_KEY
    return normalized


def get_infra_static_base_url() -> str | None:
    raw_value = os.getenv("INFRA_STATIC_BASE_URL")
    if raw_value is None:
        return None
    normalized = raw_value.strip().rstrip("/")
    if not normalized:
        return None
    return normalized


def get_mini_app_url() -> str | None:
    value = (os.getenv("ENGLISHBOT_MINI_APP_URL") or "").strip()
    if not value:
        return None
    try:
        parsed = urlsplit(value)
        valid = parsed.scheme == "https" and bool(parsed.hostname) and parsed.path.rstrip("/") == "/mini-app"
    except ValueError:
        valid = False
    if not valid:
        logging.getLogger(__name__).warning("Mini App URL is invalid; Telegram training remains available")
        return None
    return value.rstrip("/")


def get_openrouter_api_key() -> str | None:
    value = (os.getenv("ENGLISHBOT_OPENROUTER_API_KEY") or "").strip()
    return value or None


def get_ai_models() -> list[str]:
    raw_value = os.getenv("ENGLISHBOT_AI_MODELS")
    if raw_value is None or not raw_value.strip():
        return list(DEFAULT_AI_MODELS)
    return [model.strip() for model in raw_value.split(",") if model.strip()]


def get_heroine_dir() -> Path | None:
    """Folder shared with the optional heroine artist container; unset disables the feature."""
    value = (os.getenv("ENGLISHBOT_HEROINE_DIR") or "").strip()
    return Path(value) if value else None


def get_report_hub_url() -> str | None:
    """Base address of Report Hub: https, or plain http only for a container on the same Docker network."""
    value = (os.getenv("ENGLISHBOT_REPORT_HUB_URL") or "").strip().rstrip("/")
    if not value:
        return None
    try:
        parsed = urlsplit(value)
        host = parsed.hostname or ""
        internal = "." not in host or host == "127.0.0.1"
        valid = (
            bool(host)
            and parsed.username is None
            and not parsed.path
            and not parsed.query
            and not parsed.fragment
            and (parsed.scheme == "https" or (parsed.scheme == "http" and internal))
        )
    except ValueError:
        valid = False
    if not valid:
        logging.getLogger(__name__).warning("Report Hub URL is invalid; /feedback stays off")
        return None
    return value


def get_report_hub_token() -> str | None:
    value = (os.getenv("ENGLISHBOT_REPORT_HUB_TOKEN") or "").strip()
    if not value:
        return None
    if not (value.isascii() and value.isprintable() and " " not in value):
        logging.getLogger(__name__).warning("Report Hub token has invalid characters; /feedback stays off")
        return None
    return value
