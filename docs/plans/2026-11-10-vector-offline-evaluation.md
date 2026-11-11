# Офлайн-оценка векторного поиска

## Цель и контекст

Добавить только в `ingest/evaluate_vectors.py` необязательную экспертную разметку и корректные page-level recall@k/MRR@k для сохранённых embedding-запросов. База: commit `3dfc050`, 8 321 mapped из 14 576 чанков, partial coverage. Текущий `data/vector-quality.json` содержит восемь запусков (четыре вопроса × два варианта), статус `manual_review_required`; это свидетельство выдачи, а не gold dataset.

Архитектура заморожена. Не менять importer, mapping, runtime, конфигурацию backend, frontend, зависимости, реальные БД или сохранённые embeddings/отчёты; не читать `.env`, не обращаться к сети/API, не выполнять push. Разметку реальных вопросов не придумывать. `docs/VECTOR_TECH_DEBT.md` пишет родитель отдельно: worker его не создаёт и не редактирует. План намеренно находится в `docs/plans/` согласно заданию, вне защищённого `.Codex`.

## Архитектурные решения

### Вход и валидация

Добавить необязательный `--judgments PATH`. UTF-8 JSON — массив объектов строго следующего вида (пример синтетический):

```json
[
  {"q": "synthetic positive", "label": "positive", "relevant_pages": [{"source_id": 7, "page_index": 0}]},
  {"q": "synthetic negative", "label": "negative", "relevant_pages": []}
]
```

- Ключ разметки — точная строка `q`, без trim/casefold; применяется ко всем `variant` этого вопроса. Никаких variant-specific labels. `negative` означает явное экспертное утверждение об отсутствии релевантных страниц в оцениваемом корпусе, а не отсутствие найденных эталонов.
- В queries допустим один `(q, variant)`; отсутствующий variant означает `plain`. Повтор этой пары, включая absent/explicit `plain`, — ошибка; одинаковый q в разных вариантах допустим. q и variant — непустые после проверки whitespace строки, но исходные строки сохраняются. Существующую проверку размерности/нормализацию embeddings сохранить.
- judgments: массив (пустой допустим), уникальный q, непустой q, label только positive/negative, обязательный список relevant_pages. Positive требует хотя бы одну страницу; negative требует пустой список. Отсутствующий label, неизвестные поля/типы, дубли q, дубли страниц, неизвестный q (нет в queries) — ошибка. Неразмеченный q не ошибка и остаётся `UNKNOWN`.
- Страница — пара `(source_id, page_index)`; только целые JSON-числа, bool запрещён, source_id > 0, page_index >= 0. Проверять наличие пары в реальной таблице `pages` индекса через отдельное read-only SQLite-соединение с гарантированным закрытием, а не по num_pages. Страницы без mapped-вектора допустимы: их нельзя выбрасывать из denominator и скрывать неполное покрытие.
- Ошибки JSON/I/O/валидации входов выдавать как понятную CLI-ошибку с ненулевым кодом (argparse: 2), без traceback и записи/перезаписи отчёта. Проверки выполнять до поиска/записи результата.
- Защитить judgments от перезаписи output: дополнить существующие resolve/samefile проверки, включая hardlink/symlink aliases, сохранив защиту queries/index/vectors. Не создавать выходные каталоги до успешной валидации.
- До импорта `app.config` evaluator устанавливает `PYTHON_DOTENV_DISABLED=1`, чтобы standalone-запуск не читал `.env`; production config не менять. Никаких импортов provider/router/history и сетевых вызовов.

### Метрики и отчёт

