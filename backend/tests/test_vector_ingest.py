"""Synthetic import correctness; no app, dotenv, S3, API or production DB."""
from contextlib import closing
import hashlib
import json
from pathlib import Path
import socket
import sqlite3
import struct
import sys

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from ingest import ingest_vectors as importer
from ingest.vector_mapping import Mapper, PAGE_SHINGLE_CACHE_SIZE, index_fingerprint, open_index


def prose(prefix):
    return ' '.join(f'{prefix}{i}' for i in range(60))


BOOK = prose('поросенок')
ARTICLE = prose('цыпленок')
OTHER = prose('другой')


def quote(text):
    return "'" + text.replace("'", "''") + "'"


def chunk(ident=101, did=1, content=BOOK, page=1):
    return f"({ident},{quote(content)},{did},{'NULL' if page is None else page},0)"


def chunks(*rows):
    return 'INSERT INTO knowledge_base_chunks(id,content,source_document_id,page_number,chunk_number) VALUES ' + ',\n'.join(rows) + ';\n'


def vector(ident=101, values=None):
    values = [3, 4, 0] if values is None else values
    array = '[' + ','.join(str(value) for value in values) + ']'
    return f'UPDATE knowledge_base_chunks SET embedding_qwen3_embedding_4b={quote(array)} WHERE id={ident};\n'


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.setenv('PYTHON_DOTENV_DISABLED', '1')
    def denied(*args, **kwargs):
        pytest.fail('network access forbidden')
    monkeypatch.setattr(socket, 'create_connection', denied)
    monkeypatch.setattr(socket.socket, 'connect', denied)


@pytest.fixture
def corpus(tmp_path):
    index = tmp_path / 'index.db'
    with closing(sqlite3.connect(index)) as cx:
        cx.executescript('''CREATE TABLE sources(id INTEGER PRIMARY KEY,slug TEXT,num_pages INTEGER);
            CREATE TABLE pages(source_id INTEGER,page_index INTEGER,markdown TEXT);
            CREATE TABLE toc(source_id INTEGER,page_index INTEGER,title TEXT);''')
        # Deliberately unrelated to source_document IDs.
        cx.executemany('INSERT INTO sources VALUES(?,?,?)', [(97, 'peisak_disease_of_pigs', 4), (43, 'vic_articles_avian', 2), (82, 'vic_articles_swine', 1)])
        cx.executemany('INSERT INTO pages VALUES(?,?,?)', [(97, 0, BOOK), (97, 1, OTHER), (97, 3, prose('последний')), (43, 0, ARTICLE), (43, 1, OTHER), (82, 0, OTHER)])
        cx.execute('INSERT INTO toc VALUES(?,?,?)', (43, 0, 'Ёж: здоровье птицы!'))
        cx.commit()
    docs = "INSERT INTO source_document(id,name) VALUES(1,'Book'),(22,'еж здоровье ПТИЦЫ');\n"
    # Vector file intentionally precedes text files, and vector order is reversed.
    files = {'vectors.sql': ('vectors', vector(909, [0, 0, -2]) + vector()),
             'chunks.sql': ('chunks', chunks(chunk(), chunk(909, 22, ARTICLE, None))),
             'documents.sql': ('documents', docs)}
    options = dict(dump_dir=tmp_path, manifest_path=tmp_path / 'manifest.json', index_path=index,
                   output=tmp_path / 'vectors.db', dimension=3, report_path=tmp_path / 'report.json')
    return options, files


def write_files(corpus):
    options, files = corpus
    entries = []
    for name, (role, sql) in files.items():
        payload = sql.encode('utf-8')
        (options['dump_dir'] / name).write_bytes(payload)
        entries.append({'path': name, 'role': role, 'sha256': hashlib.sha256(payload).hexdigest(), 'size': len(payload)})
    options['manifest_path'].write_text(json.dumps({'corpus_id': 'synthetic-v1', 'snapshot_id': 'snapshot-one', 'files': entries}), encoding='utf-8')


def run(corpus, **kwargs):
    write_files(corpus)
    return importer.import_vectors(**dict(corpus[0], **kwargs))


def rows(path, query):
    with closing(sqlite3.connect(path)) as cx:
        return cx.execute(query).fetchall()


def assert_clean(options):
    assert not list(options['output'].parent.glob('*.vector-build*'))


