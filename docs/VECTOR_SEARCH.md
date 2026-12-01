# Векторный поиск

Экран «Гибрид» (`/#/hybrid`) отправляет `mode="hybrid"` в `POST /api/chat`.
Он выбирает главы по онтологии и объединяет векторное и полнотекстовое
ранжирование внутри них. Флаг `ONTOLOGY_USE_VECTORS` управляет тем же уточнением
на обычной вкладке «Онтология». Для отдельного экрана этот флаг не нужен.
При сбое векторной части экран показывает выдачу онтологии с предупреждением.

Незакрытые вопросы и критерии их закрытия:
[VECTOR_TECH_DEBT.md](VECTOR_TECH_DEBT.md). Они не меняют принятые настройки поиска.

Для воспроизводимой проверки сохранённых embedding-запросов без обращений к API:

```bash
python ingest/evaluate_vectors.py --queries data/vector-dumps/query-embeddings.json --output data/vector-quality.json
```

Вход — JSON-массив записей `{q, embedding, variant?}`. Отчёт сохраняет выдачу,
покрытие и время локального поиска для ручной проверки.

Передайте `--judgments путь.json`, чтобы посчитать метрики по экспертной
разметке. Пример формата с условными вопросами и номерами страниц:

```json
[
  {"q": "positive example", "label": "positive", "relevant_pages": [{"source_id": 7, "page_index": 0}]},
  {"q": "negative example", "label": "negative", "relevant_pages": []}
]
```

Строка `q` должна точно совпадать с сохранённым вопросом. Одна разметка
применяется ко всем его вариантам. `page_index` начинается с нуля.
`--limit` задаёт k. Recall@k делит число найденных эталонных страниц на
число всех размеченных релевантных страниц, включая страницы без вектора.
MRR@k усредняет обратный ранг первого попадания по положительным вопросам.
Метка `negative` означает, что эксперт подтвердил отсутствие релевантных
страниц в корпусе. `negative_hit_rate` показывает долю таких вопросов, по
которым поиск всё же вернул хотя бы одну страницу. Отчёт считает эту долю
отдельно для каждого варианта. Неполное векторное покрытие может снижать
достижимый Recall@k. Вопросы без разметки получают `UNKNOWN`. При нулевом знаменателе
метрика равна `null`. Результаты относятся к предоставленной разметке.

Самостоятельный экран `/vector` возвращает фрагменты книг и статей со ссылками
на страницы. Он вызывает только embeddings, не chat completion, не извлекает
ключевые слова моделью и не записывает историю. Выводов модели по тексту нет.
Препараты, изображения и бинарные pg_dump не входят в этот корпус; прежний FTS
препаратов остаётся доступным.

## Контракт runtime

`POST /api/vector-search`:

```json
{"q": "синоним заболевания", "limit": 20, "source_id": 7}
```

`q` обрезается по краям, должен содержать 1–2000 символов. `limit`: 1–50.
`source_id` необязателен, положительный ID текущего индекса. Поле называется
`q`, согласно уточнению задания runtime (ранняя версия плана использовала `query`).

Ответ содержит `hits`, `retrieval: "vector"`, `corpus_id`, `partial_coverage`,
`degraded` и `status: "ready" | "partial"`. Каждый hit содержит `chunk_id`,
`source_id`, `source_title`, нулевой `page_index`, `snippet`, `cosine_score` и
`mapping_method`. Фронт показывает номер страницы +1, ссылка сохраняет нулевой
индекс. Сходство — косинус, больше лучше; это не доказательство релевантности.
Несколько чанков одной страницы дают один hit, лучший чанк. Порядок при равенстве
косинусов определяется `chunk_id`. Сниппет берётся из исходного чанка, обрезается
до 700 символов и проходит `html.escape`; экран выводит его текстовыми узлами Vue.
Привязка обозначает страницу источника, а не точное положение всего чанка.

Ошибки имеют безопасные `detail`, машинный `code`, `degraded: true`,
`status: "unavailable"`. HTTP: 422 — ввод; 503 — выключено/нет настроек/индекса,
повреждённый или устаревший индекс; 429 — бюджет или rate limit провайдера;
502 — сеть или несовместимый ответ провайдера. Тело ошибки провайдера, ключи,
URL и запрос пользователя не включаются в эти сообщения.

