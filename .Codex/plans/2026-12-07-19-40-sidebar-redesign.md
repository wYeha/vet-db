# Редизайн VetAI: боковая навигация и история поиска

## Цель и контекст

Переверстать весь существующий Vue 3 / Vite frontend по предоставленному референсу: светлая округлая оболочка, тонкая левая навигация, спокойная серая центральная область, белые карточки, чёрные акценты, деликатный тёплый градиент вокруг приложения. На странице поиска справа показывать историю, по центру приветствие, три примера и нижнюю форму вопроса. В других разделах историю не показывать и ширину под неё не резервировать.

Рабочая ветка: `codex/sidebar-redesign` от `main` (`c03205e`). Изучены `AGENTS.md`, все frontend views/components, router, API wrapper и `frontend/tests/hybrid-navigation.mjs`. Принципы из пользовательского проекта vet-module уже исследованы родителем: повторяемые Vue-компоненты, локальные blocks, SCSS entries с `@use`, единые variables, БЭМ kebab-case классы и snake_case папки. Twig/Alpine/PHP и CSS Modules переносить не нужно.

Не менять backend, API-контракт, данные, S3, env или секреты. Это редизайн, а не запуск тестирования гибрида: настоящие collect/finalize и обращения к RouterAI не нужны. Внешние профили, подписки, загрузку файлов и декоративные неработающие кнопки не добавлять.

## Архитектурные решения

### Оболочка и маршруты

- `App.vue` отвечает за оболочку и уже существующую глобальную поисковую форму: сохранить `q`, `submitSearch()` и переключение `q_token`. Форма в левой панели заполняет поле чата через router; никогда автоматически не вызывает `/api/chat`.
- Новый `components/layout/AppSidebar.vue`: бренд VetAI, ссылки «Поиск», «Источники», «Диагностика», «Тестирование», «API», глобальная поисковая форма. Props `query`, `open`; emits `update:query`, `submit`, `close`. Навигационные данные статические, активность читалки относится к «Источникам», страницы болезни — к «Диагностике». Для активного раздела использовать явный маршрут/имя, чтобы `/` не подсвечивался во всех разделах.
- Desktop: app shell с внешним отступом 24px, radius около 24px, тонкой границей; левая колонка 200px; основная область `minmax(0, 1fr)`. На поиске собственная внутренняя сетка ChatView: центр `minmax(0, 1fr)` и история 280px. Прочие экраны занимают всю основную область с комфортным внутренним ограничением ширины.
- Сохранить `router.js`, hash history, route names и все пути: `/`, `/source/:id`, `/diseases`, `/diseases/:id`, `/hybrid`, `/evaluations`, `/api`. `/search`, `/ontology`, `/vector` по-прежнему редиректят в `/hybrid`, сохраняя query. «Гибрид» как название раздела переименовать в «Поиск»; технические термины «гибридный поиск», API `hybrid`, сохранённые версии рубрик и предупреждения остаются корректными.
- Ни App, ни AppSidebar не запрашивают беседы. История живёт только в `HybridView -> ChatView`.

### Компоненты поиска и граница состояния

- В `ChatView.vue` оставить всё состояние беседы, mounted/unmount lifecycle, `chatGeneration`, `pendingSends`, `loading/restoring/clearing`, `CONV_KEY`, `send/openConversation/newChat/clearHistory`, generation guards, mapMessages и hitLink/hitTitle. Не переносить это в новую store/composable и не переписывать алгоритмы.
- Новый `components/search/SearchHistory.vue` — презентационная правая панель. Props `conversations`, `activeId`, `clearing`, `pendingSends`, `open`; emits `select` с id, `new`, `clear`, `close`. Родитель привязывает к существующим обработчикам. Новый поиск и выбор запрещены при clearing; очистка запрещена при clearing или pendingSends > 0, даже если текущий loading уже false. Обработчики родителя сохраняют собственные проверки.
- SearchHistory имеет локальный `filter` и computed-фильтрацию уже загруженных 50 бесед по отображаемому заголовку без изменения исходного массива/активной беседы/API. Нормализация `trim().toLocaleLowerCase('ru-RU')`; пустой список и отсутствие совпадений — разные состояния. Сохранить title fallback `Беседа #id` и message_count; не придумывать даты/аватары/превью. Кнопка «Новый поиск» внизу; кнопка очистки в заголовке.
- Новый `components/search/SearchWelcome.vue`: приветствие «Что найдём в источниках?» и три карточки с примерами: «Профилактика аскаридоза у свиней», «Дифференциальная диагностика болезней птицы», «Признаки респираторных заболеваний свиней». Emits `choose(query)`. Выбор только заполняет input и фокусирует форму, не отправляет поиск. Карточки disabled во время restoring/clearing/loading.
- Feed и composer оставить локальными блоками ChatView: это упрощает сохранение feedEl, scrollDown и существующей формы submit. В пустом состоянии показать SearchWelcome вместо старого большого пустого feed. После отправки показать сообщения/хиты и статусы. Composer доступен снизу центральной области, с label/aria-label, прежними disabled-условиями и явной кнопкой отправки; не добавлять неработающие attach/mic/settings.
- Сохранить весь текст ошибок 503/429, отсутствие ключа, пустую выдачу, три типа retrieval warnings, ссылки на страницы/болезни, fallback для удалённых preparation-хитов. `mode="hybrid"` по-прежнему задаёт HybridView, заголовок — «Поиск».
- Сохранить ConfirmModal и подтверждение очистки; обновить только представление и классы. Не связывать открытие истории/сворачивание панелей с newChat или remount ChatView.

