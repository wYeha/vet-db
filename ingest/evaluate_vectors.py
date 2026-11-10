"""Evaluate saved query embeddings offline; never calls an embedding provider.

Input JSON: [{q, embedding, variant?}]. Output is ranked evidence for manual
review, not an automatic claim of semantic relevance or measured recall.
"""
import argparse
import json
import os
from pathlib import Path
import sys
import time


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--queries', required=True, type=Path)
    parser.add_argument('--output', required=True, type=Path)
    parser.add_argument('--index', default='data/index.db', type=Path)
    parser.add_argument('--vectors', default='data/vectors.db', type=Path)
    parser.add_argument('--limit', default=5, type=int, choices=range(1, 51))
    args = parser.parse_args(argv)
    protected = {args.queries.resolve(), args.index.resolve(), args.vectors.resolve()}
    if (args.output.resolve() in protected
            or (args.output.exists() and any(path.exists() and os.path.samefile(args.output, path)
                                             for path in protected))):
        parser.error('output must not overwrite queries or databases')

    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'backend'))
    from app import config
    from app.vectors import DIMENSION, VectorStore, normalize

    config.DB_PATH = str(args.index.resolve())
    config.VECTOR_DB_PATH = str(args.vectors.resolve())
    config.VECTOR_SEARCH_ENABLED = True
    queries = json.loads(args.queries.read_text(encoding='utf-8'))
    if not isinstance(queries, list) or not queries:
        parser.error('queries must be a nonempty list')
    validated = []
    for query in queries:
        if (not isinstance(query, dict) or not isinstance(query.get('q'), str)
                or not isinstance(query.get('embedding'), list)
                or len(query['embedding']) != DIMENSION):
            parser.error('invalid saved query')
        validated.append((query, normalize(query['embedding'])))

    start = time.perf_counter()
    snapshot = VectorStore().get()
    report = {'corpus_id': snapshot.corpus_id, 'mapped_chunks': len(snapshot.rows),
              'partial_coverage': snapshot.partial_coverage,
              'load_seconds': time.perf_counter() - start,
              'evaluation': 'manual_review_required', 'queries': []}
    for query, embedding in validated:
        start = time.perf_counter()
        hits = snapshot.search(embedding, args.limit)
        report['queries'].append({'q': query['q'], 'variant': query.get('variant', 'plain'),
                                  'local_search_seconds': time.perf_counter() - start,
                                  'hits': hits})
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
    print(f"Evaluated {len(validated)} queries against {len(snapshot.rows)} mapped chunks; manual review required.")
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
