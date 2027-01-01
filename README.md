# NLBot — open-source appointment booking bot

A self-hosted Telegram booking bot for independent service businesses: let clients request appointments in chat, and let staff manage availability, prices and reminders from the same bot.

**Try it without a Telegram token:** the offline demo runs real parsing and scheduling code on fictional fixtures. [Русский быстрый старт](docs/QUICKSTART_RU.md).

## Why NLBot?

- **Flexible chat booking:** deterministic parsing for common Russian-language requests; optional OpenAI-compatible LLM fallback.
- **Booking integrity:** PostgreSQL owns appointment slots; the application is designed around hold expiration and database conflict constraints, rather than treating an external calendar as the source of truth.
- **Staff tools:** manage availability, vacations, monthly schedules, price categories and appointments. Client and staff reminders have distinct timings.
- **Self-hosted and configurable:** content, services, staff and schedule data live in `knowledge.md`; optional Redis, Google Calendar and LLM integrations.
- **Transparent public edition:** MIT-licensed source, demo business configuration, and 32 offline regression scripts. It is an evolving implementation, not a hosted service or a promise of production readiness.

NLBot began as a booking system for a real service-business workflow. The public edition is anonymized and contains no production configuration, data backups or original audio recordings.

## Offline demo

![Offline terminal demo of real parser and schedule functions](docs/offline-demo.gif)

The demo is an actual local run with fictional inputs. It does not send Telegram messages or create appointments. The current conversational parser is primarily Russian-language; English documentation does not imply English conversational coverage.

```bash
python -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python examples/offline_demo.py
python scripts/run_tests.py
```

On Windows use `.venv\Scripts\activate` instead of `source`.

## Run your own bot with Docker Compose

Requires Docker Engine with Docker Compose and your own Telegram bot token from @BotFather.

1. Copy `.env.example` to `.env`, then set `BOT_TOKEN`. Keep the file private.
2. Edit `knowledge.md` with your own fictional test configuration first: services, staff Telegram IDs, dates and available slots. Leave calendar/LLM integrations disabled until configured.
3. Start the local stack:

```bash
docker compose --profile bot up -d --build
docker compose --profile bot logs -f bot
```

The optional `bot` profile launches NLBot, PostgreSQL and Redis. The bot uses long polling and does not expose a public HTTP port. Database ports bind to loopback; demo database credentials are not for public production deployments. Stop any other instance using the same token.

The image intentionally does not contain your business configuration or credentials. Compose mounts `knowledge.md` read-only and stores database/cache/application state in named volumes. Stop with `docker compose --profile bot down` (omit `-v` to retain data).

For a manual Python installation, see the [configuration guide](CLONE_GUIDE.md).

## Architecture

```mermaid
flowchart LR
  T[Telegram] --> B[NLBot]
  B --> P[Deterministic parser]
  P -. optional fallback .-> L[LLM]
  B --> R[Redis dialog state]
  B --> D[(PostgreSQL appointments)]
  D --> O[Outbox worker]
  O -. optional projection .-> G[Google Calendar]
  B --> S[(SQLite local CRM)]
```

PostgreSQL is the authoritative booking store in the recommended configuration. Calendar synchronization is an optional projection. Without PostgreSQL, the fallback SQLite/Calendar mode is supported by legacy code but does not provide equivalent database-level concurrency guarantees. Without an LLM key, common requests can be parsed without a model.

Python 3.12 · pyTelegramBotAPI · Flask · SQLAlchemy · Alembic · PostgreSQL · Redis · APScheduler.

## Tests and development

`python scripts/run_tests.py` runs every regression script in a separate process with temporary SQLite state and live credentials removed. It reports skipped integration checks; passing this suite is **not** equivalent to integration-testing live PostgreSQL, Google Calendar or Telegram.

- [Contribution guide](CONTRIBUTING.md)
- [Security and vulnerability reporting](SECURITY.md)
- [Code map](NAVIGATION.md)
- [Change history](CHANGELOG.md)
- [Russian quickstart](docs/QUICKSTART_RU.md)

## Help improve NLBot

Feedback from developers and small service businesses is especially useful:

- Was the local setup straightforward?
- Which scheduling rules or integration are missing?
- What behavior is difficult to customize?

Open an issue using fictional examples. If the project is useful to you, consider starring it so you can follow future releases. Contributions and independent deployment feedback are welcome.

## License

[MIT](LICENSE).