### Общие элементы и SCSS

- Добавить небольшие повторяемые компоненты `components/ui/AppIcon.vue` (локальный набор inline SVG с явным `name`, иконки декоративные aria-hidden) и `components/ui/PageHeader.vue` (`title`, `description`, slots default/actions). Использовать их в навигации и заголовках экранов. Поля, карточки и кнопки разделяют SCSS, без обязательной обёртки-компонента для каждого HTML элемента.
- Добавить `sass` в devDependencies через npm и обновить `frontend/package-lock.json`. Не обновлять остальные библиотеки. Новую Playwright dependency в продукт не добавлять ради разовой визуальной проверки.
- Структура обычных SCSS-модулей, без `.module.scss` и без inline `style` в шаблонах:
  - `styles/_variables.scss`: единственный источник цветов, размеров, отступов, типографики, радиусов, теней, длительностей, breakpoint values. Основной текст почти чёрный; фон серо-белый; muted с читаемым контрастом; красный только ошибки/опасные действия.
  - `styles/_mixins.scss`: неэмитящие общие mixins для media/focus/scroll; `@use 'variables'`.
  - `styles/_base.scss`: reset, body, шрифты системы, focus-visible, reduced-motion, ссылка пропуска к main.
  - `styles/components/_controls.scss`, `_surfaces.scss`, `_feedback.scss`, `_page_header.scss`, `_app_icon.scss`, `_confirm_modal.scss`, `_markdown.scss`, `_toc_tree.scss`, `_struct_value.scss`: общие БЭМ-блоки. CSS tokens при необходимости экспортировать из variables один раз в main; не дублировать значения в компонентах.
  - `styles/layout/_app_shell.scss`, `_app_sidebar.scss`: общая сетка и навигация.
  - `styles/main.scss`: `@use` base, общих компонентов, layout; подключается единожды из `main.js` вместо `styles.css`.
  - `styles/pages/{home,diseases,disease,reader,search,evaluation,api}/index.scss`: entry каждого экрана. Каждый использует общие variables/mixins и `@use` локальных `blocks/_*.scss`; CSS общих компонентов повторно не эмитится. Пример search blocks: `_workspace.scss`, `_feed.scss`, `_composer.scss`, `_history.scss`, `_welcome.scss`.
- В соответствующих views подключить `<style lang="scss" src="../styles/pages/<page>/index.scss"></style>`. Search entry подключается в ChatView. Общие компоненты используют глобальный изолированный БЭМ-блок, их стили включены main. Удалить старый `styles.css`, scoped-style блоки App/Api/Evaluation и все текущие inline styles после переноса.
- Классы вида `app-shell__main`, `app-sidebar__link--active`, `search-history__item--active`, `search-feed__message--user`. Не использовать широкие глобальные h2/pre/details-селекторы из старых scoped стилей без префикса блока. Папки snake_case, Vue имена PascalCase.

### Responsive и доступность