def test_id_join_mapping_provenance_repeatability(corpus):
    options, _ = corpus
    before = options['index_path'].read_bytes()
    report = run(corpus)
    assert report['eligible_chunks'] == 2
    assert report['mapping'] == {'mapped': 2}
    assert report['partial_coverage'] is False
    assert report['vector_ids_without_text'] == report['text_ids_without_vectors'] == []
    data = rows(options['output'], 'SELECT chunk_id,source_id,page_index,content,embedding FROM chunks ORDER BY chunk_id')
    assert data[0][:4] == (101, 97, 0, BOOK)
    assert data[1][:4] == (909, 43, 0, ARTICLE)
    assert struct.unpack('<3f', data[0][4]) == pytest.approx((0.6, 0.8, 0))
    assert struct.unpack('<3f', data[1][4]) == (0, 0, -1)
    meta = dict(rows(options['output'], 'SELECT key,value FROM meta'))
    assert (meta['model'], meta['schema_version'], meta['dtype'], meta['dimension']) == (importer.MODEL, '1', '<f4', '3')
    assert meta['index_fingerprint'] == index_fingerprint(options['index_path'])
    assert json.loads(meta['report'])['eligible_chunks'] == 2
    assert len(rows(options['output'], 'SELECT * FROM inputs')) == 3
    assert options['index_path'].read_bytes() == before
    assert run(corpus)['distinct_ids'] == report['distinct_ids']
    assert rows(options['output'], 'SELECT chunk_id,source_id,page_index,content,embedding FROM chunks ORDER BY chunk_id') == data
    assert_clean(options)


def test_production_dimension_default(corpus):
    _, files = corpus
    values = [1] + [0] * 2559
    files['vectors.sql'] = ('vectors', vector(909, values) + vector(101, values))
    write_files(corpus)
    options = dict(corpus[0]); options.pop('dimension')
    importer.import_vectors(**options)
    assert rows(options['output'], 'SELECT length(embedding) FROM chunks') == [(10240,), (10240,)]
    assert dict(rows(options['output'], 'SELECT key,value FROM meta'))['dimension'] == '2560'


@pytest.mark.parametrize('role', ['chunks', 'documents', 'vectors'])
def test_identical_duplicates_counted(corpus, role):
    _, files = corpus
    name = role + '.sql'
    files['duplicate.sql'] = files[name]
    report = run(corpus)
    assert report['duplicates'][role] == 2
    assert report['distinct_ids'] == {'chunks': 2, 'vectors': 2, 'documents': 2}


@pytest.mark.parametrize('role,sql', [
    ('chunks', chunks(chunk(content=OTHER))),
    ('documents', "INSERT INTO source_document(id,name) VALUES(1,'Different');"),
    ('vectors', vector(101, [1, 2, 3])),
])
def test_conflicting_duplicates_always_fatal(corpus, role, sql):
    options, files = corpus
    run(corpus)
    old = options['output'].read_bytes()
    files['conflict.sql'] = (role, sql)
    with pytest.raises(importer.ImportFailure, match='conflicting duplicate') as error:
        run(corpus, allow_partial=True)
    assert error.value.report['conflicts'] == [{'role': role, 'id': 101 if role != 'documents' else 1}]
    assert options['output'].read_bytes() == old
    assert_clean(options)


@pytest.mark.parametrize('values', [[0, 0, 0], [1, 2], ['NaN', 1, 2], ['Infinity', 1, 2], ['1e400', 1, 2], ['1e39', 1, 2], ['1e-100', 0, 0], ['true', 1, 2]])
def test_invalid_vectors_fatal_even_partial(corpus, values):
    options, files = corpus
    files['vectors.sql'] = ('vectors', vector(101, values) + vector(909))
    with pytest.raises(importer.ImportFailure) as error:
        run(corpus, allow_partial=True)
    assert error.value.report['invalid_vectors'] == [101]
    assert not options['output'].exists()
    assert_clean(options)


def test_vector_without_text_and_missing_document(corpus):
    _, files = corpus
    files['vectors.sql'] = ('vectors', vector() + vector(909) + vector(777))
    with pytest.raises(importer.ImportFailure) as error:
        run(corpus, allow_partial=True)
    assert error.value.report['vector_ids_without_text'] == [777]
    files['vectors.sql'] = ('vectors', vector() + vector(909))
    files['documents.sql'] = ('documents', "INSERT INTO source_document(id,name) VALUES(1,'Book');")
    with pytest.raises(importer.ImportFailure) as error:
        run(corpus, allow_partial=True)
    assert error.value.report['missing_documents'] == [22]


