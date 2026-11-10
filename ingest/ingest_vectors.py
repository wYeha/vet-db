"""Offline vector import. No network clients, dotenv, or main ingest imports.

Manifest JSON: {corpus_id: str, snapshot_id: str, files: [
  {path: relative_path, role: documents|chunks|vectors, sha256: hex, size?: int}
]}. Only explicitly selected, hash-verified files are imported. This does not
certify completeness of an external inventory. Overrides are documented in
vector_mapping.load_overrides. --dimension is for synthetic fixture corpora.
"""
import argparse
from collections import Counter
from contextlib import closing
import hashlib
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import struct
import sys
import tempfile
import time

if __package__:
    from .sql_dump_parser import DumpError, DumpParser
    from .vector_mapping import Mapper, THRESHOLDS, fingerprint_connection, load_overrides, open_index
else:
    from sql_dump_parser import DumpError, DumpParser
    from vector_mapping import Mapper, THRESHOLDS, fingerprint_connection, load_overrides, open_index


MODEL = 'qwen/qwen3-embedding-4b'
SCHEMA = """
CREATE TABLE meta(key TEXT PRIMARY KEY,value TEXT);
CREATE TABLE chunks(chunk_id INTEGER PRIMARY KEY,source_document_id INTEGER,
 content TEXT,chunk_number INTEGER,raw_page_number INTEGER,source_id INTEGER,
 source_slug TEXT,page_index INTEGER,mapping_status TEXT,mapping_method TEXT,
 mapping_evidence TEXT,embedding BLOB);
CREATE TABLE documents(source_document_id INTEGER PRIMARY KEY,name TEXT,
 source_slug TEXT,mapping_status TEXT);
CREATE TABLE inputs(path TEXT PRIMARY KEY,sha256 TEXT,size INTEGER,role TEXT,rows INTEGER);
CREATE INDEX chunks_page ON chunks(source_id,page_index);
CREATE TEMP TABLE chunk_seen(id INTEGER PRIMARY KEY,semantic TEXT);
CREATE TEMP TABLE document_seen(id INTEGER PRIMARY KEY,semantic TEXT);
CREATE TEMP TABLE vectors(id INTEGER PRIMARY KEY,embedding BLOB,signature TEXT);
"""


class ImportFailure(ValueError):
    def __init__(self, message, report=None):
        super().__init__(message)
        self.report = report


def integer(value, field, nullable=False, minimum=1):
    if value is None and nullable:
        return None
    if not isinstance(value, str) or not re.fullmatch(r'[+-]?\d+', value):
        raise ImportFailure(f'invalid integer field: {field}')
    try:
        number = int(value)
    except ValueError:
        raise ImportFailure(f'invalid integer field: {field}') from None
    if not minimum <= number <= 9223372036854775807:
        raise ImportFailure(f'integer out of range: {field}')
    return number


def vector_blob(value, dimension):
    if isinstance(value, str):
        text = value.strip()
        if not (text.startswith('[') and text.endswith(']')):
            raise ImportFailure('invalid vector array')
        value = text[1:-1].split(',') if text[1:-1].strip() else []
    if not isinstance(value, list) or len(value) != dimension:
        raise ImportFailure('invalid vector dimension')
    numbers = []
    for component in value:
        if not isinstance(component, str) or not re.fullmatch(r'\s*[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?\s*', component):
            raise ImportFailure('invalid vector component')
        number = float(component)
        if not math.isfinite(number):
            raise ImportFailure('nonfinite vector')
        numbers.append(number)
    # Validate in the stored precision before normalization as well.
    try:
        raw = struct.pack(f'<{dimension}f', *numbers)
    except (OverflowError, struct.error):
        raise ImportFailure('vector overflows float32') from None
    numbers = struct.unpack(f'<{dimension}f', raw)
    norm = math.hypot(*numbers)
    if not math.isfinite(norm) or norm == 0:
        raise ImportFailure('zero/nonfinite float32 vector norm')
    blob = struct.pack(f'<{dimension}f', *(number / norm for number in numbers))
    stored = struct.unpack(f'<{dimension}f', blob)
    if not all(math.isfinite(number) for number in stored) or math.hypot(*stored) == 0:
        raise ImportFailure('invalid normalized float32 vector')
    return blob, hashlib.sha256(raw).hexdigest()


