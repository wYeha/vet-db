"""Offline exact mapping recovery; live databases are opened read-only."""
import argparse
from collections import Counter, defaultdict
from contextlib import closing
import hashlib
import json
from pathlib import Path
import re
import sqlite3

from ingest.vector_mapping import ARTICLE_SLUGS, SDOC_SLUG, normalize, open_index, fingerprint_connection
from ingest.stage_exact_vector_pages import embedding_digest


def discriminative(text):
    words = normalize(text).split()
    # Short chunks require sentence/body evidence, never a bare heading/list label.
    return len(words) >= 24 or (len(words) >= 8 and len(set(words)) >= 7
        and len(normalize(text)) >= 55 and bool(re.search(r'[.!?;:]\s', text))
        and not text.strip().startswith(('#', '|', '- ', '* ')))


class ExactCorpus:
    def __init__(self, rows):
        self.texts = {}
        self.postings = defaultdict(set)
        pages = {(slug, page): normalize(text) for slug, page, text in rows}
        for (slug, page), text in pages.items():
            self.texts[(slug, page, page)] = text
            if slug not in ARTICLE_SLUGS and (slug, page + 1) in pages:
                self.texts[(slug, page, page + 1)] = text + ' ' + pages[slug, page + 1]
        for key, text in self.texts.items():
            for word in set(text.split()):
                self.postings[word].add(key)
        self.pages = pages

    def locations(self, content, slug=None):
        words = normalize(content).split()
        if not words:
            return []
        candidates = min((self.postings.get(w, set()) for w in set(words)), key=len)
        needle = ' ' + ' '.join(words) + ' '
        hits = []
        for key in sorted(candidates):
            s, start, end = key
            if slug is not None and s != slug:
                continue
            hay = ' ' + self.texts[key] + ' '
            offset = hay.find(needle)
            while offset >= 0:
                # Span must consume actual words on BOTH sides of boundary.
                boundary = len(self.pages[s, start]) + 1
                if start == end or (offset < boundary and offset + len(needle) - 1 > boundary + 1):
                    hits.append(key)
                    break
                offset = hay.find(needle, offset + 1)
        return hits


def rows_digest(db, query):
    h = hashlib.sha256()
    for row in db.execute(query):
        h.update((json.dumps(tuple(row), ensure_ascii=False) + '\n').encode())
    return h.hexdigest()


def refresh_metadata(db):
    report = json.loads(db.execute("SELECT value FROM meta WHERE key='report'").fetchone()[0])
    coverage, documents, sources, unresolved = Counter(), {}, {}, []
    slugs = defaultdict(set)
    for ident, did, slug, status, evidence in db.execute('SELECT chunk_id,source_document_id,source_slug,mapping_status,mapping_evidence FROM chunks'):
        evidence = json.loads(evidence)
        coverage[status] += 1
        key = slug or evidence.get('candidate_slug') or '<unresolved>'
        if slug:
            slugs[did].add(slug)
        for target, name in ((documents,str(did)), (sources,key)):
            counts = target.setdefault(name, dict(mapped=0,unmapped=0,ambiguous=0,reasons={}))
            counts[status] += 1
            if status != 'mapped':
                reason = evidence.get('reason','unspecified')
                counts['reasons'][reason] = counts['reasons'].get(reason,0) + 1
        if status != 'mapped':
            unresolved.append(dict(chunk_id=ident,source_document_id=did,status=status,reason=evidence.get('reason','unspecified')))
    for did, in db.execute('SELECT source_document_id FROM documents').fetchall():
        counts = documents.get(str(did),{})
        status = 'mapped' if slugs[did] and not (counts.get('unmapped') or counts.get('ambiguous')) else 'unmapped'
        db.execute('UPDATE documents SET source_slug=?,mapping_status=? WHERE source_document_id=?', (next(iter(slugs[did])) if len(slugs[did]) == 1 else None,status,did))
    eligible = db.execute("SELECT count(*) FROM chunks WHERE mapping_status='mapped' AND embedding IS NOT NULL").fetchone()[0]
    partial = bool(unresolved or report.get('text_ids_without_vectors'))
    report.update(mapping=dict(coverage),mapping_by_document=documents,mapping_by_source=sources,unresolved=unresolved,eligible_chunks=eligible,partial_coverage=partial)
    db.execute('INSERT OR REPLACE INTO meta VALUES (?,?)',('report',json.dumps(report)))
    db.execute('INSERT OR REPLACE INTO meta VALUES (?,?)',('partial_coverage',json.dumps(partial)))


