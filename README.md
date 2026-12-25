# EnglishBot

EnglishBot is the second version of a Telegram bot for learning English. It is a Python application built around Telegram as the primary UI, with SQLite as the runtime source of truth for content, progress, homework, and media metadata.

## Why this version exists

The first version worked, but too many concerns lived in one place. Application logic, deployment steps, and VPS-specific infrastructure decisions were mixed together in the same bot repository. That was manageable at first, but it made the project harder to reason about and harder to change safely.

This version exists to separate those concerns. The shared VPS layer now lives in a different repository, while this repository focuses on the bot itself: learning flows, content editing, persistence, and Telegram-facing behavior.

It was also a rewrite experiment. A large part of the restructuring was done with an agent-assisted workflow, not to automate judgment away, but to make the rewrite more explicit and easier to review.

## What it does

- Learner practice through `/learn`
- Topic-based learning through `/topics`
- Personal homework flow through `/homework`
- Family-shared learning content and assignments
- Dictionary editing in a Telegram Mini App web editor (with an older in-chat editor as fallback)
- Turning forwarded tutor homework into a reviewed word list and homework, with an optional free OpenRouter model drafting it
- Optional pronunciation playback through an external TTS service
- Optional messages to the developer with screenshots through `/feedback`

## Writing to the developer

`/feedback` lets anyone in the family report a problem or an idea, in words, with up to 5 pictures, or both. The bot is used by a child, so:

- the bot first shows exactly what will be sent, and nothing leaves the bot until "Send" is pressed;
- it warns that the developer will see the pictures and asks to check them for anything personal;
- the report holds only that text, those pictures, the bot version, and the time. The bot adds no names, Telegram ids, words, answers, or logs;
- pictures are re-encoded first, which removes photo metadata such as coordinates;
- if the server is busy or unreachable, the message is kept and can be sent again; if the server refuses a picture, the text goes without it and the bot says so.

Messages go to [Report Hub](https://github.com/IavnFGV/report-hub). Without its address and token the command is off and absent from the menu.

## Architecture

At a high level, this is still one application process. Telegram is the UI surface, `aiogram` handles bot transport, domain logic stays inside focused Python modules, and SQLite stores runtime state. Content is edited in a small web editor opened inside Telegram rather than a separate admin app.

The split from the first version is mostly about boundaries:

- this repository contains the EnglishBot application
- shared VPS, reverse proxy, HTTPS, WireGuard, and deployment support live in `infra-vps`
- the bot keeps local runtime data and assets, while deployment wiring stays outside the app code

```mermaid
flowchart TD
    U[Telegram user] --> TG[Telegram Bot API]
    TG --> B[EnglishBot application]
    B --> DB[SQLite]
    B --> AS[Local assets]
    B -. optional .-> TTS[External TTS service]
    B -. optional .-> OR[OpenRouter free models]
    B -. optional .-> RH[Report Hub]
    INFRA[infra-vps / VPS infrastructure] --> B
```

## Agent-assisted rewrite

The rewrite used a simple three-role workflow:

- `architect` for shaping the direction of the rewrite
- `coder` for implementation
- `complexity guard` for pushing back on unnecessary abstraction and scope growth

The point was not to pretend the agents guarantee correctness. They were used as structured assistants for implementation, review, and iteration. The per-step prompt history from that rewrite was removed from the tree to keep it lean; it remains in git history and in the `v1.0-full` tag.

In practice, the most useful part of the setup was the `complexity guard`. It helped keep a personal project from drifting into avoidable architecture and tooling overhead during a large rewrite.

## Tech stack

- Python 3.12
- `aiogram`
- `aiogram-dialog`
- SQLite via the Python standard library
- `Pillow`
- Docker Compose
- GitHub Actions

## Running locally

Minimal local setup appears to be:

```bash
pip install -r requirements.txt
cp .env.example .env
```

Set `TELEGRAM_BOT_TOKEN` in `.env`, then run:

```bash
python -m englishbot
```

Optional local configuration in `.env` includes:

- `ENGLISHBOT_OWNER_TELEGRAM_USER_ID` for owner-managed local access
- `ENGLISHBOT_TTS_BASE_URL` if you want TTS enabled
- `ENGLISHBOT_MINI_APP_URL` for the learner Mini App and the dictionary web editor
- `ENGLISHBOT_OPENROUTER_API_KEY` for AI drafting of forwarded homework
- `ENGLISHBOT_REPORT_HUB_URL` and `ENGLISHBOT_REPORT_HUB_TOKEN` (both) for `/feedback`

## Lessons learned

- Separating application code from VPS and deployment concerns makes even a personal project easier to change.
- SQLite is a good fit when the product is one service and operational simplicity matters more than theoretical flexibility.
- Telegram can support richer flows than a command-and-reply bot, but only if UI state is treated carefully.
- Agent-assisted coding is more useful when the roles are explicit and the rewrite history is documented.
- A dedicated “complexity guard” is a practical way to keep a rewrite from becoming an architecture exercise.

## Related repositories

- [`infra-vps`](https://github.com/IavnFGV/infra-vps) contains the shared VPS infrastructure layer: reverse proxy, HTTPS, WireGuard, and deployment support.
- This repository contains the EnglishBot application itself.