def read_manifest(path, dump_dir):
    manifest = json.loads(Path(path).read_text(encoding='utf-8'))
    if not isinstance(manifest, dict) or any(not isinstance(manifest.get(key), str) or not manifest[key].strip() for key in ('corpus_id', 'snapshot_id')):
        raise ImportFailure('manifest requires corpus_id and snapshot_id')
    files = manifest.get('files')
    if not isinstance(files, list) or not files:
        raise ImportFailure('manifest requires explicit files')
    root = Path(dump_dir).resolve()
    selected, paths = [], set()
    for entry in files:
        if not isinstance(entry, dict) or not {'path', 'role', 'sha256'} <= entry.keys():
            raise ImportFailure('invalid manifest entry')
        if entry['role'] not in ('chunks', 'documents', 'vectors') or not isinstance(entry['path'], str) or not isinstance(entry['sha256'], str) or not re.fullmatch('[0-9a-fA-F]{64}', entry['sha256']):
            raise ImportFailure('invalid manifest role/path/hash')
        relative = Path(entry['path'])
        target = (root / relative).resolve()
        if relative.is_absolute() or not target.is_relative_to(root) or target in paths or not target.is_file():
            raise ImportFailure('missing/duplicate/unsafe manifest path')
        if 'snapshot_id' in entry and entry['snapshot_id'] != manifest['snapshot_id']:
            raise ImportFailure('mixed manifest snapshots')
        if 'size' in entry and (type(entry['size']) is not int or entry['size'] < 0):
            raise ImportFailure('invalid manifest size')
        selected.append((entry, target))
        paths.add(target)
    if {entry['role'] for entry, _ in selected} != {'documents', 'chunks', 'vectors'}:
        raise ImportFailure('manifest requires documents, chunks and vectors roles')
    return manifest, selected


def aliases(left, right):
    left, right = Path(left).resolve(), Path(right).resolve()
    return left == right or (left.exists() and right.exists() and os.path.samefile(left, right))


class HashedReader:
    def __init__(self, stream):
        self.stream, self.hash, self.size = stream, hashlib.sha256(), 0

    def read(self, size):
        block = self.stream.read(size)
        self.hash.update(block)
        self.size += len(block)
        return block


def semantic(values):
    return json.dumps(values, ensure_ascii=False, sort_keys=True, separators=(',', ':'))