- k равен существующему `--limit` (1–50). Не добавлять пороги cosine или дополнительные режимы retrieval.
- Использовать существующий `snapshot.search`. Для вычислений получить стабильную последовательность уникальных `(source_id, page_index)` в порядке первого попадания, затем взять первые k. Runtime уже дедуплицирует до limit; его алгоритм не менять. Разные source_id с одинаковым page_index — разные страницы.
- Positive: R — множество всех размеченных relevant_pages, H — множество первых k уникальных страниц. `recall_at_k = |H ∩ R| / |R|`; `mrr_at_k = 1 / rank` первого релевантного попадания в дедуплицированной выдаче, либо 0. Отсутствующие в выдаче/векторном покрытии релевантные страницы остаются в R. Не делить recall на k или число hits.
- Negative: recall/MRR = JSON null (нулевой релевантный denominator); отдельное `negative_has_hits` = bool уникальных hits. Это наблюдение возврата результатов на явно отрицательном вопросе; не изобретать порог воздержания.
- UNKNOWN: recall/MRR и negative_has_hits = null. Не найденная в labels страница positive-запроса тоже UNKNOWN по релевантности, а не автоматически negative. Не добавлять precision/accuracy и не считать все неразмеченные hits ложными.
- Сохранить существующие поля и hits отчёта. Добавить каждой записи `judgment: "positive" | "negative" | "UNKNOWN"`, `relevant_pages` (список для размеченных, null для UNKNOWN), `recall_at_k`, `mrr_at_k`, `negative_has_hits`. Без judgments сохранить `evaluation: "manual_review_required"`; с judgments — `evaluation: "explicit_judgments"`, даже если массив пуст/размечена часть вопросов.
- Добавить `metrics` с `k`, `scope: "provided_judgments_only"`, `query_count` (уникальные q), `query_variant_count` (запуски), `judged_query_count`, `unjudged_query_count`, `by_variant` (объект по точному variant). В каждом variant: `positive_count`, `negative_count`, `unknown_count`, `positive_metric_denominator` (= positive_count), `mean_recall_at_k`, `mean_mrr_at_k`, `negative_with_hits_count`, `negative_hit_rate_denominator` (= negative_count), `negative_hit_rate`. Средние — macro по positive данного variant; negative hit rate = negative_with_hits_count / negative_count. Пустой denominator даёт null, не 0/NaN. Не вводить pooled average между вариантами, который перевзвесит повторяющиеся q.
- UNKNOWN в выдаче не удалять и ранги не сжимать по наличию labels. Сравнение вариантов доступно по общим q, но отчет не утверждает их превосходство при разном составе выборок. CLI-сообщение отражает наличие разметки, не заявляет подтверждённое качество.

## Декомпозиция

- [x] Шаг 1: повторно проверить чистоту рабочего дерева и прочитать evaluator, существующий evaluation test, offline-раздел VECTOR_SEARCH. Ограничить diff файлами ниже. Зафиксировать описанный контракт без расширения scope.
- [x] Шаг 2: внутри evaluator выделить небольшие чистые функции валидации queries/judgments, page-level расчёта метрик и агрегации; добавить `--judgments`, отключение dotenv до backend-import, read-only проверку страниц и защиту выходного пути. Не добавлять зависимости или общий framework.
- [ ] Шаг 3: подключить расчёт к текущему циклу поиска и дополнить JSON/CLI по контракту. Отсутствие judgments сохраняет ranked evidence и UNKNOWN, без выдуманных метрик.
- [ ] Шаг 4: расширить `backend/tests/test_vector_evaluation.py`. Чистые тесты: несколько relevant pages (recall не hit-rate), первый relevant на ранге 2, отсутствие relevant, relevant за k, дубли чанков одной страницы, одинаковый page_index разных sources, UNKNOWN перед relevant не сжимает ранг, negative/UNKNOWN не входят в positive denominator, нулевые denominators -> null. Проверить общий q с двумя вариантами и независимую агрегацию вариантов.
- [ ] Шаг 5: добавить validation/CLI-тесты на malformed JSON, неверные типы/bool/negative/missing page keys, несуществующую пару pages, positive без страниц, negative с ними, duplicate q/страниц/(q, variant), unknown q в judgments, отсутствующий label, пустой/отсутствующий judgments и частичную разметку. Валидная страница индекса без mapped-вектора должна снижать recall, а не отклоняться.
- [ ] Шаг 6: сделать один CLI end-to-end на небольшом синтетическом индексе и совместимом vector artifact с 2560-d векторами (ориентир — fixture `corpus` в test_vectors.py; production данные не использовать). Проверить итоговый JSON, существующие поля, readonly inputs и отсутствие вызовов сети. Проверить no-judgments путь. Расширить output-alias tests для judgments, прямого совпадения и hardlink (symlink — если поддерживается); при ошибках существующий output не меняется. В тестах dotenv отключён до backend-import; subprocess наследует это окружение. Не импортировать целиком чужой test-модуль ради fixture.
- [ ] Шаг 7: кратко обновить `docs/VECTOR_SEARCH.md`: CLI с --judgments, синтетический формат, точный q через варианты, zero-based pages, формулы/denominators/null/UNKNOWN/negative, ограниченность размеченными эталонами и partial coverage. Не редактировать исторический отчёт импорта и не добавлять реальную разметку.
- [ ] Шаг 8: запустить в отдельном процессе с `PYTHON_DOTENV_DISABLED=1`, `PYTHONPATH=backend`: `python -m pytest backend/tests/test_vector_evaluation.py backend/tests/test_vectors.py -q` (стандартные временные каталоги pytest; не задавать basetemp существующим пользовательским данным). Проверить git diff: только evaluator/tests/docs/этот план, нет runtime/mapping/frontend/secrets/data. Передать родителю список файлов, результаты тестов, ограничения и отмеченный чеклист для отдельного reviewer; commit/push не выполнять.

