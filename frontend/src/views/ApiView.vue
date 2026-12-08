<script setup>
import { ref } from 'vue'
import PageHeader from '../components/ui/PageHeader.vue'

const language = ref('python')
const copyStatus = ref('')

const provision = `# Выполняет администратор VetAI из каталога backend
python manage_api.py create --name my-project --output-file ../data/my-project-key.local`

const environment = `# Переменные окружения серверной части вашего проекта
VETDB_API_BASE=http://127.0.0.1:8012
VETDB_API_KEY_FILE=/private/my-project-key.local`

const examples = {
  python: `# Установите зависимость: pip install httpx
import os
from pathlib import Path
import httpx

base = os.environ["VETDB_API_BASE"].rstrip("/")
key = Path(os.environ["VETDB_API_KEY_FILE"]).read_text(encoding="utf-8").strip()

with httpx.Client(
    base_url=base,
    headers={"Authorization": f"Bearer {key}"},
    timeout=120,
    follow_redirects=False,
) as client:
    response = client.post("/api/v1/retrieve", json={
        "query": "Как предупредить аскаридоз у свиней?",
        "limit": 3,
    })
    response.raise_for_status()
    result = response.json()
    print(result["status"], result["warnings"])

    for hit in result["results"]:
        print(hit["source_title"], hit["page_number"], hit["text"])
        print("Ссылка:", hit["url"] or hit["page_api"])

    # При необходимости прочитайте первую найденную страницу целиком.
    if result["results"]:
        hit = result["results"][0]
        page = client.get(
            f"/api/v1/sources/{hit['source_id']}/pages/{hit['page_index']}",
            params={"corpus_version": result["corpus_version"]},
        )
        page.raise_for_status()
        print(page.json()["markdown"])`,
  javascript: `// Node.js 18+, серверная часть приложения
import { readFileSync } from 'node:fs'

const base = process.env.VETDB_API_BASE.replace(/\\/$/, '')
const key = readFileSync(process.env.VETDB_API_KEY_FILE, 'utf8').trim()
const headers = { Authorization: 'Bearer ' + key }

const response = await fetch(base + '/api/v1/retrieve', {
  method: 'POST',
  headers: { ...headers, 'Content-Type': 'application/json' },
  body: JSON.stringify({
    query: 'Как предупредить аскаридоз у свиней?',
    limit: 3,
  }),
  redirect: 'error',
  signal: AbortSignal.timeout(120000),
})
if (!response.ok) throw new Error('VetAI HTTP ' + response.status)
const result = await response.json()
console.log(result.status, result.warnings)

for (const hit of result.results) {
  console.log(hit.source_title, hit.page_number, hit.text)
  console.log('Ссылка:', hit.url ?? hit.page_api)
}

// При необходимости прочитайте первую найденную страницу целиком.
if (result.results.length) {
  const hit = result.results[0]
  const url = new URL(
    '/api/v1/sources/' + hit.source_id + '/pages/' + hit.page_index, base,
  )
  url.searchParams.set('corpus_version', result.corpus_version)
  const page = await fetch(url, {
    headers, redirect: 'error', signal: AbortSignal.timeout(120000),
  })
  if (!page.ok) throw new Error('VetAI HTTP ' + page.status)
  console.log((await page.json()).markdown)
}`,
}

const responseExample = JSON.stringify(
  {
    request_id: 'идентификатор-запроса',
    query: 'Ваш вопрос',
    status: 'ok',
    results: [
      {
        source_id: 1,
        source_title: 'Название источника',
        page_index: 0,
        page_number: 1,
        text: 'Выдержка из исходной страницы, а не сгенерированный ответ.',
        chapter_title: null,
        url: null,
        page_api: '/api/v1/sources/1/pages/0?corpus_version=<SHA256>',
        retrieval_method: 'hybrid',
        rerank_score: 0.8,
        precise: true,
      },
    ],
    warnings: [],
    corpus_version: '<SHA256>',
    usage: { tokens_prompt: 0, tokens_completion: 0, tool_calls: 0 },
  },
  null,
  2,
)

const endpoints = [
  [
    'POST',
    '/api/v1/retrieve',
    'Гибридный поиск: текст вопроса → фрагменты и ссылки.',
  ],
  [
    'GET',
    '/api/v1/sources?limit=20&offset=0',
    'Источники с пагинацией (limit: 1–100).',
  ],
  [
    'GET',
    '/api/v1/sources/{source_id}',
    'Название, описание и число страниц источника.',
  ],
  [
    'GET',
    '/api/v1/sources/{source_id}/pages/{page_index}',
    'Полный Markdown страницы; передайте corpus_version из поиска.',
  ],
  [
    'GET',
    '/api/v1/sources/{source_id}/toc',
    'Оглавление; у неподтверждённых переходов page_index может быть null.',
  ],
]