def ingest_file(cx, entry, path, dimension, report, max_bytes):
    info = {'path': entry['path'], 'role': entry['role'], 'expected_sha256': entry['sha256'], 'rows': 0}
    report['inputs'].append(info)
    with path.open('rb') as stream:
        reader = HashedReader(stream)
        parser = DumpParser(reader, path, max_bytes=max_bytes)
        info.update(parser.stats)
        parser.stats = info
        for row in parser:
            values = row.values.copy()
            ident = integer(values['id'], 'id')
            values['id'] = ident
            role = entry['role']
            if role == 'vectors':
                if row.operation != 'update':
                    raise ImportFailure('vectors role requires qwen UPDATE')
                try:
                    blob, signature = vector_blob(values[DumpParser.VECTOR_COLUMN], dimension)
                except ImportFailure:
                    report['invalid_vectors'].append(ident)
                    raise
                old = cx.execute('SELECT signature FROM vectors WHERE id=?', (ident,)).fetchone()
                if old:
                    if old[0] != signature:
                        report['conflicts'].append({'role': role, 'id': ident})
                        raise ImportFailure('conflicting duplicate vector id')
                    report['duplicates'][role] += 1
                else:
                    cx.execute('INSERT INTO vectors VALUES(?,?,?)', (ident, blob, signature))
            else:
                table = 'source_document' if role == 'documents' else 'knowledge_base_chunks'
                if row.operation != 'insert' or row.table != table:
                    raise ImportFailure('manifest role/table mismatch')
                if role == 'documents':
                    if not isinstance(values['name'], str) or not values['name'].strip():
                        raise ImportFailure('empty/invalid document name')
                else:
                    if not isinstance(values['content'], str) or not values['content'].strip():
                        raise ImportFailure('empty/invalid chunk text')
                    values['source_document_id'] = integer(values['source_document_id'], 'source_document_id')
                    values['page_number'] = integer(values['page_number'], 'page_number', nullable=True)
                    values['chunk_number'] = integer(values['chunk_number'], 'chunk_number', nullable=True, minimum=0)
                seen = 'document_seen' if role == 'documents' else 'chunk_seen'
                canonical = semantic(values)
                # Table name is a fixed internal constant, never dump input.
                old = cx.execute(f'SELECT semantic FROM {seen} WHERE id=?', (ident,)).fetchone()
                if old:
                    if old[0] != canonical:
                        report['conflicts'].append({'role': role, 'id': ident})
                        raise ImportFailure('conflicting duplicate text/document id')
                    report['duplicates'][role] += 1
                else:
                    cx.execute(f'INSERT INTO {seen} VALUES(?,?)', (ident, canonical))
                    if role == 'documents':
                        cx.execute('INSERT INTO documents(source_document_id,name,mapping_status) VALUES(?,?,?)', (ident, values['name'], 'unmapped'))
                    else:
                        cx.execute('INSERT INTO chunks(chunk_id,source_document_id,content,chunk_number,raw_page_number,mapping_status) VALUES(?,?,?,?,?,?)', (ident, values['source_document_id'], values['content'], values['chunk_number'], values['page_number'], 'unmapped'))
        info.update(parser.stats)
        info.update(sha256=reader.hash.hexdigest(), size=reader.size)
    if info['sha256'].lower() != entry['sha256'].lower() or ('size' in entry and entry['size'] != info['size']):
        raise ImportFailure('manifest hash/size mismatch')
    cx.execute('INSERT INTO inputs VALUES(?,?,?,?,?)', (entry['path'], info['sha256'], info['size'], entry['role'], info['rows']))


def ids(cx, query):
    return [row[0] for row in cx.execute(query)]