## Риски и митигации

- Неполная экспертная разметка не измеряет истинный recall всего корпуса. Назвать scope provided_judgments_only; не превращать неразмеченное в negative, не заявлять медицинскую правильность.
- Partial mapping снижает достижимый recall. Сохранять весь R и partial_coverage; не расширять mapping в этой задаче.
- Повтор вопроса в разных вариантах и повтор страницы могут завысить метрики. Явные ключи q/variant и source_id/page_index, отдельные variant denominators и тесты дедупликации.
- Отрицательные вопросы без порога обычно возвращают k hits. Выводить наблюдаемую negative_hit_rate отдельно; пороги и стратегия abstention остаются нерешёнными.
- Чтение dotenv через config или перезапись inputs через aliases. Отключить dotenv до импорта, read-only SQLite, extended output protection, regression tests.
- Для родительского VECTOR_TECH_DEBT: независимая разметка/её полнота и обновление при смене корпуса, пригодность отрицательного benchmark, смысловая валидация mapping, prefix, thresholds/abstention и качество гибридного поиска остаются неопределёнными. Здесь только измерительный инструмент, без решений по этим направлениям.

## Затронутые файлы

- `ingest/evaluate_vectors.py`
- `backend/tests/test_vector_evaluation.py`
- `docs/VECTOR_SEARCH.md`
- `docs/plans/2026-11-10-vector-offline-evaluation.md` — отметки worker.

Только прочитаны для контекста: `backend/app/vectors.py`, `backend/app/config.py`, `backend/tests/test_vectors.py`, `docs/VECTOR_IMPORT_REPORT.md`, `data/vector-quality.json`. Никаких изменений в этих файлах.

## Фактический результат — 2026-11-11

Исполнитель подготовил валидацию и формулы, затем упёрся в лимит. Родитель
подключил метрики к CLI, дописал документацию и тесты. 30 целевых тестов прошли,
включая hardlink на разметку. На восьми сохранённых вариантах без разметки
отчёт показал UNKNOWN и пустые метрики. На двух условных примерах CLI выдал
ожидаемые recall@1 = 0,5, MRR@1 = 1 и долю отрицательных с выдачей = 1.
Эти примеры проверяют расчёт, экспертная оценка корпуса остаётся в VEC-04.

После ревью добавлены проверки UTF-8 до записи, сохранности отчёта при неверной
разметке и CLI-тест с непокрытой эталонной страницей. Целевой набор: 36 passed.
