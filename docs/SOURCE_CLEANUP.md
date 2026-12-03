# Метаданные источников: безопасная доводка

Baseline задачи: `49e22d2`. Avian Influenza исправлена только в аннотации
`ontology/annotations/poultry_health_guide.md`: 198–206 по
`docs/CHAPTER_BOUNDARY_ANALYSIS.md`. Ньюкаслская болезнь остаётся 207–213.
Загрузка аннотаций в существующий индекс выполняется оператором отдельно.

## Локальный импорт ссылок статей ВИК

`ingest/article_links.py` работает без сети, S3, `.env`, LLM и векторизации.
По умолчанию открывает существующую БД через SQLite `mode=ro` и сохраняет
только JSON-отчёт. Сам CSV никогда не изменяется. Формат кэша:

```text
data/article-links-cache/vic_articles_avian.csv
data/article-links-cache/vic_articles_swine.csv
```

Также принимается `<slug>/vicgroup_articles.csv` внутри `--csv-dir`.
Принадлежность CSV определяется только точным именем файла или компонентом
пути `vic_articles_avian` / `vic_articles_swine`; неизвестные файлы отражаются
в отчёте. Симлинки за пределы кэша запрещены. Колонки определяются по именам:
обязательны `title`, `full_title`, `link`; необязательны `content`, `content_html`
и прочие колонки. CSV читается в строгом UTF-8 (BOM допустим), с разделителем
`,` и стандартным экранированием кавычек `""`, без Sniffer. Лимит одного поля —
16 MiB. Повторные имена колонок,
неверные кодировки и повреждённые CSV не используются; для непрочитанного
остатка число строк явно неизвестно (`unparsed_rows: null`). Строки с неверным
числом колонок учитываются отдельно как `unparsed_row`.

Команды из `E:/Pets/vet-DB` (показаны для оператора, worker их на реальной БД
не выполнял):

```powershell
python ingest/article_links.py --db data/index.db --csv-dir data/article-links-cache --report data/article-links-dry-run.json
```

После ревью отчёта родитель выполняет явный apply:

```powershell
python ingest/article_links.py --db data/index.db --csv-dir data/article-links-cache --backup data/index.before-article-links.db --report data/article-links-apply.json --apply
```

Пути отчёта и backup должны быть новыми, отдельными от БД, её служебных
файлов и кэша CSV. Для повторного запуска используйте новые имена файлов.
Без `--apply` backup не создаётся. Оба режима печатают только счётчики.
Кэш и JSON-отчёты не предназначены для коммита: `data/article-links-cache/`,
`data/article-links-*.json` и `data/vector-dumps/` игнорируются Git.

## Правила сопоставления

- Сравнение только в пределах соответствующего сборника ВИК, без порядкового
  соответствия CSV/страниц, fuzzy, подстрок и угадывания пропущенных страниц.
- Первый Markdown-заголовок страницы (либо первая короткая строка, если нет
  заголовка) сравнивается с `title` / `full_title`. Нормализация: NFKC,
  HTML entities, Unicode casefold, последовательность буквенно-цифровых слов.
  Для доказательства название должно быть уникально и среди страниц, и среди
  строк CSV. Номера не отбрасываются; ё/е не подменяются.
- Второе допустимое доказательство — точное совпадение всего достаточно
  длинного тела: минимум 200 символов и 30 слов, уникальное с обеих сторон.
  Из Markdown может удаляться только начальный заголовок; у HTML берутся
  текстовые узлы; NFC и пробелы нормализуются. Нет сравнения фрагментов,
  удаления пунктуации или исправления слов. Различия форматирования могут
  оставить статью несопоставленной — это ожидаемый безопасный пропуск.
- Противоречивые доказательства, дубли названий, несколько URL на страницу,
  один URL для разных страниц и конфликт с существующим URL пропускаются
  с явным статусом. Несколько разных записей CSV, независимо нацеленных на
  одну страницу даже с одним URL, дают `row_conflict` и не вставляются дважды.
  Для идентичности URL нормализуются регистр host/scheme,
  стандартный порт и fragment; сам сохранённый URL не переписывается.
- Только абсолютные HTTP/HTTPS URL, без credentials, пробелов, управляющих
  символов и параметров подписанных ссылок / access tokens. Нет запросов
  к URL и проверки доступности сайта. Невалидный URL не копируется в отчёт.
- Возможный mojibake отмечается `encoding_warning`. Проверяются только
  строгие обратимые UTF-8 ↔ cp1251/cp1252/latin1 преобразования. Даже
  roundtrip не доказывает авторский замысел, поэтому заголовки не заменяются.

Отчёт содержит все прочитанные строки и их статусы, кандидатов для
неоднозначных строк, несвязанные страницы, план вставок и SHA256 снимка
`pages`. В `evidence` сохраняются способ, CSV/номер записи, SHA256 файла,
исходные названия и SHA256 достаточно длинных тел, без копирования текста.
Оператор проверяет `counts`, `rows`, `pages`, `links`; код возврата 0 означает
завершённый импорт безопасной части, а не 100% покрытия. Пропуски не запрещают
добавление остальных однозначных ссылок. Существующий URL не перезаписывается.

