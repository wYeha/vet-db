"""Evaluate saved query embeddings offline; never calls an embedding provider.

Input JSON: [{q, embedding, variant?}]. Optional judgments enable page-level
metrics scoped to supplied labels; unjudged queries remain UNKNOWN.
"""
import argparse
import json
import os
from contextlib import closing
from pathlib import Path
import sqlite3
import sys
import time


def validate_queries(queries, dimension, normalize):
    if not isinstance(queries, list) or not queries:
        raise ValueError('queries must be a nonempty list')
    validated, seen = [], set()
    for query in queries:
        if (not isinstance(query, dict) or not isinstance(query.get('q'), str)
                or not query['q'].strip()
                or not isinstance(query.get('variant', 'plain'), str)
                or not query.get('variant', 'plain').strip()
                or not isinstance(query.get('embedding'), list)
                or len(query['embedding']) != dimension):
            raise ValueError('invalid saved query: expected nonempty q/variant and embedding')
        key = (query['q'], query.get('variant', 'plain'))
        for value in key:
            value.encode('utf-8')
        if key in seen:
            raise ValueError('duplicate (q, variant) in queries')
        seen.add(key)
        validated.append((query, normalize(query['embedding'])))
    return validated


def validate_judgments(items, query_names):
    if not isinstance(items, list):
        raise ValueError('judgments must be a list')
    judgments = {}
    for item in items:
        if (not isinstance(item, dict) or set(item) != {'q', 'label', 'relevant_pages'}
                or not isinstance(item['q'], str) or not item['q'].strip()
                or not isinstance(item['label'], str)
                or item['label'] not in ('positive', 'negative')
                or not isinstance(item['relevant_pages'], list)):
            raise ValueError('invalid judgment: expected q, label and relevant_pages')
        q, pages = item['q'], item['relevant_pages']
        if q in judgments:
            raise ValueError('duplicate q in judgments')
        if q not in query_names:
            raise ValueError('unknown q in judgments')
        if bool(pages) != (item['label'] == 'positive'):
            raise ValueError('positive requires pages; negative requires an empty list')
        seen = set()
        for page in pages:
            if (not isinstance(page, dict) or set(page) != {'source_id', 'page_index'}
                    or type(page['source_id']) is not int or page['source_id'] <= 0
                    or type(page['page_index']) is not int or page['page_index'] < 0):
                raise ValueError('invalid relevant page: integer source_id > 0 and page_index >= 0 required')
            pair = (page['source_id'], page['page_index'])
            if pair in seen:
                raise ValueError('duplicate relevant page')
            seen.add(pair)
        judgments[q] = item
    return judgments


def validate_pages(judgments, index):
    # A separate read-only connection checks actual page keys, including unmapped pages.
    with closing(sqlite3.connect(index.resolve().as_uri() + '?mode=ro', uri=True)) as cx:
        cx.execute('BEGIN')
        for item in judgments.values():
            for page in item['relevant_pages']:
                if cx.execute('SELECT 1 FROM pages WHERE source_id=? AND page_index=?',
                              (page['source_id'], page['page_index'])).fetchone() is None:
                    raise ValueError('relevant page does not exist in index pages')


def page_metrics(hits, judgment, k):
    pages = list(dict.fromkeys((h['source_id'], h['page_index']) for h in hits))[:k]
    result = {'judgment': 'UNKNOWN', 'relevant_pages': None, 'recall_at_k': None,
              'mrr_at_k': None, 'negative_has_hits': None}
    if judgment is None:
        return result
    result.update(judgment=judgment['label'], relevant_pages=judgment['relevant_pages'])
    if judgment['label'] == 'negative':
        result['negative_has_hits'] = bool(pages)
    else:
        relevant = {(p['source_id'], p['page_index']) for p in judgment['relevant_pages']}
        result['recall_at_k'] = len(set(pages) & relevant) / len(relevant)
        result['mrr_at_k'] = next((1 / rank for rank, page in enumerate(pages, 1)
                                   if page in relevant), 0.0)
    return result


