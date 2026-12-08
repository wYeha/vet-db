"""Synthetic reader tests: no real DB, S3, .env, HTTP client or LLM."""
from pathlib import Path
import shutil
import subprocess
from unittest.mock import patch

import pytest
from botocore.exceptions import ClientError, EndpointConnectionError
from fastapi import HTTPException

with patch("dotenv.load_dotenv", return_value=False):
    from app import s3
    from app.routers import sources


PREFIX = "VetAI/knowledge/data/poultry_health_guide/"


class Storage:
    def __init__(self):
        self.keys = [PREFIX + "parsed_images/page-100-img-29.jpeg"]
        self.list_calls = []
        self.signed = []

    def get_paginator(self, operation):
        assert operation == "list_objects_v2"
        return self

    def paginate(self, **kwargs):
        self.list_calls.append(kwargs)
        # Exercise all listing pages, including an empty one.
        return [{}, {"Contents": [{"Key": key} for key in self.keys]}]

    def generate_presigned_url(self, operation, **kwargs):
        assert operation == "get_object"
        self.signed.append(kwargs)
        return "https://storage.invalid/synthetic-image"


class DB:
    def __init__(self, row):
        self.row = row

    def execute(self, sql, args):
        assert args == (7,)
        assert sql in (
            "SELECT slug FROM sources WHERE id = ?",
            "SELECT pdf_s3key FROM sources WHERE id = ?",
        )
        return self

    def fetchone(self):
        return self.row


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    clear_client_cache = s3._client.cache_clear
    s3._image_keys.cache_clear()
    clear_client_cache()
    monkeypatch.setattr("socket.create_connection", lambda *a, **k: pytest.fail("network forbidden"))
    yield
    s3._image_keys.cache_clear()
    clear_client_cache()


@pytest.fixture
def storage(monkeypatch):
    fake = Storage()
    monkeypatch.setattr(s3, "_client", lambda: fake)
    monkeypatch.setattr(s3, "monotonic", lambda: 10)
    return fake


def test_book_exact_suffix_cache_and_raster_mime(storage):
    storage.keys += [PREFIX + "parsed_images/page-101-img-129.jpeg"]
    for _ in range(2):
        response = sources.get_image(7, "img-29.jpeg", DB({"slug": "poultry_health_guide"}))
        assert response.status_code == 302
        assert response.headers["location"] == "https://storage.invalid/synthetic-image"
    assert storage.list_calls == [{"Bucket": s3.config.S3_BUCKET, "Prefix": PREFIX}]
    assert storage.signed[-1]["Params"] == {
        "Bucket": s3.config.S3_BUCKET,
        "Key": PREFIX + "parsed_images/page-100-img-29.jpeg",
        "ResponseContentType": "image/jpeg", "ResponseContentDisposition": "inline",
    }


def test_cache_expires(storage, monkeypatch):
    s3.presign_image("poultry_health_guide", "img-29.jpeg")
    monkeypatch.setattr(s3, "monotonic", lambda: 301)
    s3.presign_image("poultry_health_guide", "img-29.jpeg")
    assert len(storage.list_calls) == 2


def test_article_exact_filename(storage):
    prefix = "VetAI/knowledge/data/vic_articles_avian/"
    storage.keys = [prefix + "images/рисунок 1.PNG", prefix + "images/xрисунок 1.PNG"]
    s3.presign_image("vic_articles_avian", "рисунок 1.PNG")
    assert storage.signed[-1]["Params"]["Key"] == prefix + "images/рисунок 1.PNG"
    assert storage.signed[-1]["Params"]["ResponseContentType"] == "image/png"


@pytest.mark.parametrize("keys", [
    [],
    [PREFIX + "parsed_images/page-1-img-129.jpeg"],
    [PREFIX + "parsed_images/page-1-img-29.jpeg", PREFIX + "parsed_images/page-2-img-29.jpeg"],
    [PREFIX + "parsed_images/page-1-img-29.jpeg", PREFIX + "images/img-29.jpeg"],
    ["VetAI/knowledge/data/other/parsed_images/page-1-img-29.jpeg"],
    [PREFIX + "../other/parsed_images/page-1-img-29.jpeg"],
    [PREFIX + "parsed_images/../page-1-img-29.jpeg"],
    [PREFIX + "parsed_images/..\\page-1-img-29.jpeg"],
    [PREFIX + "other/page-1-img-29.jpeg"],
])
def test_missing_ambiguous_or_outside_allowlist_never_signed(storage, keys):
    storage.keys = keys
    with pytest.raises(HTTPException) as exc:
        sources.get_image(7, "img-29.jpeg", DB({"slug": "poultry_health_guide"}))
    assert exc.value.status_code == 404
    assert storage.signed == []