## Транзакция и контракт чтения

Таблица `page_source_urls`:

```sql
source_id INTEGER NOT NULL,
page_index INTEGER NOT NULL,
url TEXT NOT NULL,
title TEXT NOT NULL,
evidence TEXT NOT NULL,
PRIMARY KEY (source_id, page_index)
```

Индексы страниц нулевые. Родительский API может читать только
`source_id,page_index,url`; дополнительные колонки не обязательны для клиента.
Backend `GET /api/sources/{source_id}/pages/{index}` возвращает опциональные
`source_url`, `source_title`; при отсутствии таблицы или строки — `null`.
ReaderView показывает оригинал статьи для текущей страницы.
URL сборника в `sources.source_url` не заменяется ссылкой на одну статью.
Список источников сохраняет прежний массив и полный результат по умолчанию;
добавлены необязательные `limit` (1–500), `offset` (>=0), порядок `title,id`.

Apply держит `BEGIN IMMEDIATE`, строит план и до первой мутации делает
SQLite backup через отдельное read-only соединение (включая WAL). Проверяются
integrity backup, его логический снимок и соответствие заблокированной БД.
В той же транзакции добавляются только URL-метаданные. Затем проверяются
сохранность страниц, всех остальных таблиц/схемы (включая FTS, rowids и
необязательные векторные метаданные), валидность URL и однозначность страниц.
Триггеры на таблице URL запрещены. Любая ошибка до commit вызывает rollback;
backup остаётся для проверки. Markdown, pages, toc, vectors, история не меняются.

Отчёт сохраняется до commit как `prepared`, после успешного commit —
`state: committed`, `applied: true`; при отказе до commit — `rolled_back`.
Файловая система и SQLite не образуют общую транзакцию: при сбое диска/процесса
между commit и финальной записью отчёта проверяйте таблицу и backup, а не
считайте `prepared` доказательством отмены. Ошибки до создания отчёта
(например, неверный путь/нечитаемый файл) завершаются ненулевым кодом.

## Fresh ingest и оглавления

Обычный `ingest/ingest.py` при свежей сборке получает CSV из объектов папки
сборника S3 своим существующим read-only клиентом и применяет тот же matcher.
Если CSV нет, оставляет страницы без ссылок и сообщает `missing_csv`.
Отчёт: `data/article-links-ingest-report.json`. Это новая БД, поэтому
отдельного backup миграции в этой ветке нет. Fresh loader пересоздаёт индекс;
его запуск не является способом обновления существующей БД.

Оглавления разбираются существующим `DumpParser`, по именам колонок, включая
переставленные/quoted колонки и `public.source_document`. SQL не исполняется.
Неподдерживаемый SQL/типы/оборванный файл пропускаются целиком; отчёт
`[ontology-parse]` содержит число прочитанных/отброшенных строк, известные
`unparsed_rows` и число файлов, где остаток неизвестен. Для таких файлов
указывается нижняя оценка пропуска вместо выдуманного точного количества.
`contents=NULL` — отсутствие оглавления; пустые главы не вставляются.

`SDOC_SLUG` проверяется на положительные ID, уникальные корректные slug.
Сам ID теперь лишь кандидат: требуется независимое уникальное совпадение
имени с названием/slug источника или сохраняемым Markdown-заголовком либо
явное проверенное доказательство `SDOC_REVIEWED_EVIDENCE` для девяти связей.
Оно содержит slug, число глав и SHA256 canonical JSON `{name,chapters}`
(UTF-8, `ensure_ascii=False`, `separators=(',', ':')`). `chapters` — результат
`_parse_contents`, включая названия, уровни и порядок. Эти девять SQL-записей
сверены с текущим curated TOC корпуса baseline `49e22d2`; для всех 18 книг
полностью совпадают названия/уровни глав. Изменённые имя или оглавление не
получают прежнее доказательство. Конфликт с картой, повторный slug или
противоречащее exact-name доказательство запрещают привязку. Существующий
curated TOC не используется самим matcher: проверка работает и когда он пуст.
Дубли имён/slug не перетираются словарём. Отдельная статья не используется
как оглавление всего сборника ВИК.

До первого `INSERT` загружаются и разбираются **все** SQL-файлы. Строки
группируются по document ID; разные имена/contents в группе исключают всю
группу (`conflicting_document_rows`), идентичные дубли дедуплицируются.
Несколько разных document ID, независимо нацеленных на один источник,
также исключаются целиком (`conflicting_source_documents`). Решение не
зависит от порядка строк/файлов; частичной вставки первой версии нет.

## Read-only аудит курированных оглавлений

Локально проверены 19 файлов `data/vector-dumps/**/source_document*.sql`:
231 строка разобрана, 0 непрочитанных/неизвестных строк. Индекс открыт только
`mode=ro`, дополнительно `PRAGMA query_only=ON`; S3/native loader отключены.
До и после аудита совпали SHA256 страниц и полного TOC. Реальные INSERT,
fresh ingest, `.env`, ключи и сеть не использовались.

