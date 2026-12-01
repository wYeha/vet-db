# Reader assets — утверждённый бриф родителя

Без planner, сети, чтения .env/БД и LLM. Только согласованные файлы и этот checklist.
Подтверждённые родителем patterns: `<slug>/parsed_images/page-100-img-29.jpeg`
для `img-29.jpeg`; `<slug>/images/<filename>` для `../images/<filename>`.

- [x] Шаг 1: S3 prefix cache, уникальное точное совпадение, raster MIME allowlist, безопасные ошибки images/PDF.
- [x] Шаг 2: MarkdownIt image rewrite с sourceId, html:false и сохранением подсветки; watcher query.page в Reader.
- [x] Шаг 3: Синтетические security/regression тесты, передача reviewer списка файлов и ограничений.

Проверка: из backend, `PYTHON_DOTENV_DISABLED=1 PYTHONDONTWRITEBYTECODE=1 python -m pytest tests/test_reader_assets.py -q -p no:cacheprovider` — 52 passed.
Включены Vue compiler/runtime проверки без браузера. S3 заменён fake, SQL — stub;
TestClient и полный набор проекта не запускались по указанию родителя.
Ограничения: listing обновляется раз в 5 минут; неоднозначный basename даёт 404;
поддерживаются JPEG/PNG/GIF/WebP, SVG и удалённые images отключены.
HTTP integration/reviewer и live проверки — родитель; per-article source_url — follow-up.

Source URL статей отложены: ссылка отдельной статьи не записывается на всю коллекцию.
Live PDF/S3 проверки выполнены родителем; worker не повторяет их и не логирует presigned URL.