До API проверяются feature flag, пригодность локального индекса, fingerprint,
конфигурация и кандидаты. Пустой корректный фильтр возвращает пустые hits без API.
Health не вызывает сеть: `vector_enabled`, `vector_configured`,
`vector_index_ready`, `vector_status`. Готовность индекса проверяется лениво;
первое обращение к health при включённой фиче может загрузить матрицу.

## Артефакт

`VECTOR_DB_PATH` указывает на SQLite `vectors.db`. `meta(key,value)` содержит
строковые `schema_version=1`, `model=qwen/qwen3-embedding-4b`, `dimension=2560`,
`dtype=<f4`, `corpus_id`, `index_fingerprint`, manifest/report JSON и
`partial_coverage`. Таблица `chunks`:

```text
chunk_id, source_document_id, content, chunk_number, raw_page_number,
source_id, source_slug, page_index, mapping_status, mapping_method,
mapping_evidence, embedding BLOB
```

Importer также хранит `documents` и `inputs` для provenance. Runtime выбирает
только `mapping_status='mapped' AND embedding IS NOT NULL`. Проверяет реальные
ключи pages, соответствие source_id/slug, содержимое и каждый BLOB: ровно 2560
конечных float32 little-endian чисел, ненулевая норма. Загружает одну нормированную
contiguous float32 NumPy-матрицу и неизменяемые метаданные. Соединения закрываются;
SQLite открывается `mode=ro`. Снимок загружается под lock и публикуется целиком.
Stat до/после чтения и ограниченные повторы защищают от гонки публикации.
Текущий запрос удерживает свой снимок при обновлении файла.

Fingerprint совпадает с `ingest/vector_mapping.py`: SHA256 потока компактных
UTF-8 JSON-строк (`ensure_ascii=False`, `separators=(',', ':')`, LF после каждой):

```text
["source", id, slug, num_pages]                         ORDER BY id
["page", source_id, page_index, sha256(markdown UTF-8)] ORDER BY source_id,page_index
```

Хеш markdown — hex SHA256. Чтение идёт в read-only транзакции. На изменение
vectors.db, index.db или их WAL загружается и проверяется новый снимок. Stale
artifact отключает только vector retrieval. Начальный запуск — один uvicorn
worker: каждый процесс держит собственную матрицу в памяти. Rollback — атомарная
повторная публикация проверенного совместимого артефакта; удалять старый файл
перед заменой не требуется.

## Настройки и бюджет

Секреты и env читает только `config.py`. Необходимо явно задать:

```text
VECTOR_SEARCH_ENABLED=1
EMBEDDING_BASE_URL=<OpenAI-compatible base URL, без /embeddings>
EMBEDDING_API_KEY=<secret>
EMBEDDING_MODEL=qwen/qwen3-embedding-4b
EMBEDDING_DAILY_BUDGET_RUB=<положительный лимит оператора>
EMBEDDING_RUB_PER_1K_TOKENS=<положительная оценка оператора в RUB>
```

По умолчанию фича выключена, бюджет и ставка равны нулю. Ставка провайдера не
конвертируется автоматически: валюта должна быть установлена оператором.
Для URL/ключа допустим fallback на `LLM_BASE_URL`/`LLM_API_KEY`, но `LLM_MODEL`
не наследуется; самостоятельный endpoint не требует настройки chat-модели.
`EMBEDDING_TIMEOUT=15`, `EMBEDDING_DAILY_REQUEST_LIMIT=100`,
`EMBEDDING_CACHE_SIZE=128` (максимум 1024). Ввод вместе с необязательным
`EMBEDDING_INSTRUCTION_PREFIX` ограничен 8192 байтами UTF-8. Prefix по умолчанию
пустой; его качество ещё не подтверждено.
`EMBEDDING_PREFIX_FINGERPRINT` фиксирует SHA256 UTF-8 prefix в конфигурации.
Query cache учитывает точный текст,
prefix, модель и транспортную конфигурацию. Кэш хранит только bounded LRU
query-векторы в памяти, а не корпус. Перезапуск сбрасывает его.

Отдельный `EMBEDDING_BUDGET_DB_PATH` по умолчанию равен
`data/embedding_budget.db`; не должен совпадать с index/vector/history DB.
Это уточнение scope runtime: `history.py` и существующие сообщения не меняются.
Таблица `embedding_budget_daily(day_utc, attempts, reserved_rub, actual_tokens)`
использует короткий `BEGIN IMMEDIATE`. До сети резервируются попытка и стоимость
верхней оценки `UTF-8 bytes + 64` токенов. Резерв не возвращается после ошибки;
без usage остаётся зарезервированным. Usage выше оценки закрывает бюджет до
новых UTC-суток. Concurrent requests не могут превысить локальный лимит попыток
через гонку проверки и резерва. Это оценочный guard, а не гарантия счёта провайдера.
Нет автоматических retries, редиректов или фоновых embedding-запросов.
Cache hit не расходует новый резерв.