@pytest.mark.parametrize("filename", [
    "", "..", "../images/img-29.jpeg", "../img-29.jpeg", "/img-29.jpeg",
    "folder/img-29.jpeg", "..\\img-29.jpeg", "%2e%2e%2fimg-29.jpeg",
    "%252e%252e%252fimg-29.jpeg", "https://evil.invalid/img-29.jpeg",
    "//evil.invalid/img-29.jpeg", "data:image/png;base64,abc", "img.svg",
    "img.SVG", "img.html", "img.jpeg?x=1", "img.jpeg#fragment", "a\x00.jpeg",
    "a\r\n.jpeg", "a\x7f.jpeg",
])
def test_invalid_filename_rejected_before_storage(storage, filename):
    with pytest.raises(HTTPException) as exc:
        sources.get_image(7, filename, DB({"slug": "poultry_health_guide"}))
    assert exc.value.status_code == 400
    assert storage.list_calls == storage.signed == []


@pytest.mark.parametrize("slug", ["", None, "..", "../other", "a\\b", "https:evil", "a%2fb"])
def test_invalid_db_slug_never_used_as_prefix(storage, slug):
    with pytest.raises(s3.ImageNotFound):
        s3.presign_image(slug, "img-29.jpeg")
    assert storage.list_calls == storage.signed == []


def test_missing_source(storage):
    with pytest.raises(HTTPException) as exc:
        sources.get_image(7, "img-29.jpeg", DB(None))
    assert exc.value.status_code == 404
    assert storage.list_calls == []


@pytest.mark.parametrize("route", ["image", "pdf"])
@pytest.mark.parametrize("error,status", [
    (s3.S3NotConfigured("secret"), 503),
    (EndpointConnectionError(endpoint_url="https://secret.invalid"), 502),
    (ClientError({"Error": {"Code": "AccessDenied", "Message": "secret"}}, "GetObject"), 502),
])
def test_safe_storage_errors(monkeypatch, route, error, status):
    def fail(*args):
        raise error
    monkeypatch.setattr(s3, "presign_" + route, fail)
    with pytest.raises(HTTPException) as exc:
        if route == "image":
            sources.get_image(7, "img-29.jpeg", DB({"slug": "poultry_health_guide"}))
        else:
            sources.get_pdf(7, DB({"pdf_s3key": PREFIX + "book.pdf"}))
    assert exc.value.status_code == status
    assert "secret" not in exc.value.detail


def test_unconfigured_s3_does_not_create_client(monkeypatch):
    monkeypatch.setattr(s3.config, "S3_ACCESS_KEY", "")
    monkeypatch.setattr(s3.config, "S3_SECRET_KEY", "")
    monkeypatch.setattr(s3.boto3, "client", lambda *a, **k: pytest.fail("client creation forbidden"))
    with pytest.raises(HTTPException) as exc:
        sources.get_image(7, "img-29.jpeg", DB({"slug": "poultry_health_guide"}))
    assert exc.value.status_code == 503


@pytest.mark.parametrize("row", [None, {"pdf_s3key": None}, {"pdf_s3key": ""}])
def test_missing_pdf(storage, row):
    with pytest.raises(HTTPException) as exc:
        sources.get_pdf(7, DB(row))
    assert exc.value.status_code == 404
    assert storage.signed == []


def test_pdf_key_preserved(storage):
    key = PREFIX + "Пейсак оригинал.pdf"
    response = sources.get_pdf(7, DB({"pdf_s3key": key}))
    assert response.status_code == 302
    assert storage.signed[-1]["Params"]["Key"] == key
    assert storage.signed[-1]["ExpiresIn"] == s3.config.PDF_URL_TTL