@pytest.mark.parametrize('content', ['', '   '])
def test_empty_text_fatal(corpus, content):
    _, files = corpus
    files['chunks.sql'] = ('chunks', chunks(chunk(content=content), chunk(909, 22, ARTICLE, None)))
    with pytest.raises(importer.ImportFailure, match='chunk text'):
        run(corpus, allow_partial=True)


def test_partial_mapping_and_missing_vector_quarantined(corpus):
    options, files = corpus
    files['chunks.sql'] = ('chunks', files['chunks.sql'][1] + chunks(chunk(555, 1, 'short', 1), chunk(556, 1, BOOK, 1)))
    files['vectors.sql'] = ('vectors', files['vectors.sql'][1] + vector(555))
    with pytest.raises(importer.ImportFailure, match='allow-partial'):
        run(corpus)
    report = run(corpus, allow_partial=True)
    assert report['partial_coverage'] is True
    assert report['text_ids_without_vectors'] == [556]
    assert report['eligible_chunks'] == 2
    assert report['unresolved'] == [{'chunk_id': 555, 'source_document_id': 1, 'status': 'unmapped', 'reason': 'short_text'}]
    assert rows(options['output'], 'SELECT source_id,page_index,mapping_status,embedding IS NOT NULL FROM chunks WHERE chunk_id=555') == [(None, None, 'unmapped', 1)]
    assert rows(options['output'], 'SELECT mapping_status,embedding FROM chunks WHERE chunk_id=556') == [('mapped', None)]


def test_neighbor_page_evidence_and_tie(corpus):
    options, files = corpus
    files['chunks.sql'] = ('chunks', chunks(chunk(page=2), chunk(909, 22, ARTICLE, None)))
    assert run(corpus)['eligible_chunks'] == 2
    evidence = json.loads(rows(options['output'], 'SELECT mapping_evidence FROM chunks WHERE chunk_id=101')[0][0])
    assert evidence['candidates'][0] == {'page_index': 0, 'overlap': 1.0}
    with closing(sqlite3.connect(options['index_path'])) as cx:
        cx.execute('UPDATE pages SET markdown=? WHERE source_id=97 AND page_index=1', (BOOK,)); cx.commit()
    report = run(corpus, allow_partial=True)
    assert report['mapping']['ambiguous'] == 1
    assert report['unresolved'][0]['reason'] == 'insufficient_margin'


def test_title_collision_never_chooses_first(corpus):
    options, _ = corpus
    with closing(sqlite3.connect(options['index_path'])) as cx:
        cx.execute('INSERT INTO toc VALUES(?,?,?)', (82, 0, 'еж здоровье птицы')); cx.commit()
    report = run(corpus, allow_partial=True)
    assert report['eligible_chunks'] == 1
    assert report['unresolved'][0]['reason'] == 'title_collision'
    assert rows(options['output'], 'SELECT source_id,page_index FROM chunks WHERE chunk_id=909') == [(None, None)]


def test_override_requires_evidence_and_existing_page(corpus):
    options, _ = corpus
    override = options['dump_dir'] / 'overrides.json'
    entry = {'source_document_id': 22, 'slug': 'vic_articles_swine', 'page_index': 0, 'reason': 'synthetic reviewer choice'}
    override.write_text(json.dumps([entry]), encoding='utf-8')
    report = run(corpus, mapping_overrides=override, allow_partial=True)
    assert report['unresolved'][0]['reason'] == 'insufficient_overlap'
    entry['page_index'] = 999
    override.write_text(json.dumps([entry]), encoding='utf-8')
    with pytest.raises(importer.ImportFailure):
        run(corpus, mapping_overrides=override, allow_partial=True)
    entry.update(slug='vic_articles_avian', page_index=0)
    override.write_text(json.dumps([entry]), encoding='utf-8')
    assert run(corpus, mapping_overrides=override)['eligible_chunks'] == 2


def test_missing_page_key_not_num_pages(corpus):
    _, files = corpus
    files['chunks.sql'] = ('chunks', chunks(chunk(page=3), chunk(909, 22, ARTICLE, None)))
    report = run(corpus, allow_partial=True)
    assert report['unresolved'][0]['reason'] == 'insufficient_overlap'


