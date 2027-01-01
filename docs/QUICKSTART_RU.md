# Быстрый старт NLBot

NLBot — самостоятельный Telegram-бот записи на услуги. Конфигурация в репозитории вымышленная.

## Проверить без токенов

Python 3.12:

```bash
python -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python examples/offline_demo.py
python scripts/run_tests.py
```

В Windows вместо `source` используй `.venv\Scripts\activate`. Демо вызывает реальный парсер и вычисление слотов, но не отправляет сообщения, не создаёт запись и не обращается к Telegram/Google/LLM. Интеграционные проверки PostgreSQL в автономном наборе пропускаются.

## Запуск своего бота в Docker Compose

1. Скопируй `.env.example` в `.env` и укажи токен от @BotFather. Не коммить этот файл.
2. В `knowledge.md` замени демонстрационные имена, контакты, Telegram ID и расписание, включая доступные даты. По умолчанию внешние Google Calendar и LLM не требуются.
3. Выполни:

```bash
docker compose --profile bot up -d --build
docker compose --profile bot logs -f bot
```

Бот запустится в long polling; PostgreSQL и Redis будут доступны только на локальном интерфейсе хоста. Для того же токена останови другие активные экземпляры бота. Контент монтируется с хоста, данные хранятся в именованных volumes.

Остановка: `docker compose --profile bot down`. Не добавляй `-v`, если нужно сохранить данные. Эта конфигурация предназначена для локального тестирования, не для публичного сервера с демонстрационными паролями.

Дополнительные инструкции по конфигурации: [CLONE_GUIDE.md](../CLONE_GUIDE.md).