Клиент проверяет точную модель ответа, один embedding, размерность, конечность
чисел и норму. Усечения и подмены модели нет. Никакие API-вызовы не нужны для
старта приложения, загрузки фронтенда или просмотра health.

## Онтология: opt-in

`ONTOLOGY_USE_VECTORS=0` по умолчанию сохраняет прежний маршрут полностью.
Согласно уточнению scope opt-in задаётся env, без изменения ChatView.
При `ONTOLOGY_USE_VECTORS=1` ontology-чат сохраняет один вызов извлечения keywords;
не более одного embedding исходного сообщения используется для всех глав.
Используются существующие `[lo, hi)` диапазоны, `page_end`, следующий старт,
`num_pages`, запас ±1, правила book/NULL start и исключения библиографии.

Внутри каждой строки онтологии FTS AND/OR и vector top50 соединяются RRF
`1/(60+rank_fts) + 1/(60+rank_vector)`. BM25 и cosine напрямую не складываются.
Выбирается одна страница на строку, сохраняются порядок строк, дедуп и мягкий
species boost. При пустой онтологии — глобальный vector+FTS, максимум 8 hits
после species boost. Неизвестный source_id строки не превращается в глобальный
поиск. `VECTOR_MIN_COSINE=0.5` — экспериментальный порог только ontology-ветви.
Обе ветви пусты — прежний fallback на главу/аннотацию. Нет кандидатов — нет API.
Ошибка индекса, настроек, бюджета или сети сохраняет исходные FTS-хиты и
возвращает машинный код в `retrieval_warnings`; текстовый ответ остаётся пустым.
`SearchHit` дополнен `retrieval_method`, `cosine_score`, `chunk_id`, которые
совместимы с существующим `hits_json`. `score` сохраняет прежнюю семантику.

`/api/search`, `/api/ontology/search`, старый `mode=None` не менялись.
Legacy `/api/chat mode=vector` по-прежнему возвращает 501; экран `/vector`
использует только новый endpoint.

## Offline-проверка

Новые тесты: `test_vectors.py`, `test_embeddings.py`, `test_vector_search.py`,
`test_vector_refinement.py`. Используются временные синтетические SQLite,
2560-d векторы и `httpx.MockTransport`, без реальных API. Пример из корня:

```powershell
$env:PYTHON_DOTENV_DISABLED='1'
$env:PYTHONPATH='backend'
$env:HISTORY_DB_PATH="$pwd/data/pytest-vector-runtime-history.db"
python -m pytest backend/tests/test_vectors.py backend/tests/test_embeddings.py backend/tests/test_vector_search.py backend/tests/test_vector_refinement.py --basetemp="$pwd/data/pytest-vector-runtime" -q
```

Не указывайте существующий каталог пользовательских данных в `--basetemp`:
pytest очищает его. Для полного regression запускайте отдельный процесс с
изолированным `HISTORY_DB_PATH` и отключённым dotenv; real-index тесты читают
индекс только read-only. На данной Windows-среде TestClient внутри sandbox
может зависнуть в `asyncio.windows_events.socketpair` / `_fallback_socketpair.accept`.
Родитель подтвердил исходные 222 passed вне sandbox; обходы сокетов в коде
не нужны. Endpoint-тесты подготовлены с обычным TestClient.

Frontend: `npm run build` проходит вне sandbox (внутри sandbox Vite выдаёт
EPERM на realpath index.html). Vitest/Vue Test Utils не установлены; новые пакеты
не устанавливались. Дополнительно выполнен UI smoke существующими Vue compiler,
custom renderer и SSR: submit-only, pending/двойной submit, 429/502/503,
нулевая страница, HTML как текст. Это не полноценный браузерный E2E.

Синтетическая корректность не подтверждает семантическое качество qwen или
полноту реального корпуса. Вызовы API, сравнение instruction prefixes,
real mapping/recall/MRR и измерение на целевой машине остаются отдельной
интеграцией родителя после импорта и явного разрешения.