def test_validate_only_and_publish_failure_preserve_old(corpus, monkeypatch):
    options, _ = corpus
    run(corpus)
    old = options['output'].read_bytes()
    report = run(corpus, validate_only=True)
    assert report['status'] == 'validated'
    assert options['output'].read_bytes() == old
    def fail(*args):
        raise OSError('sharing or disk failure')
    monkeypatch.setattr(importer.os, 'replace', fail)
    with pytest.raises(importer.ImportFailure, match='publication failed'):
        run(corpus)
    assert options['output'].read_bytes() == old
    assert rows(options['output'], 'PRAGMA integrity_check') == [('ok',)]
    assert_clean(options)


def test_validation_failure_and_crash_preserve_old(corpus, monkeypatch):
    options, files = corpus
    run(corpus)
    old = options['output'].read_bytes()
    files['chunks.sql'] = ('chunks', files['chunks.sql'][1][:-2])
    with pytest.raises(importer.ImportFailure):
        run(corpus)
    assert options['output'].read_bytes() == old
    def crash(*args):
        raise RuntimeError('simulated interruption')
    monkeypatch.setattr(importer, 'ingest_file', crash)
    with pytest.raises(RuntimeError):
        run(corpus)
    assert options['output'].read_bytes() == old
    assert_clean(options)


def test_malicious_dump_never_executes(corpus):
    options, files = corpus
    before = options['index_path'].read_bytes()
    files['documents.sql'] = ('documents', (Path(__file__).parent / 'fixtures/vectors/malicious.sql').read_text())
    with pytest.raises(importer.ImportFailure, match='unsupported statement'):
        run(corpus)
    assert before == options['index_path'].read_bytes()
    assert not options['output'].exists()


def test_hash_mismatch_missing_files_and_role_mismatch(corpus):
    options, files = corpus
    write_files(corpus)
    (options['dump_dir'] / 'vectors.sql').write_text(vector() + vector(909) + '-- changed\n')
    with pytest.raises(importer.ImportFailure, match='hash/size'):
        importer.import_vectors(**options)
    write_files(corpus)
    (options['dump_dir'] / 'vectors.sql').unlink()
    with pytest.raises(importer.ImportFailure, match='manifest path'):
        importer.import_vectors(**options)
    files['vectors.sql'] = ('vectors', "INSERT INTO source_document(id,name) VALUES(1,'a');")
    with pytest.raises(importer.ImportFailure, match='requires qwen UPDATE'):
        run(corpus)


def test_explicit_manifest_does_not_glob_sql(corpus):
    options, _ = corpus
    (options['dump_dir'] / 'unselected.sql').write_text('DROP TABLE sources;')
    assert run(corpus)['eligible_chunks'] == 2


def test_index_fingerprint_exact_contract_and_changes(corpus):
    options, _ = corpus
    index = options['index_path']
    digest = hashlib.sha256()
    with closing(sqlite3.connect(index)) as cx:
        records = [['source', *row] for row in cx.execute('SELECT id,slug,num_pages FROM sources ORDER BY id')]
        records += [['page', sid, page, hashlib.sha256(text.encode('utf-8')).hexdigest()] for sid, page, text in cx.execute('SELECT source_id,page_index,markdown FROM pages ORDER BY source_id,page_index')]
    for record in records:
        digest.update((json.dumps(record, ensure_ascii=False, separators=(',', ':')) + '\n').encode('utf-8'))
    before = index_fingerprint(index)
    assert before == digest.hexdigest()
    with closing(sqlite3.connect(index)) as cx:
        cx.execute('UPDATE pages SET markdown=? WHERE source_id=97 AND page_index=0', (BOOK + '!\n',)); cx.commit()
    assert index_fingerprint(index) != before


def test_cli_validate_only(corpus, capsys):
    options, _ = corpus
    write_files(corpus)
    assert importer.main(['--dump-dir', str(options['dump_dir']), '--manifest', str(options['manifest_path']), '--index', str(options['index_path']), '--output', str(options['output']), '--dimension', '3', '--validate-only']) == 0
    assert json.loads(capsys.readouterr().out)['status'] == 'validated'
    assert not options['output'].exists()


def test_output_cannot_overwrite_index(corpus):
    options, _ = corpus
    before = options['index_path'].read_bytes()
    with pytest.raises(importer.ImportFailure, match='must not overwrite'):
        run(corpus, output=options['index_path'])
    assert options['index_path'].read_bytes() == before