Требование только independent exact name сохраняло **9 книг / 160 глав**,
отбрасывая **9 книг / 240 глав**. Причина у всех девяти — полное имя SQL
не встречается точно среди `sources.title/slug` или сохраняемых Markdown TOC.
Для ID 5 имя также имеет 197 символов, что превышает лимит 120 в `extract_toc`.
Подтверждённые совпадением существующего curated TOC связи восстановлены
через явные SHA256-доказательства:

| SDOC ID | Slug | Восстановлено глав |
|---|---|---:|
| 2 | poultry_health_guide | 46 |
| 4 | avian_pathology | 72 |
| 5 | pigs_pharmacokinetics_dynamics_antibacterial_drugs | 4 |
| 6 | antimicrobial_therapy_handbook | 41 |
| 17 | pathological_diagnostics_diseases_pigs | 57 |
| 18 | sows_practical_guide | 6 |
| 19 | fattening_pigs_practical_guide | 4 |
| 20 | pig_breeders_workshop | 7 |
| 21 | modern_pig_farming | 3 |

После исправления сохраняются **18 книг / 400 глав**, пропусков среди
исходных курированных книг нет. Остальные 213 SQL-записей — отдельные статьи,
они не добавляют curated TOC сборникам. Это проверка чистого плана matcher,
без загрузки данных в существующий индекс. Отчёт по каждой книге, причины
before/after и SHA256 входных файлов:
`data/vector-dumps/sdoc-audit-dec03-final-v2.json`.

Воспроизведение аудита (новое имя JSON, существующая БД строго read-only):

```powershell
@'
import json, sqlite3
from contextlib import closing
from pathlib import Path
from ingest.ingest import audit_source_documents
with closing(sqlite3.connect(Path('data/index.db').resolve().as_uri()+'?mode=ro', uri=True)) as db:
    db.execute('PRAGMA query_only=ON')
    db.execute('BEGIN')
    result = audit_source_documents(db, Path('data/vector-dumps').rglob('source_document*.sql'))
    with open('data/vector-dumps/sdoc-audit-review.json', 'x', encoding='utf-8') as output:
        json.dump(result, output, ensure_ascii=False, indent=2)
    print(result['before'], result['after'])
'@ | python -
```

## Изолированные проверки

```powershell
$env:PYTHON_DOTENV_DISABLED='1'
$env:PYTHONPATH='E:\Pets\vet-DB;E:\Pets\vet-DB\backend'
python -m pytest tests/test_article_links.py tests/test_sources_metadata.py backend/tests/test_reader_assets.py -q --basetemp=data/pytest-sources-review
npm --prefix frontend run build
```

Все новые тесты используют синтетические SQLite/CSV или mock S3.
Тест приложения создаёт только router источников, без main/lifespan/history.
Проверки пагинации используют её реальные Pydantic-аннотации и OpenAPI.

Локальные CSV отдельно прочитаны без БД: 125 + 96 записей, 0 ошибок разбора,
221 валидный HTTP/HTTPS URL. Обнаружен и устранён дефект `Sniffer`:
на образце первых 16 KiB он выбирал `doublequote=False`, из-за чего кавычки
в HTML превращали последующие переносы в ложные записи. Старый dry-run
`data/vector-dumps/article-links-dryrun-dec03.json` с 6761 `unparsed_row`
получен до исправления и не должен использоваться для apply.
Применение выполняет родитель после ревью.

После исправления worker выполнил только read-only dry-run (без apply), отчёт:
`data/vector-dumps/article-links-dryrun-dec03-worker-fixed.json`.
Результат на 221 записи: `matched=210`, `links_to_add=210`, `unmatched=7`,
`ambiguous=4`, `unlinked_pages=3`; `unparsed_row=0`, `invalid_url=0`.
Это отчёт для ревью, не свидетельство применения. 7 строк CSV и 4
неоднозначных строки не следует вручную привязывать по их порядку.
Проверки worker после SDOC-исправлений: 116 тестов прошли (два новых модуля и
`backend/tests/test_reader_assets.py`), production build фронтенда прошёл.

Файлы worker для ревью:

- `ontology/annotations/poultry_health_guide.md` — единственная правка диапазона.
- `ingest/article_links.py` — новый CLI, matcher, backup/транзакция, отчёт.
- `ingest/ingest.py` — fresh ingest CSV, строгий parser оглавлений/проверка карты.
- `backend/app/routers/sources.py` — metadata страницы, optional limit/offset.
- `backend/app/schemas.py` — только два опциональных поля `PageDetail`.
- `frontend/src/views/ReaderView.vue` — ссылка оригинала текущей статьи.
- `tests/test_article_links.py`, `tests/test_sources_metadata.py` — новые тесты.
- `docs/SOURCE_CLEANUP.md` — этот handback.

Другие изменения в общей рабочей директории принадлежат параллельной работе
родителя/других workers и не входят в этот блок. Коммит worker не создавал.