def aggregate_metrics(records, k):
    names = {r['q'] for r in records}
    judged = {r['q'] for r in records if r['judgment'] != 'UNKNOWN'}
    variants = {}
    for record in records:
        variants.setdefault(record['variant'], []).append(record)
    by_variant = {}
    for variant, rows in variants.items():
        positives = [r for r in rows if r['judgment'] == 'positive']
        negatives = [r for r in rows if r['judgment'] == 'negative']
        negative_hits = sum(r['negative_has_hits'] for r in negatives)
        by_variant[variant] = {
            'positive_count': len(positives), 'negative_count': len(negatives),
            'unknown_count': len(rows) - len(positives) - len(negatives),
            'positive_metric_denominator': len(positives),
            'mean_recall_at_k': (sum(r['recall_at_k'] for r in positives) / len(positives)
                                 if positives else None),
            'mean_mrr_at_k': (sum(r['mrr_at_k'] for r in positives) / len(positives)
                              if positives else None),
            'negative_with_hits_count': negative_hits,
            'negative_hit_rate_denominator': len(negatives),
            'negative_hit_rate': negative_hits / len(negatives) if negatives else None,
        }
    return {'k': k, 'scope': 'provided_judgments_only', 'query_count': len(names),
            'query_variant_count': len(records), 'judged_query_count': len(judged),
            'unjudged_query_count': len(names - judged), 'by_variant': by_variant}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--queries', required=True, type=Path)
    parser.add_argument('--output', required=True, type=Path)
    parser.add_argument('--judgments', type=Path)
    parser.add_argument('--index', default='data/index.db', type=Path)
    parser.add_argument('--vectors', default='data/vectors.db', type=Path)
    parser.add_argument('--limit', default=5, type=int, choices=range(1, 51))
    args = parser.parse_args(argv)
    protected = {args.queries.resolve(), args.index.resolve(), args.vectors.resolve()}
    if args.judgments is not None:
        protected.add(args.judgments.resolve())
    if (args.output.resolve() in protected
            or (args.output.exists() and any(path.exists() and os.path.samefile(args.output, path)
                                             for path in protected))):
        parser.error('output must not overwrite queries, judgments or databases')

    os.environ['PYTHON_DOTENV_DISABLED'] = '1'
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'backend'))
    from app import config
    from app.vectors import DIMENSION, VectorError, VectorStore, normalize

    config.DB_PATH = str(args.index.resolve())
    config.VECTOR_DB_PATH = str(args.vectors.resolve())
    config.VECTOR_SEARCH_ENABLED = True
    try:
        validated = validate_queries(json.loads(args.queries.read_text(encoding='utf-8')),
                                     DIMENSION, normalize)
        judgments = (validate_judgments(
            json.loads(args.judgments.read_text(encoding='utf-8')),
            {query['q'] for query, _ in validated}) if args.judgments is not None else {})
        if args.judgments is not None:
            validate_pages(judgments, args.index)
    except (OSError, ValueError, OverflowError, sqlite3.Error, VectorError) as exc:
        parser.error(f'invalid evaluation input: {exc}')

    start = time.perf_counter()
    try:
        snapshot = VectorStore().get()
    except VectorError as exc:
        parser.error(f'vector index unavailable: {exc.code}')
    report = {'corpus_id': snapshot.corpus_id, 'mapped_chunks': len(snapshot.rows),
              'partial_coverage': snapshot.partial_coverage,
              'load_seconds': time.perf_counter() - start,
              'evaluation': ('explicit_judgments' if args.judgments is not None
                             else 'manual_review_required'), 'queries': []}
    for query, embedding in validated:
        start = time.perf_counter()
        hits = snapshot.search(embedding, args.limit)
        report['queries'].append({'q': query['q'], 'variant': query.get('variant', 'plain'),
                                  'local_search_seconds': time.perf_counter() - start,
                                  'hits': hits,
                                  **page_metrics(hits, judgments.get(query['q']), args.limit)})
    report['metrics'] = aggregate_metrics(report['queries'], args.limit)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
    print(f"Evaluated {len(validated)} query variants against {len(snapshot.rows)} mapped chunks. "
          f"Judged questions: {len(judgments)}.")
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