def map_and_validate(cx, index, overrides, report, allow_partial):
    report['text_ids_without_vectors'] = ids(cx, 'SELECT chunk_id FROM chunks EXCEPT SELECT id FROM vectors ORDER BY 1')
    report['vector_ids_without_text'] = ids(cx, 'SELECT id FROM vectors EXCEPT SELECT chunk_id FROM chunks ORDER BY 1')
    report['missing_documents'] = ids(cx, 'SELECT DISTINCT c.source_document_id FROM chunks c LEFT JOIN documents d USING(source_document_id) WHERE d.source_document_id IS NULL ORDER BY 1')
    report['distinct_ids'] = {key: cx.execute(query).fetchone()[0] for key, query in {
        'chunks': 'SELECT COUNT(*) FROM chunks', 'documents': 'SELECT COUNT(*) FROM documents', 'vectors': 'SELECT COUNT(*) FROM vectors'}.items()}
    if report['vector_ids_without_text'] or report['missing_documents']:
        raise ImportFailure('vectors without text or missing source documents')
    cx.execute('UPDATE chunks SET embedding=(SELECT embedding FROM vectors WHERE id=chunk_id)')
    mapper = Mapper(index, overrides)
    coverage = Counter()
    sources = {}
    document_slugs = {}
    by_source = {}
    unresolved = []
    for row in cx.execute('SELECT c.chunk_id,c.source_document_id,c.content,c.raw_page_number,d.name FROM chunks c JOIN documents d USING(source_document_id) ORDER BY c.chunk_id'):
        ident, did, content, raw_page, name = row
        mapping = mapper.map(did, name, content, raw_page)
        cx.execute('UPDATE chunks SET source_id=:source_id,source_slug=:source_slug,page_index=:page_index,mapping_status=:mapping_status,mapping_method=:mapping_method,mapping_evidence=:mapping_evidence WHERE chunk_id=:chunk_id', dict(mapping, chunk_id=ident))
        status = mapping['mapping_status']
        if mapping['source_slug'] is not None:
            document_slugs.setdefault(did, set()).add(mapping['source_slug'])
        coverage[status] += 1
        key = str(did)
        counts = sources.setdefault(key, {'mapped': 0, 'unmapped': 0, 'ambiguous': 0, 'reasons': {}})
        counts[status] += 1
        evidence = json.loads(mapping['mapping_evidence'])
        source_key = mapping['source_slug'] or evidence.get('candidate_slug') or '<unresolved>'
        source_counts = by_source.setdefault(source_key, {'mapped': 0, 'unmapped': 0, 'ambiguous': 0, 'reasons': {}})
        source_counts[status] += 1
        if status != 'mapped':
            reason = evidence['reason']
            counts['reasons'][reason] = counts['reasons'].get(reason, 0) + 1
            source_counts['reasons'][reason] = source_counts['reasons'].get(reason, 0) + 1
            unresolved.append({'chunk_id': ident, 'source_document_id': did, 'status': status, 'reason': reason})
    for did, in cx.execute('SELECT source_document_id FROM documents'):
        # Summaries come from the mapping pass, avoiding two unindexed scans of
        # the text-heavy chunks table for each source document.
        slugs = sorted(document_slugs.get(did, ()))
        counts = sources.get(str(did), {})
        status = 'mapped' if slugs and not (counts.get('unmapped', 0) or counts.get('ambiguous', 0)) else 'unmapped'
        cx.execute('UPDATE documents SET source_slug=?,mapping_status=? WHERE source_document_id=?', (slugs[0] if len(slugs) == 1 else None, status, did))
    eligible = cx.execute("SELECT COUNT(*) FROM chunks WHERE mapping_status='mapped' AND embedding IS NOT NULL").fetchone()[0]
    report.update(mapping=dict(coverage), mapping_by_document=sources, mapping_by_source=by_source,
                  unresolved=unresolved, eligible_chunks=eligible)
    partial = bool(unresolved or report['text_ids_without_vectors'])
    report['partial_coverage'] = partial
    if not eligible:
        raise ImportFailure('empty eligible corpus')
    if partial and not allow_partial:
        raise ImportFailure('partial corpus requires --allow-partial')


def publish(temp_path, output):
    for attempt in range(3):
        try:
            os.replace(temp_path, output)
            return
        except OSError as exc:
            if getattr(exc, 'winerror', None) not in (32, 33) or attempt == 2:
                raise ImportFailure('atomic publication failed; previous artifact preserved') from None
            time.sleep(0.1 * (attempt + 1))


def write_report(path, report):
    if path:
        try:
            Path(path).parent.mkdir(parents=True, exist_ok=True)
            Path(path).write_text(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True) + '\n', encoding='utf-8')
        except OSError:
            raise ImportFailure('report write failed') from None


