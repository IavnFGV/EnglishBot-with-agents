from aiogram import Bot, Dispatcher, Router
from aiogram.fsm.storage.memory import MemoryStorage

from .audit import InteractionLoggingMiddleware, OutgoingLoggingMiddleware
from .config import load_config


# Checked before `router`, whose handler order depends on module import order.
# For flows that take plain messages which the training would read as answers.
priority_router = Router()
router = Router()
dispatcher = Dispatcher(storage=MemoryStorage())
dispatcher.update.outer_middleware(InteractionLoggingMiddleware())
dispatcher.include_router(priority_router)
dispatcher.include_router(router)


def build_bot() -> Bot:
    token = load_config()
    bot = Bot(token=token)
    bot.session.middleware(OutgoingLoggingMiddleware())
    return bot