- Breakpoint 1200px: историю скрыть из grid, показать в ChatView функциональную кнопку «История поиска». По клику открыть правую overlay-панель до 320px с backdrop. Выбор беседы закрывает её только на компактном экране, сохраняя запрос и состояние чата.
- Breakpoint 900px: левую навигацию скрыть из сетки, показывать компактную верхнюю строку с брендом и кнопкой меню; AppSidebar становится левым overlay до 280px. Mobile shell без внешнего отступа, с уменьшенными радиусами и padding. Backdrop открытой панели перекрывает триггеры другой панели: пользователь сначала закрывает текущую, отдельная общая store для UI не нужна.
- Overlay имеет aria-controls/expanded на триггере, закрывается кнопкой, Escape, backdrop и навигацией, переводит фокус внутрь и возвращает к триггеру; закрытое содержимое не должно оставаться в tab order. Дать понятное aria-label областям навигации/истории. Не задевать Escape ConfirmModal; при открытом подтверждении оно имеет приоритет.
- Явные доступные имена: navigation «Основная навигация», глобальное поле «Поиск по базе знаний», фильтр «Поиск по истории», composer «Ваш вопрос», icon buttons «Открыть меню»/«Закрыть меню»/«История поиска»/«Закрыть историю»/«Очистить историю». Для QA использовать semantic role selectors, data-testid не нужны.
- На 390px/768px три карточки становятся одной колонкой, фильтры и pager переносятся, длинные таблицы/код скроллятся внутри, main использует min-width:0. Desktop поиск должен помещаться по высоте `100dvh` оболочки, feed скроллится независимо; короткий viewport не обрезает composer. Обычные страницы естественно прокручиваются, читалка получает свою адаптивную сетку без смешивания с историей.

## Декомпозиция

- [x] Шаг 1: Подтвердить чистоту ветки, сохранить поведение текущей сборки и запустить из frontend `node tests/hybrid-navigation.mjs` как baseline. Не читать env/базы, не выполнять реальный поиск. Baseline: 21 PASS, API calls: 0; ветка codex/sidebar-redesign, только новый файл плана.
- [x] Шаг 2: Установить Sass, создать variables/mixins/base и общие controls/surfaces/feedback. Создать AppIcon/PageHeader; перенести ConfirmModal/MarkdownView/TocTree/StructValue на изолированные классы, убрать inline стили. В MarkdownView сохранить renderer и все проверки безопасной загрузки изображений; в TocTree сохранить null page handling и go event.
- [x] Шаг 3: Создать AppSidebar и оболочку App. Перенести туда ссылки и глобальную форму с прежним q_token поведением. Добавить responsive меню, активные разделы, keyboard/focus. Главная «Источники» остаётся `/`; не менять router/API wrapper.
- [x] Шаг 4: Переверстать HybridView/ChatView, добавить SearchHistory/SearchWelcome и search SCSS entry/blocks. История справа только здесь; фильтр локальный; примеры только заполняют input; composer снизу. Сохранить все async guards, сохранение id, очистку с подтверждением, загрузки, предупреждения и ссылки.
- [x] Шаг 5: Переверстать HomeView: общий PageHeader, фильтр источников, count, адаптивная карточная сетка; сохранить загрузку, ошибки, пустой результат и переходы. DiseasesView: тот же паттерн сетки и species filter; DiseaseView: заголовок, переход назад, badge, структурированные секции/рекурсивный StructValue. Никаких новых данных или API вызовов.
- [x] Шаг 6: Переверстать ReaderView: компактный заголовок/back/PDF или source, отдельная колонка поиска по книге/оглавления, контент Markdown и pager. На mobile оглавление свернуть нативным details с summary. Сохранить query.page, индексацию страниц, sourceRequest/pageRequest, подсветку, внутренний поиск, source links и PDF. Убрать ложное упоминание Ctrl+F в placeholder, если горячая клавиша по-прежнему не реализована.
- [x] Шаг 7: Переверстать EvaluationView и ApiView. У Evaluation сохранить список/обновление, выбор, loading/error/retry, request guards, summary, разделение graded/errors/ungraded, warnings/top-3/reader links/usage. Это просмотр прогонов, не добавлять запуск. У API сохранить весь текст/примеры/адреса/таблицы, Python/JS switch, clipboard и status. Обновить технический badge «Гибрид» до «Гибридный поиск», избегая старого названия раздела.
- [x] Шаг 8: Завершить SCSS migration: удалить styles.css и старый импорт, убрать все inline styles и старые scoped blocks, проверить отсутствие пересечения классов и дублирования common CSS. Убедиться, что все восемь views используют новую систему.
- [x] Шаг 9: Обновить regression harness и выполнить поведенческие проверки ниже. Запустить `npm run build` и `node tests/hybrid-navigation.mjs` из frontend. После любых исправлений повторять только затронутые проверки и финальную сборку.
- [x] Шаг 10: Передать родителю для визуальной проверки desktop/mobile приложение и точные пути/признаки готовности; исправить выявленные дефекты. Записать, какие проверки мокированы и что настоящий поиск не запускался. Не коммитить screenshots/report fixtures с секретами/реальными данными.

