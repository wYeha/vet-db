# Производственный запуск VetAI

Образ собирает Vue в отдельной стадии и запускает FastAPI; встроенный фронт
не требует Vite. Внешний агентский API — отдельный entrypoint того же образа.
Публичный сервер в рамках этой работы не размещается.

## Docker

1. Подготовить `data/index.db` и `data/vectors.db` штатными скриптами.
2. Заполнить локальный `backend/.env` (не входит в образ/Git). Если используете
   корневой `.env`, задать `VETAI_ENV_FILE=.env` для Compose.
3. Предоставить пользователю контейнера UID 10001 запись в каталог `data` для
   истории, бюджетов и доступа проектов. Файлы index/vectors монтируются read-only.
4. Выполнить `docker compose build`, затем `docker compose up -d`.

UI: http://127.0.0.1:8011/#/hybrid ; внешний API: http://127.0.0.1:8012/docs .
Порты привязаны к loopback. Убедитесь, что локальные dev-процессы эти порты
не занимают. Другие программы не останавливать.

Для сетевого доступа оператор настраивает HTTPS reverse proxy к agent-api.
UI/history/admin не публиковать как внешний API. Подробнее: `EXTERNAL_API.md`.
Каждый процесс использует общие файлы бюджетов и API-квот в примонтированном data.
С SQLite/WAL нужен локальный диск одного хоста; несколько машин с независимыми
копиями ledger не разделяют бюджет и потребуют общего серверного хранилища.

Создание проекта внутри запущенного контейнера:

```sh
docker compose exec agent-api python manage_api.py create --name example-project --output-file /app/data/example-key.local
```

Передать приватный файл ключа уполномоченному владельцу проекта отдельно от Git.
Для корректных ссылок задать VETAI_PUBLIC_API_BASE_URL и VETAI_READER_BASE_URL.

## Без Docker

```sh
cd frontend
npm ci
npm run build
cd ../backend
python -m uvicorn app.main:app --host 127.0.0.1 --port 8011 --workers 2
```

В другом процессе из backend:

```sh
python -m uvicorn app.external_main:app --host 127.0.0.1 --port 8012 --workers 2
```

Бюджет LLM, embeddings, reranker и квоты проектов сохраняются в отдельных
SQLite и учитываются всеми workers. Перезапуск не обнуляет расходы.
Дневные пределы относятся к оценкам в ledger, не гарантируют фактическую
сумму счёта провайдера; RouterAI также сохраняет свой независимый потолок.

## Обновление данных

Перед миграцией или пересборкой остановить процессы приложения и сохранить
SQLite backup index/history/API store/ledger. История и budgets не пересобираются
из S3. Индекс можно восстановить из S3, аннотаций и локального импорта ссылок;
векторы должны соответствовать текстовому fingerprint. Проверить integrity,
счётчики и готовность векторов, затем запустить сервисы и проверить health.
Непроверенные источники/неоднозначные ссылки не добавлять догадкой.

Основа конфигурации: официальные руководства
[FastAPI containers](https://fastapi.tiangolo.com/deployment/docker/) и
[Docker multi-stage](https://docs.docker.com/build/building/multi-stage/).