def test_error_report_cannot_overwrite_index_on_invalid_manifest(corpus):
    options, _ = corpus
    options['manifest_path'].write_text('invalid JSON')
    before = options['index_path'].read_bytes()
    with pytest.raises(importer.ImportFailure, match='must not overwrite'):
        importer.import_vectors(**dict(options, report_path=options['index_path']))
    assert options['index_path'].read_bytes() == before


def test_report_write_failure_preserves_old(corpus):
    options, _ = corpus
    run(corpus)
    old = options['output'].read_bytes()
    with pytest.raises(importer.ImportFailure, match='report write failed') as error:
        run(corpus, report_path=options['dump_dir'])
    assert error.value.report['report_write_failed'] is True
    assert options['output'].read_bytes() == old
    assert_clean(options)


def test_windows_sharing_violation_retries_only_publication(corpus, monkeypatch):
    options, _ = corpus
    calls = []
    real_replace = importer.os.replace
    def sharing(source, target):
        calls.append((source, target))
        if len(calls) < 3:
            exc = OSError('synthetic sharing violation')
            exc.winerror = 32
            raise exc
        real_replace(source, target)
    monkeypatch.setattr(importer.os, 'replace', sharing)
    monkeypatch.setattr(importer.time, 'sleep', lambda _: None)
    assert run(corpus)['status'] == 'published'
    assert len(calls) == 3
    assert rows(options['output'], 'PRAGMA integrity_check') == [('ok',)]


def test_empty_eligible_corpus_fatal_even_partial(corpus):
    _, files = corpus
    files['chunks.sql'] = ('chunks', chunks(chunk(content='short'), chunk(909, 22, 'short', None)))
    with pytest.raises(importer.ImportFailure, match='empty eligible'):
        run(corpus, allow_partial=True)


def test_snapshot_mismatch_fatal(corpus):
    options, _ = corpus
    write_files(corpus)
    manifest = json.loads(options['manifest_path'].read_text())
    manifest['files'][0]['snapshot_id'] = 'other'
    options['manifest_path'].write_text(json.dumps(manifest))
    with pytest.raises(importer.ImportFailure, match='mixed manifest snapshots'):
        importer.import_vectors(**options)


def test_empty_commands_counted_without_losing_import_rows(corpus):
    options, files = corpus
    for name, (role, sql) in list(files.items()):
        # Add the real dump `);;INSERT` boundary between independent statements.
        files[name] = (role, ';' + sql.replace(';\n', ';;\n') + ';')
    report = run(corpus)
    assert report['eligible_chunks'] == 2
    assert report['distinct_ids'] == {'chunks': 2, 'documents': 2, 'vectors': 2}
    expected = {'vectors': (2, 4, 6), 'chunks': (2, 3, 4), 'documents': (2, 3, 4)}
    for info in report['inputs']:
        assert (info['rows'], info['empty_statements'], info['statements']) == expected[info['role']]
    assert rows(options['output'], 'SELECT role,rows FROM inputs ORDER BY role') == [('chunks', 2), ('documents', 2), ('vectors', 2)]


def test_mapper_scans_unindexed_pages_once_for_many_chunks(corpus):
    options, _ = corpus
    before = options['index_path'].read_bytes()
    with closing(open_index(options['index_path'])) as index:
        # Reproduce the legacy schema: pages has neither PK nor secondary index.
        assert index.execute('PRAGMA index_list(pages)').fetchall() == []
        traced = []
        index.set_trace_callback(traced.append)
        mapper = Mapper(index)
        assert mapper._page_shingles.cache_info().currsize == 0
        pages_queries = [query for query in traced if 'FROM pages' in query]
        assert len(pages_queries) == 1
        initial = mapper.map(1, 'Book', BOOK, 1)
        article = mapper.map(22, 'еж здоровье птицы', ARTICLE, None)
        assert initial['mapping_status'] == article['mapping_status'] == 'mapped'
        for _ in range(100):
            assert mapper.map(1, 'Book', BOOK, 1) == initial
            assert mapper.map(22, 'еж здоровье птицы', ARTICLE, None) == article
        assert [query for query in traced if 'FROM pages' in query] == pages_queries
        assert len(traced) == 3  # sources, toc and the single pages scan
        assert mapper._page_shingles.cache_info().hits >= 300
    assert options['index_path'].read_bytes() == before