## Проверки и критерии приёмки

### Имеющаяся регрессия без сети

`frontend/tests/hybrid-navigation.mjs` компилирует реальные script setup через compiler-sfc и монтирует их in-memory с render=null. Сейчас проверяет все async гонки и содержит пять regex-проверок ChatView.template. Это не браузерный тест и новый дизайн само по себе не проверяет.

- Сохранить все существующие поведенческие cases: повтор того же q_token и отсутствие автоотправки; legacy redirects/query; блокировки на health/list/detail restore; late restore success/failure; out-of-order selection; stale send success/failure; switch before API; stale list; unmount; clear success/failure/late restore; pending sends после newChat; retrieval warning categorization. Не заменять их упрощёнными snapshot/assertions и не исключать для зелёного результата.
- В harness добавить `computed` и те lifecycle/helpers, которые реально понадобились новым setup imports, явные stubs AppSidebar/AppIcon/PageHeader/SearchHistory/SearchWelcome. Импорт-stripper не должен скрывать отсутствие реальной зависимости. Сохранить `q` и `submitSearch` в App — existing global-search tests продолжают проверять прежний контракт.
- Заменить только устаревшие пять template-regex на проверки актуального wiring: form submit -> send и оба прежних disabled условия; SearchHistory props/handlers должны отражать clearing/pendingSends и существующие methods. Если проверки требуют чтения SearchHistory template, делать их там. Дополнить маленькие behavioral cases SearchHistory filtering (case-insensitive, trim, fallback title, no matches), не превращая тест в проверку CSS классов.
- Добавить поведенческий case: prefill из примера и фильтр истории не вызывают chat; отправка всегда `mode:'hybrid'`. Сохранить global fetch guard, итог real API calls:0. При необходимости выделить named `chooseExample` в ChatView для тестируемого действия.

### Визуальная и интерактивная проверка (родитель организует браузер)

- Frontend уже имеет node_modules; Sass/Playwright в проекте пока отсутствуют. Родитель подготовил WSL Python static server на 127.0.0.1:5174, обслуживающий `frontend/dist`, и рабочий WSL Playwright из `/home/wyeha/projects/agropredict/vet-module/node_modules/playwright` с Chromium. После build все `/api/**` отвечать фиксированными mock fixtures в браузере ДО открытия страницы. Никаких реальных `/api/chat`/retrieve/RouterAI. Новую Playwright dependency не добавлять; временные QA screenshots родитель сохраняет в игнорируемом `data/vector-dumps/redesign-ui/`.
- Desktop 1440x1000 и 1280x900: поиск пустой/сообщения/длинные хиты; сравнить shell/колонки/цвета/отступы с референсом. Проверить greeting, 3 example cards, composer внизу, историю справа с фильтром и new search. Все ссылки/иконки имеют действия, нет профиля и платных планов.
- На тех же моках открыть Источники, обе страницы диагностики, читалку с таблицей/изображением/длинным заголовком, Тестирование с graded/error/ungraded и API с переключением примеров. Истории и зарезервированной правой колонки нигде нет. Проверить loading/error/empty states выборочно для каждого типа экрана.
- Mobile 390x844 и tablet 768x1024: screenshot всех типов layout; меню/история открываются и закрываются, видимый фокус/Escape/backdrop, активный route, кнопки и поля доступны, горизонтального body overflow нет. Читалка/таблицы/код могут скроллиться внутри; composer доступен при длинном feed.
- Mock UI flows: пример заполняет вопрос без запроса; явная отправка даёт один hybrid request; результат открывает правильный source/page; повтор глобального запроса восстанавливает поле; поиск истории фильтрует; выбранная беседа восстанавливается после remount через localStorage; очистка отменяется и подтверждается.
- Delayed mock flow: отправка -> новый поиск -> поздний ответ не появляется и id не перезаписывается; очистка disabled до завершения ВСЕХ pending sends; быстрый выбор двух бесед оставляет последнюю; сворачивание и открытие истории не теряет текущий feed/input и не вызывает повторную отправку.