const errors = [
  [
    '401',
    'Ключ отсутствует, неверен или отозван. Запросите ключ у администратора.',
  ],
  ['404', 'Источник или страница не найдены. Проверьте идентификаторы.'],
  [
    '409',
    'Версия корпуса изменилась. Выполните новый поиск и используйте новые ссылки.',
  ],
  [
    '422',
    'Проверьте query (1–2000 символов), limit (целое 1–10) и отсутствие лишних полей.',
  ],
  [
    '429',
    'Превышена квота или параллельность. Не повторяйте запросы в бесконечном цикле.',
  ],
  ['502', 'Поисковый провайдер недоступен. Сообщите оператору сервиса.'],
  ['503', 'Сервис не настроен или хранилище недоступно. Сообщите оператору.'],
]

async function copyExample() {
  copyStatus.value = ''
  try {
    await navigator.clipboard.writeText(examples[language.value])
    copyStatus.value = 'Пример скопирован.'
  } catch {
    copyStatus.value = 'Не удалось скопировать. Выделите текст примера вручную.'
  }
}
</script>

<template>
  <article class="page api-guide">
    <PageHeader
      title="Подключите VetAI к своему проекту"
      description="Передайте вопрос и получите фрагменты ветеринарных источников, ссылки и полные страницы. API использует тот же гибридный поиск, что и этот интерфейс."
    >
      <span class="badge">HTTP API · v1</span>
    </PageHeader>
    <p class="api-guide__intro-note muted">
      Готовый медицинский ответ API не сочиняет. Ваше приложение или ИИ-агент
      использует найденные материалы самостоятельно; беседа в истории VetAI не
      создаётся.
    </p>

    <section class="panel">
      <h2>1. Получите адрес сервиса и ключ проекта</h2>
      <p>
        Попросите администратора VetAI выдать вашему проекту отдельный ключ и
        доступный адрес API. Администратор создаёт ключ этой командой:
      </p>
      <pre><code>{{ provision }}</code></pre>
      <p>
        Полученный приватный файл передаётся владельцу подключаемого проекта.
        Ключи S3 и RouterAI для подключения не нужны.
      </p>
      <div class="api-guide__notice">
        <strong>
          Локальный адрес API:
          <code>http://127.0.0.1:8012</code>
        </strong>
        <p>
          Он работает только на компьютере, где запущен VetAI. Для другого
          компьютера или сервера нужен доступный HTTPS-адрес, предоставленный
          администратором. Размещение в сети — отдельная настройка; localhost не
          является публичным адресом.
        </p>
      </div>
      <p>
        Ключ храните в серверном окружении или приватном файле. Не помещайте его
        в браузерный JavaScript, Git или URL. Все запросы
        <code>/api/v1</code>
        требуют заголовок
        <code>Authorization: Bearer &lt;ключ проекта&gt;</code>
        .
      </p>
    </section>

    <section class="panel">
      <h2>2. Настройте окружение своего приложения</h2>
      <pre><code>{{ environment }}</code></pre>
      <p>
        Замените адрес и путь к ключу своими значениями. На Windows можно
        указать
        <code>C:\private\my-project-key.local</code>
        . Передайте переменные процессу приложения через его настройки запуска
        или используемый в вашем проекте загрузчик
        <code>.env</code>
        .
      </p>
      <p class="muted">
        Примеры ниже читают уже заданные переменные окружения; сами файл .env
        они не загружают.
      </p>
    </section>

    <section class="panel">
      <h2>3. Выполните поиск</h2>
      <p>
        <code>POST /api/v1/retrieve</code>
        принимает JSON с
        <code>query</code>
        (1–2000 символов) и
        <code>limit</code>
        (целое от 1 до 10, по умолчанию 5). Режим поиска выбирать не нужно —
        используется гибрид.
      </p>
      <div class="api-guide__example-tools">
        <label>
          Пример для
          <select class="field" v-model="language" @change="copyStatus = ''">
            <option value="python">Python</option>
            <option value="javascript">JavaScript / Node.js</option>
          </select>
        </label>
        <button type="button" class="btn btn--secondary" @click="copyExample">
          Скопировать пример
        </button>
      </div>
      <p role="status" aria-live="polite" class="muted">{{ copyStatus }}</p>
      <pre><code>{{ examples[language] }}</code></pre>
      <p>
        Поиск обращается к провайдерам и учитывается в квотах проекта и общих
        бюджетах сервиса. Чтение найденных страниц не расходует квоту поисковых
        запросов. Для повторов настройте ограниченную политику, а не бесконечный
        цикл.
      </p>
    </section>

    <section class="panel">
      <h2>4. Обработайте результат</h2>
      <p class="muted">
        Ниже — условный пример структуры, не результат реального поиска.
        Идентификаторы, текст, score и usage приведены для иллюстрации.
      </p>
      <pre><code>{{ responseExample }}</code></pre>
      <dl class="api-guide__result-fields">
        <dt>status</dt>
        <dd>
          <code>ok</code>
          — найдены фрагменты;
          <code>no_results</code>
          — подходящих результатов нет;
          <code>degraded</code>
          — есть предупреждения о работе поиска или неполном соответствии
          вопросу.
        </dd>
        <dt>warnings</dt>
        <dd>
          Не скрывайте предупреждения:
          <code>embedding_*</code>
          /
          <code>vector_*</code>
          относятся к векторной ветке,
          <code>rerank_*</code>
          — к реранкеру,
          <code>query_*</code>
          — к неполной лексической опоре на условия вопроса. Пустая
          degraded-выдача не доказывает отсутствия сведений в корпусе.
        </dd>
        <dt>text</dt>
        <dd>
          Выдержка до 1800 символов из страницы без HTML-подсветки. Пропуски
          между выдержками могут отмечаться
          <code>[...]</code>
          .
        </dd>
        <dt>page_number / page_index</dt>
        <dd>
          Номер страницы для человека начинается с 1, индекс для API — с 0.
        </dd>
        <dt>page_api</dt>
        <dd>
          Ссылка на полную страницу, доступная с тем же ключом. Относительную
          ссылку разрешайте относительно адреса API. Не передавайте ключ на
          другой сервер или через редиректы.
        </dd>
        <dt>url</dt>
        <dd>
          Ссылка на читалку для человека, если она настроена оператором; иначе
          null. Она не предоставляет автоматический доступ к закрытой читалке.
        </dd>
        <dt>corpus_version</dt>
        <dd>
          Версия текстового корпуса. Сохраняйте её вместе с цитатой и
          передавайте при чтении страницы. При несовпадении API вернёт 409.
        </dd>
        <dt>retrieval_method</dt>
        <dd>
          <code>fts</code>
          — страница пришла из полнотекстовой ветки,
          <code>vector</code>
          — из векторной,
          <code>hybrid</code>
          — из обеих. Это происхождение результата внутри гибрида, а не
          отдельный режим.
        </dd>
        <dt>rerank_score / usage</dt>
        <dd>
          Score не является вероятностью правильности медицинского ответа. Usage
          отражает LLM-токены, а не полный денежный расход embeddings и
          reranker.
        </dd>
      </dl>
      <p>
        Для чтения источников доступ к локальным базам или S3 не требуется —
        достаточно сетевого доступа к API и действующего ключа. Изображения в
        Markdown не являются публичными ссылками: для визуального просмотра
        используйте разрешённую читалку.
      </p>
    </section>

    <section class="panel">
      <h2>Методы API</h2>
      <div class="api-guide__table-scroll">
        <table>
          <thead>
            <tr>
              <th>Метод</th>
              <th>Путь</th>
              <th>Назначение</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="[method, path, description] in endpoints" :key="path">
              <td>
                <span class="badge">{{ method }}</span>
              </td>
              <td>
                <code>{{ path }}</code>
              </td>
              <td>{{ description }}</td>
            </tr>
          </tbody>
        </table>
      </div>
      <p>
        <a
          href="http://127.0.0.1:8012/docs"
          target="_blank"
          rel="noopener noreferrer"
        >
          Swagger локального API ↗
        </a>
        ·
        <a
          href="http://127.0.0.1:8012/openapi.json"
          target="_blank"
          rel="noopener noreferrer"
        >
          OpenAPI JSON ↗
        </a>
      </p>
      <p class="muted">
        Ссылки выше открывают API на этом компьютере. Для удалённого сервиса
        используйте его адрес с теми же путями
        <code>/docs</code>
        и
        <code>/openapi.json</code>
        .
      </p>
    </section>

    <section class="panel">
      <h2>Ошибки и ограничения</h2>
      <div class="api-guide__table-scroll">
        <table>
          <thead>
            <tr>
              <th>HTTP</th>
              <th>Что делать</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="[status, description] in errors" :key="status">
              <td>
                <code>{{ status }}</code>
              </td>
              <td>{{ description }}</td>
            </tr>
          </tbody>
        </table>
      </div>
      <p>
        Квоты задаёт администратор отдельно для каждого проекта: число поисков в
        сутки, расчётный резерв расходов и параллельность. День квоты — UTC.
        Расчётный резерв API не равен фактическому счёту провайдера.
      </p>
      <p>
        Для отключения проекта администратор выполняет
        <code>python manage_api.py revoke PROJECT_ID</code>
        из каталога
        <code>backend</code>
        . Вашему приложению не нужны административные права.
      </p>
    </section>
  </article>
</template>

<style lang="scss" src="../styles/pages/api/index.scss"></style>