def recover(index_path, vectors_path, output, report_path):
    if report_path.exists():
        raise FileExistsError(report_path)
    with output.open('xb'):
        pass
    try:
        with closing(open_index(index_path)) as index, closing(open_index(vectors_path)) as original, closing(sqlite3.connect(output)) as stage:
            fingerprint = fingerprint_connection(index)
            meta = dict(original.execute('SELECT key,value FROM meta'))
            if meta['index_fingerprint'] != fingerprint:
                raise ValueError('corpus fingerprint mismatch')
            original.backup(stage)
            before = embedding_digest(original)
            immutable_query = 'SELECT chunk_id,source_document_id,content,chunk_number,raw_page_number FROM chunks ORDER BY chunk_id'
            mapped_query = "SELECT chunk_id,source_id,source_slug,page_index,mapping_status,mapping_method,mapping_evidence FROM chunks WHERE chunk_id IN (SELECT chunk_id FROM protected_mapped) ORDER BY chunk_id"
            stage.execute("CREATE TEMP TABLE protected_mapped AS SELECT chunk_id FROM chunks WHERE mapping_status='mapped'")
            mapped_before = rows_digest(stage, mapped_query)
            text_before = rows_digest(original, immutable_query)
            corpus = ExactCorpus(index.execute('SELECT s.slug,p.page_index,p.markdown FROM pages p JOIN sources s ON s.id=p.source_id'))
            ids = dict(index.execute('SELECT slug,id FROM sources'))
            confirmed = dict(SDOC_SLUG)
            # Existing independently accepted single-source document mappings establish book identity.
            for did, slugs in original.execute("SELECT source_document_id,group_concat(DISTINCT source_slug) FROM chunks WHERE mapping_status='mapped' GROUP BY source_document_id"):
                if slugs and ',' not in slugs:
                    if did in confirmed and confirmed[did] != slugs:
                        raise ValueError('conflicting document identity')
                    confirmed[did] = slugs
            accepted, unresolved = [], []
            for row in original.execute("SELECT chunk_id,source_document_id,content FROM chunks WHERE mapping_status!='mapped' AND embedding IS NOT NULL ORDER BY chunk_id"):
                ident, did, content = row
                slug = confirmed.get(did)
                hits = corpus.locations(content, slug)
                reason = 'no_exact_match' if not hits else 'ambiguous_exact_match'
                if len(hits) == 1 and discriminative(content):
                    s, start, end = hits[0]
                    evidence = dict(proof='unique_full_normalized_chunk', scope='confirmed_document' if slug else 'global', candidate_slug=s, page_index=start, end_page_index=end)
                    stage.execute("UPDATE chunks SET source_id=?,source_slug=?,page_index=?,mapping_status='mapped',mapping_method='recovery_exact',mapping_evidence=? WHERE chunk_id=?", (ids[s],s,start,json.dumps(evidence),ident))
                    accepted.append(dict(chunk_id=ident, source_document_id=did, **evidence))
                else:
                    if len(hits) == 1:
                        reason = 'non_discriminative_short_text'
                    unresolved.append(dict(chunk_id=ident,source_document_id=did,reason=reason,exact_locations=hits))
            eligible = stage.execute("SELECT count(*) FROM chunks WHERE embedding IS NOT NULL AND mapping_status='mapped'").fetchone()[0]
            coverage = [dict(source_slug=s, pages=n, mapped_vector_chunks=c, mapped_pages=p) for s,n,c,p in (
                (s,n,*stage.execute("SELECT count(*),count(DISTINCT page_index) FROM chunks WHERE source_slug=? AND mapping_status='mapped' AND embedding IS NOT NULL",(s,)).fetchone())
                for s,n in index.execute('SELECT slug,num_pages FROM sources'))]
            documents = [dict(document_id=d, name=name, vector_chunks=n, mapped=m) for d,name,n,m in stage.execute("SELECT d.source_document_id,d.name,count(c.embedding),sum(CASE WHEN c.embedding IS NOT NULL AND c.mapping_status='mapped' THEN 1 ELSE 0 END) FROM documents d LEFT JOIN chunks c USING(source_document_id) GROUP BY d.source_document_id")]
            result = dict(accepted_count=len(accepted),unresolved_count=len(unresolved),eligible_chunks=eligible,embedding_sha256=before,index_fingerprint=fingerprint,accepted=accepted,unresolved=unresolved,coverage=coverage,documents=documents)
            refresh_metadata(stage)
            stage.execute('INSERT OR REPLACE INTO meta VALUES (?,?)',('vector_recovery_revision',json.dumps(result)))
            if embedding_digest(stage) != before or embedding_digest(original) != before:
                raise ValueError('vector BLOB mutation')
            if rows_digest(stage,immutable_query) != text_before or rows_digest(original,immutable_query) != text_before:
                raise ValueError('text mutation')
            if rows_digest(stage,mapped_query) != mapped_before:
                raise ValueError('prior mapping mutation')
            if fingerprint_connection(index) != fingerprint:
                raise ValueError('corpus mutation')
            if stage.execute('PRAGMA integrity_check').fetchall() != [('ok',)]:
                raise ValueError('integrity failure')
            stage.commit()
            report_path.parent.mkdir(parents=True,exist_ok=True)
            with report_path.open('x',encoding='utf-8') as f:
                json.dump(result,f,ensure_ascii=False,indent=2)
            return result
    except BaseException:
        output.unlink(missing_ok=True)
        raise


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--index',type=Path,default=Path('data/index.db'))
    p.add_argument('--vectors',type=Path,default=Path('data/vectors.db'))
    p.add_argument('--output',type=Path,default=Path('data/vector-recovery-dec07.db'))
    p.add_argument('--report',type=Path,default=Path('data/vector-dumps/vector-recovery-dec07.json'))
    a=p.parse_args()
    r=recover(a.index,a.vectors,a.output,a.report)
    print(json.dumps({k:r[k] for k in ('accepted_count','unresolved_count','eligible_chunks','embedding_sha256','index_fingerprint')},indent=2))

if __name__ == '__main__':
    main()