## Риски и митигации

- Высокий риск async-регрессии при извлечении истории: оставить бизнес-логику/refs в ChatView, выносить только представление, проверить прежний suite без удаления cases.
- Монолитный CSS сейчас содержит общие короткие классы, scoped стили и inline style: переносить последовательно, использовать БЭМ, удалить старые правила только после полного покрытия экранов. Проверить build, контраст, overflow и длинное содержимое.
- Потеря контекста при responsive remount: toggles управляют только видимостью панелей; не использовать route-dependent key/conditional mount для ChatView. История не загружается глобально.
- Изменение harness при новой структуре может дать ложный успех: сохранять реальные setup/lifecycle и fetch guard; browser QA проверяет actual child event wiring и disabled, поскольку in-memory renderer не рендерит DOM.
- Непреднамеренный платный запрос при демонстрации: все браузерные `/api/**` перехватываются mock до navigation; в unit regression глобальная сеть запрещена; карточки и глобальная форма только prefill.
- Sass и Vite compatibility: добавить только Sass dev dependency и lockfile; Vite 5 поддерживает SCSS напрямую, конфиг плагинов не менять.

## Результат выполнения worker

- Baseline: `node tests/hybrid-navigation.mjs` — 21 PASS, real API calls: 0.
- Финальная регрессия: тот же файл — 23 PASS; сохранены все 21 прежних сценария, добавлены prefill/hybrid и фильтрация истории. Реальная сеть запрещена fetch guard.
- Финальная сборка: `npm run build` — PASS, 127 modules; `dist/assets/index-o85XTe7w.css`, `dist/assets/index-_DcREy9A.js`. Vite потребовал escalation из-за sandbox EPERM realpath. Sass установлен npm; остаются только предупреждения legacy-js-api текущего Vite.
- Удалены старый styles.css, inline styles и scoped styles. Вся hex-палитра в `_variables.scss`. Новые Vue/SCSS отформатированы. Router, API wrapper, Markdown renderer и backend без функциональных изменений.
- Родитель выполнил начальный browser QA: 7 типов экранов × 4 размера, без overflow/JS errors; интерактивные сценарии на моках PASS. По его замечаниям исправлены desktop history close, phone PageHeader, размер/контраст текста, eraser icon. Финальная сборка передана родителю для повторного QA и reviewer.
- Настоящий платный поиск, collect/finalize, RouterAI и доступ к данным/S3 не выполнялись. Browser QA использует исключительно mock API fixtures.

### Файлы реализации

### Исправления после reviewer

- [x] Оглавление desktop вынесено из закрытого native details; на mobile используется отдельный сворачиваемый details с тем же TocTree и обработчиком goTocPage. CSS определяет видимый вариант.
- [x] AppSidebar и SearchHistory закрывают overlay при resize в desktop, ориентируясь на скрытие CSS close-control. Обработчик удержания фокуса снимается сразу; aria-expanded сбрасывается через существующий close emit.
- [x] Повторная регрессия — 23 PASS, real API calls: 0. Повторный build — PASS, 127 modules; актуальные assets: index-tksY212s.css и index-cSE1_NCH.js. Родителю передан dist для целевых browser QA переходов по оглавлению и resize.

- Изменить: `frontend/package.json`, `frontend/package-lock.json`, `frontend/src/main.js`, `frontend/src/App.vue`, `frontend/tests/hybrid-navigation.mjs`.
- Изменить все views: `frontend/src/views/{HybridView,ChatView,HomeView,DiseasesView,DiseaseView,ReaderView,EvaluationView,ApiView}.vue`.
- Изменить представление: `frontend/src/components/{ConfirmModal,MarkdownView,TocTree,StructValue}.vue`.
- Создать: `frontend/src/components/layout/AppSidebar.vue`, `frontend/src/components/ui/{AppIcon,PageHeader}.vue`, `frontend/src/components/search/{SearchHistory,SearchWelcome}.vue`.
- Создать SCSS дерево `frontend/src/styles/` согласно архитектуре выше; удалить `frontend/src/styles.css` после migration.
- Сохранять без функциональных изменений: `frontend/src/router.js`, `frontend/src/api/client.js`, `frontend/vite.config.js`; backend и данные вне scope.