def test_mapper_page_shingles_lru_is_bounded_and_evicted_pages_still_map(corpus):
    options, _ = corpus
    count = PAGE_SHINGLE_CACHE_SIZE + 4
    with closing(sqlite3.connect(options['index_path'])) as cx:
        cx.execute('DELETE FROM pages WHERE source_id=97')
        cx.executemany('INSERT INTO pages VALUES(?,?,?)', ((97, page, prose(f'page{page}word')) for page in range(count)))
        cx.commit()
    with closing(open_index(options['index_path'])) as index:
        mapper = Mapper(index)
        first = mapper.map(1, 'Book', prose('page0word'), 1)
        assert first['mapping_status'] == 'mapped'
        for page in range(1, count):
            mapped = mapper.map(1, 'Book', prose(f'page{page}word'), page + 1)
            assert (mapped['mapping_status'], mapped['page_index']) == ('mapped', page)
        cache = mapper._page_shingles.cache_info()
        assert cache.maxsize == cache.currsize == PAGE_SHINGLE_CACHE_SIZE
        assert cache.misses == count
        assert mapper.map(1, 'Book', prose('page0word'), 1) == first
        assert mapper._page_shingles.cache_info().misses == cache.misses + 2


def test_empty_cached_page_exists_but_has_no_text_evidence(corpus):
    options, _ = corpus
    with closing(sqlite3.connect(options['index_path'])) as cx:
        cx.execute('UPDATE pages SET markdown=? WHERE source_id=97 AND page_index=0', ('',))
        cx.commit()
    with closing(open_index(options['index_path'])) as index:
        mapper = Mapper(index, {1: {'slug': 'peisak_disease_of_pigs', 'page_index': 0, 'reason': 'synthetic'}})
        mapped = mapper.map(1, 'Book', BOOK, 1)
        assert mapped['mapping_status'] == 'unmapped'
        evidence = json.loads(mapped['mapping_evidence'])
        assert evidence['reason'] == 'insufficient_overlap'
        assert evidence['candidates'] == [{'page_index': 0, 'overlap': 0.0}]


def test_document_summary_uses_mapping_pass_instead_of_repeated_chunk_scans(corpus, monkeypatch):
    options, files = corpus
    # A mixed document, a wholly unmapped document and an unused document.
    files['chunks.sql'] = ('chunks', files['chunks.sql'][1] + chunks(chunk(555, 1, 'short', 1), chunk(556, 999, BOOK, 1)))
    files['documents.sql'] = ('documents', files['documents.sql'][1] + "INSERT INTO source_document(id,name) VALUES(999,'Unmapped'),(998,'Unused');")
    files['vectors.sql'] = ('vectors', files['vectors.sql'][1] + vector(555) + vector(556))
    traced = []
    real_connect = sqlite3.connect
    def connect(*args, **kwargs):
        cx = real_connect(*args, **kwargs)
        cx.set_trace_callback(traced.append)
        return cx
    monkeypatch.setattr(importer.sqlite3, 'connect', connect)
    run(corpus, allow_partial=True)
    assert not any('SELECT DISTINCT source_slug FROM chunks WHERE source_document_id=' in query or "SELECT 1 FROM chunks WHERE source_document_id=" in query for query in traced)
    assert rows(options['output'], 'SELECT source_document_id,source_slug,mapping_status FROM documents ORDER BY source_document_id') == [
        (1, 'peisak_disease_of_pigs', 'unmapped'),
        (22, 'vic_articles_avian', 'mapped'),
        (998, None, 'unmapped'),
        (999, None, 'unmapped'),
    ]


def test_cached_pages_scan_still_indexes_article_headings(corpus):
    options, _ = corpus
    with closing(sqlite3.connect(options['index_path'])) as cx:
        cx.execute('DELETE FROM toc')
        cx.execute('UPDATE pages SET markdown=? WHERE source_id=43 AND page_index=0', ('# Ёж: здоровье птицы!\n' + ARTICLE,))
        cx.commit()
    with closing(open_index(options['index_path'])) as index:
        mapped = Mapper(index).map(22, 'еж здоровье ПТИЦЫ', ARTICLE, None)
        assert (mapped['mapping_status'], mapped['source_id'], mapped['page_index']) == ('mapped', 43, 0)