def import_vectors(*, dump_dir, manifest_path, index_path, output, dimension=2560,
                   model=MODEL, mapping_overrides=None, report_path=None,
                   allow_partial=False, validate_only=False, max_bytes=16 * 1024 * 1024):
    report = {'status': 'validating', 'inputs': [], 'duplicates': {'chunks': 0, 'documents': 0, 'vectors': 0},
              'conflicts': [], 'invalid_vectors': [], 'thresholds': THRESHOLDS,
              'excluded': ['drugs', 'images', 'binary_pg_dump'], 'inventory_verified': False}
    temporary = None
    report_writable = False
    try:
        # Check known aliases before any parse can fail and write its report.
        protected = [index_path, manifest_path]
        if mapping_overrides:
            protected.append(mapping_overrides)
        if any(aliases(output, path) for path in protected) or (report_path and any(aliases(report_path, path) for path in [output, *protected])):
            report_path = None
            raise ImportFailure('output/report must not overwrite index or inputs')
        if type(dimension) is not int or not 1 <= dimension <= 65536:
            raise ImportFailure('invalid dimension')
        manifest, selected = read_manifest(manifest_path, dump_dir)
        output = Path(output).resolve()
        protected = [path for _, path in selected]
        if any(aliases(output, path) for path in protected) or (report_path and any(aliases(report_path, path) for path in protected)):
            # Do not write a report either if its path aliases an input.
            report_path = None
            raise ImportFailure('output/report must not overwrite index or inputs')
        report_writable = True
        report.update(corpus_id=manifest['corpus_id'], snapshot_id=manifest['snapshot_id'], dimension=dimension, model=model)
        overrides = load_overrides(mapping_overrides)
        output.parent.mkdir(parents=True, exist_ok=True)
        handle, filename = tempfile.mkstemp(prefix=output.name + '.', suffix='.vector-build', dir=output.parent)
        os.close(handle)
        temporary = Path(filename)
        with closing(sqlite3.connect(temporary)) as cx, closing(open_index(index_path)) as index:
            cx.execute('PRAGMA journal_mode=DELETE')
            cx.execute('PRAGMA temp_store=FILE')
            cx.executescript(SCHEMA)
            for entry, path in selected:
                ingest_file(cx, entry, path, dimension, report, max_bytes)
            map_and_validate(cx, index, overrides, report, allow_partial)
            report['index_fingerprint'] = fingerprint_connection(index)
            report['status'] = 'validated'
            meta = {'schema_version': '1', 'corpus_id': manifest['corpus_id'], 'model': model,
                    'dimension': str(dimension), 'dtype': '<f4', 'index_fingerprint': report['index_fingerprint'],
                    'manifest': semantic(manifest), 'report': semantic(report),
                    'partial_coverage': json.dumps(report['partial_coverage'])}
            cx.executemany('INSERT INTO meta VALUES(?,?)', meta.items())
            cx.commit()
            if cx.execute('PRAGMA integrity_check').fetchall() != [('ok',)]:
                raise ImportFailure('SQLite integrity check failed')
        write_report(report_path, report)
        if not validate_only:
            publish(temporary, output)
            report['status'] = 'published'
        return report
    except (ImportFailure, DumpError, ValueError, OSError, sqlite3.Error) as exc:
        # SQL bodies, document text and sqlite exception values never enter reports.
        message = str(exc) if isinstance(exc, (ImportFailure, DumpError)) else 'invalid input or local I/O error'
        report.update(status='failed', error=message)
        try:
            if report_writable:
                write_report(report_path, report)
        except ImportFailure:
            report['report_write_failed'] = True
        raise ImportFailure(message, report) from None
    finally:
        if temporary:
            for suffix in ('', '-journal', '-wal', '-shm'):
                Path(str(temporary) + suffix).unlink(missing_ok=True)


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    cli.add_argument('--dump-dir', required=True, type=Path)
    cli.add_argument('--manifest', required=True, type=Path)
    cli.add_argument('--index', '--index-db', dest='index_path', required=True, type=Path)
    cli.add_argument('--output', required=True, type=Path)
    cli.add_argument('--mapping-overrides', type=Path)
    cli.add_argument('--report', dest='report_path', type=Path)
    cli.add_argument('--dimension', type=int, default=2560)
    cli.add_argument('--model', default=MODEL)
    cli.add_argument('--max-statement-bytes', dest='max_bytes', type=int, default=16 * 1024 * 1024)
    cli.add_argument('--allow-partial', action='store_true')
    cli.add_argument('--validate-only', action='store_true')
    args = vars(cli.parse_args(argv))
    args['manifest_path'] = args.pop('manifest')
    try:
        report = import_vectors(**args)
    except ImportFailure as exc:
        print(json.dumps(exc.report or {'status': 'failed', 'error': str(exc)}, ensure_ascii=True), file=sys.stderr)
        return 1
    print(json.dumps(report, ensure_ascii=True))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
