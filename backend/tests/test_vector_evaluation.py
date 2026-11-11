"""The offline report must never overwrite input data through an alias."""
import json
import os
from pathlib import Path
import sqlite3
import struct
import subprocess
import sys

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / 'ingest' / 'evaluate_vectors.py'
EMBEDDING = [1.0] + [0.0] * 2559


def run_cli(queries, labels, index, vectors, output):
    return subprocess.run([sys.executable, str(SCRIPT), '--queries', str(queries),
                           '--judgments', str(labels), '--index', str(index),
                           '--vectors', str(vectors), '--output', str(output),
                           '--limit', '1'], capture_output=True, timeout=15)


@pytest.mark.parametrize('target', ['queries', 'index', 'vectors', 'judgments'])
def test_evaluation_rejects_output_hardlink(tmp_path, target):
    inputs = {name: tmp_path / (name + '.input')
              for name in ('queries', 'index', 'vectors', 'judgments')}
    for name, path in inputs.items():
        path.write_bytes(('unchanged-' + name).encode())
    before = {name: path.read_bytes() for name, path in inputs.items()}
    output = tmp_path / 'report.json'
    try:
        os.link(inputs[target], output)
    except OSError:
        pytest.skip('hardlinks unavailable on this filesystem')
    script = Path(__file__).resolve().parents[2] / 'ingest' / 'evaluate_vectors.py'
    result = subprocess.run([sys.executable, str(script), '--queries', str(inputs['queries']),
                             '--index', str(inputs['index']), '--vectors', str(inputs['vectors']),
                             '--judgments', str(inputs['judgments']),
                             '--output', str(output)], capture_output=True, timeout=15)
    assert result.returncode == 2
    assert b'output must not overwrite' in result.stderr
    assert {name: path.read_bytes() for name, path in inputs.items()} == before
    assert output.read_bytes() == before[target]


def test_metrics_count_unique_pages_and_keep_uncovered_relevant_pages(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2]))
    from ingest.evaluate_vectors import aggregate_metrics, page_metrics

    pages = [{'source_id': source, 'page_index': 0} for source in (1, 2, 3)]
    positive = {'label': 'positive', 'relevant_pages': pages[1:]}
    negative = {'label': 'negative', 'relevant_pages': []}
    hits = [pages[0], pages[0], pages[1], pages[2]]
    records = [
        dict(q='a', variant='plain', **page_metrics(hits, positive, 2)),
        dict(q='a', variant='instruct', **page_metrics(hits[2:], positive, 2)),
        dict(q='b', variant='plain', **page_metrics(hits, negative, 2)),
        dict(q='c', variant='plain', **page_metrics(hits, None, 2)),
    ]
    metrics = aggregate_metrics(records, 2)
    assert metrics['judged_query_count'] == 2
    assert metrics['unjudged_query_count'] == 1
    plain = metrics['by_variant']['plain']
    assert plain['mean_recall_at_k'] == plain['mean_mrr_at_k'] == 0.5
    assert plain['positive_metric_denominator'] == plain['negative_hit_rate_denominator'] == 1
    assert plain['negative_hit_rate'] == 1
    assert records[3]['judgment'] == 'UNKNOWN'
    assert records[3]['recall_at_k'] is None
    instructed = metrics['by_variant']['instruct']
    assert instructed['mean_recall_at_k'] == instructed['mean_mrr_at_k'] == 1
    assert instructed['negative_hit_rate'] is None


@pytest.mark.parametrize('field', ['q', 'variant'])
def test_surrogate_in_query_preserves_existing_report(tmp_path, field):
    queries, labels, output = (tmp_path / name for name in ('queries.json', 'labels.json', 'out.json'))
    query = {'q': 'question', 'embedding': EMBEDDING}
    query[field] = chr(0xD800)
    queries.write_text(json.dumps([query]), encoding='utf-8')
    labels.write_text('[]', encoding='utf-8')
    output.write_bytes(b'previous report')
    result = run_cli(queries, labels, tmp_path / 'index.db', tmp_path / 'vectors.db', output)
    assert result.returncode == 2
    assert b'invalid evaluation input' in result.stderr
    assert output.read_bytes() == b'previous report'


@pytest.mark.parametrize('page_index', [False, -1, 99])
def test_invalid_judgment_preserves_existing_report(tmp_path, page_index):
    queries, labels, output = (tmp_path / name for name in ('queries.json', 'labels.json', 'out.json'))
    queries.write_text(json.dumps([{'q': 'question', 'embedding': EMBEDDING}]), encoding='utf-8')
    labels.write_text(json.dumps([{'q': 'question', 'label': 'positive',
                                  'relevant_pages': [{'source_id': 1, 'page_index': page_index}]}]),
                      encoding='utf-8')
    index = tmp_path / 'index.db'
    with sqlite3.connect(index) as cx:
        cx.executescript("CREATE TABLE pages(source_id,page_index,markdown); INSERT INTO pages VALUES(1,0,'text');")
    output.write_bytes(b'previous report')
    result = run_cli(queries, labels, index, tmp_path / 'vectors.db', output)
    assert result.returncode == 2
    assert b'relevant page' in result.stderr
    assert output.read_bytes() == b'previous report'


def test_cli_reports_partial_judgments_and_uncovered_relevant_page(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(SCRIPT.parents[1]))
    from ingest.ingest_vectors import SCHEMA
    from ingest.vector_mapping import fingerprint_connection

    index, vectors = tmp_path / 'index.db', tmp_path / 'vectors.db'
    with sqlite3.connect(index) as cx:
        cx.executescript("""
            CREATE TABLE sources(id,slug,title,num_pages);
            CREATE TABLE pages(source_id,page_index,markdown);
            INSERT INTO sources VALUES(1,'book','Book',2);
            INSERT INTO pages VALUES(1,0,'mapped text'),(1,1,'unmapped text');
        """)
        fingerprint = fingerprint_connection(cx)
    with sqlite3.connect(vectors) as cx:
        cx.executescript(SCHEMA)
        cx.executemany('INSERT INTO meta VALUES(?,?)', {
            'schema_version': '1', 'model': 'qwen/qwen3-embedding-4b',
            'dimension': '2560', 'dtype': '<f4', 'corpus_id': 'synthetic',
            'partial_coverage': 'true', 'index_fingerprint': fingerprint,
        }.items())
        cx.execute("""INSERT INTO chunks VALUES(1,1,'mapped text',1,1,1,'book',0,
                      'mapped','text_evidence','{}',?)""", (struct.pack('<2560f', *EMBEDDING),))
    queries, labels, output = (tmp_path / name for name in ('queries.json', 'labels.json', 'out.json'))
    queries.write_text(json.dumps([{'q': q, 'embedding': EMBEDDING} for q in ('judged', 'unknown')]),
                       encoding='utf-8')
    labels.write_text(json.dumps([{'q': 'judged', 'label': 'positive', 'relevant_pages': [
        {'source_id': 1, 'page_index': 0}, {'source_id': 1, 'page_index': 1}]}]), encoding='utf-8')
    result = run_cli(queries, labels, index, vectors, output)
    assert result.returncode == 0, result.stderr.decode(errors='replace')
    report = json.loads(output.read_text(encoding='utf-8'))
    assert report['partial_coverage']
    assert report['queries'][1]['judgment'] == 'UNKNOWN'
    plain = report['metrics']['by_variant']['plain']
    assert plain['mean_recall_at_k'] == 0.5
    assert plain['mean_mrr_at_k'] == 1.0