def test_vue_reader_regressions():
    """Use installed Vue compiler/runtime, without browser, sockets or build output."""
    frontend = Path(__file__).resolve().parents[2] / "frontend"
    node = shutil.which("node")
    if not node or not (frontend / "node_modules/@vue/compiler-sfc").exists():
        pytest.skip("installed frontend dependencies and Node required")
    result = subprocess.run(
        [node, "--input-type=module"], cwd=frontend, input=VUE_TEST,
        text=True, capture_output=True, timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr


VUE_TEST = r'''
import assert from 'node:assert/strict'
import fs from 'node:fs'
import * as Vue from 'vue'
import MarkdownIt from 'markdown-it'
import { JSDOM } from 'jsdom'
import * as readerHighlight from './src/utils/readerHighlight.js'
import * as resultLink from './src/utils/resultLink.js'
import { parse, compileScript, compileTemplate } from '@vue/compiler-sfc'

const route = Vue.reactive({ query: { page: '2' } })
const calls = []
const api = {
  source: async id => ({ title: 'Book', num_pages: 200 }),
  toc: async () => [],
  page: async (id, index) => {
    calls.push([String(id), index])
    return { markdown: `page ${index}`, page_index: index, num_pages: 200 }
  },
}
function component(file) {
  const { descriptor } = parse(fs.readFileSync(file, 'utf8'))
  const template = compileTemplate({ source: descriptor.template.content, filename: file, id: file })
  assert.deepEqual(template.errors, [])
  let code = compileScript(descriptor, { id: file, genDefaultAs: 'component' }).content
  code = code.replace(/^import (.+) from ['"]([^'"]+)['"]\s*$/gm, (_, bindings, name) => {
    if (name === 'vue') return `const ${bindings.replace(/\bas\b/g, ':')} = Vue`
    if (name === 'markdown-it') return ''
    if (name === 'vue-router') return `const useRoute = () => route; const useRouter = () => ({
      push(location) { route.query = location.query; return Promise.resolve() }
    })`
    if (name === '../api/client') return ''
    if (name === '../utils/readerHighlight.js') return 'const { highlightReader } = readerHighlight'
    if (name === '../utils/resultLink') return 'const { routeEvidence } = resultLink'
    return `const ${bindings} = {}`
  })
  const c = new Function('Vue', 'MarkdownIt', 'route', 'api', 'readerHighlight', 'resultLink', `${code}; return component`)(Vue, MarkdownIt, route, api, readerHighlight, resultLink)
  c.render = () => null
  return c
}
const renderer = Vue.createRenderer({
  createElement: () => ({}), createText: () => ({}), createComment: () => ({}),
  insert() {}, remove() {}, setElementText() {}, setText() {}, setComment() {},
  parentNode() {}, nextSibling() {}, patchProp() {},
})
const mdProps = Vue.reactive({
  sourceId: 7, highlight: 'disease',
  source: '![disease](img-29.jpeg)\n\n![article](../images/figure%201.PNG)\n\ndisease <script>alert(1)</script>',
})
const Markdown = component('src/components/MarkdownView.vue')
const mdApp = renderer.createApp({ render: () => Vue.h(Markdown, mdProps) })
const mdRoot = mdApp.mount({})
const mdDom = new JSDOM('<div></div>').window.document.querySelector('div')
mdRoot.$.subTree.component.setupState.root = mdDom
async function settle() { for (let i = 0; i < 10; i++) await Vue.nextTick() }
await settle()
const html = () => mdDom.innerHTML
assert.match(html(), /src="\/api\/sources\/7\/image\?filename=img-29.jpeg"/)
assert.match(html(), /filename=figure%201.PNG/)
assert.match(html(), /<mark data-search-highlight="">disease<\/mark>/)
assert.match(html(), /alt="disease"/)
assert.ok(!html().includes('<script>'))
assert.ok(html().includes('&lt;script&gt;'))
for (const src of ['https://evil.invalid/a.png', '//evil.invalid/a.png', '../../a.png', '..%2F..%2Fa.png', 'a%252fb.png', 'a.svg', 'a%5Cb.png', 'a.png?x=1']) {
  mdProps.source = `![safe](${src})`
  await settle()
  assert.ok(!html().includes('<img'), src)
}
mdProps.source = '![image](img-29.jpeg)'
mdProps.sourceId = 8
await settle()
assert.match(html(), /\/sources\/8\/image/)
mdProps.sourceId = null
await settle()
assert.ok(!html().includes('<img'))
mdApp.unmount()

const Reader = component('src/views/ReaderView.vue')
const id = Vue.ref('7')
const readerApp = renderer.createApp({ render: () => Vue.h(Reader, { id: id.value }) })
const root = readerApp.mount({})
await settle()
const state = () => root.$.subTree.component.setupState
assert.deepEqual(calls, [['7', 2]])
route.query.page = '100'
await settle()
assert.deepEqual(calls.at(-1), ['7', 100])
assert.equal(state().pageIndex, 100)
state().bookQuery = 'disease'
state().gotoHit({ page_index: 29 })
await settle()
assert.equal(state().pageIndex, 29)
assert.equal(state().highlight, 'disease')
assert.equal(route.query.page, 29)
assert.equal(route.query.find, 'disease')
delete route.query.find
route.query.page = 'invalid'
await settle()
assert.equal(state().pageIndex, 0)
assert.equal(state().highlight, '')
// Updating the selected quote on the same page must not fetch or search again.
const beforeQuote = calls.length
route.query.quote = 'Selected source fragment'
await settle()
assert.equal(state().evidence, 'Selected source fragment')
assert.equal(calls.length, beforeQuote)
state().updateEvidenceMatch(true)
assert.equal(state().evidenceMatch, true)
state().next()
await settle()
assert.equal(state().evidence, '')
assert.equal(route.query.quote, undefined)
assert.equal(state().pageIndex, 1)
id.value = '8'
route.query.page = '6'
await settle()
assert.deepEqual(calls.at(-1), ['8', 6])

// Reversed page responses must not replace the most recent navigation or error.
function deferred() {
  let resolve, reject
  const promise = new Promise((ok, fail) => { resolve = ok; reject = fail })
  return { promise, resolve, reject }
}
const pendingPages = new Map()
const immediatePage = api.page
api.page = (id, index) => {
  const pending = deferred()
  pendingPages.set(`${id}:${index}`, pending)
  return pending.promise
}
const page = (index, label, count = 200) => ({ markdown: label, page_index: index, num_pages: count })
route.query.page = '7'
await settle()
route.query.page = '8'
await settle()
pendingPages.get('8:8').resolve(page(8, 'new page', 208))
await settle()
pendingPages.get('8:7').resolve(page(7, 'stale page', 207))
await settle()
assert.equal(state().pageIndex, 8)
assert.equal(state().markdown, 'new page')
assert.equal(state().numPages, 208)
route.query.page = '9'
await settle()
route.query.page = '10'
await settle()
pendingPages.get('8:10').resolve(page(10, 'latest page'))
await settle()
pendingPages.get('8:9').reject(new Error('stale page error'))
await settle()
assert.equal(state().markdown, 'latest page')
assert.equal(state().error, '')

// A page from the previous book and late source metadata are both ignored.
route.query.page = '11'
await settle()
const pendingSources = new Map()
api.source = id => {
  const pending = deferred()
  pendingSources.set(String(id), pending)
  return pending.promise
}
api.toc = async id => [{ title: `toc ${id}` }]
id.value = '9'
await settle()
id.value = '10'
await settle()
pendingSources.get('10').resolve({ title: 'current book', num_pages: 300 })
await settle()
assert.equal(state().loading, true)
pendingSources.get('9').resolve({ title: 'stale book', num_pages: 900 })
pendingPages.get('8:11').resolve(page(11, 'previous book page', 800))
await settle()
assert.equal(state().source.title, 'current book')
assert.equal(state().toc[0].title, 'toc 10')
assert.equal(state().numPages, 300)
assert.equal(state().loading, true)
assert.equal(state().error, '')
assert.ok(!pendingPages.has('9:11'))
pendingPages.get('10:11').resolve(page(11, 'current book page', 300))
await settle()
assert.equal(state().markdown, 'current book page')
assert.equal(state().loading, false)

// Stale loadSource catch/finally must not set error or dismiss the new spinner.
id.value = '11'
await settle()
id.value = '12'
await settle()
pendingSources.get('11').reject(new Error('stale source error'))
await settle()
assert.equal(state().error, '')
assert.equal(state().loading, true)
api.page = immediatePage
pendingSources.get('12').resolve({ title: 'last book', num_pages: 200 })
await settle()
assert.equal(state().source.title, 'last book')
assert.equal(state().toc[0].title, 'toc 12')
assert.equal(state().markdown, 'page 11')
assert.equal(state().loading, false)
// An invalid route must invalidate a pending valid page, not reuse its text.
let invalidatedPage
api.page = () => new Promise(resolve => { invalidatedPage = resolve })
route.query.page = '12'
await settle()
route.query.page = '999999'
route.query.quote = 'quote for invalid page'
await settle()
assert.equal(state().markdown, '')
assert.ok(state().error)
invalidatedPage(page(12, 'stale valid page'))
await settle()
assert.equal(state().markdown, '')
assert.ok(state().error)
assert.equal(state().pageLoading, false)
readerApp.unmount()
console.log('Vue reader regressions passed')
'''
