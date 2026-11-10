"""Read-only index fingerprint and conservative, evidenced page mapping."""
from collections import defaultdict
from contextlib import closing
from functools import lru_cache
import hashlib
import json
from pathlib import Path
import re
import sqlite3
import unicodedata

if __package__:
    from .source_document_map import SDOC_SLUG
else:
    from source_document_map import SDOC_SLUG


THRESHOLDS = {'word_ngram': 5, 'min_shingles': 20, 'overlap': 0.8, 'margin': 0.1}
ARTICLE_SLUGS = ('vic_articles_avian', 'vic_articles_swine')
PAGE_SHINGLE_CACHE_SIZE = 256


def open_index(path):
    cx = sqlite3.connect(Path(path).resolve().as_uri() + '?mode=ro', uri=True)
    cx.row_factory = sqlite3.Row
    cx.execute('BEGIN')
    return cx


def fingerprint_connection(cx):
    """SHA256 of compact UTF-8 JSON lines; source rows precede page rows.

    ['source', id, slug, num_pages], ordered by id;
    ['page', source_id, page_index, sha256(markdown UTF-8).hexdigest()],
    ordered by (source_id,page_index). Each line ends in LF; ensure_ascii=False.
    The caller owns the read transaction (shared with mapping on import).
    """
    digest = hashlib.sha256()
    def feed(row):
        digest.update((json.dumps(row, ensure_ascii=False, separators=(',', ':')) + '\n').encode('utf-8'))
    for row in cx.execute('SELECT id,slug,num_pages FROM sources ORDER BY id'):
        feed(['source', *row])
    previous = None
    for sid, page, text in cx.execute('SELECT source_id,page_index,markdown FROM pages ORDER BY source_id,page_index'):
        if (sid, page) == previous or not isinstance(text, str):
            raise ValueError('invalid/duplicate index page')
        previous = (sid, page)
        feed(['page', sid, page, hashlib.sha256(text.encode('utf-8')).hexdigest()])
    return digest.hexdigest()


def index_fingerprint(index_path):
    with closing(open_index(index_path)) as cx:
        return fingerprint_connection(cx)


def normalize(text):
    return ' '.join(re.findall(r'\w+', unicodedata.normalize('NFKC', text).casefold().replace('ё', 'е'), re.UNICODE))


def shingles(text):
    words = normalize(text).split()
    return {tuple(words[i:i + 5]) for i in range(len(words) - 4)}


def load_overrides(path):
    """JSON list of {source_document_id,slug,reason,page_index?}."""
    if path is None:
        return {}
    entries = json.loads(Path(path).read_text(encoding='utf-8'))
    if not isinstance(entries, list):
        raise ValueError('mapping overrides must be a list')
    result = {}
    for item in entries:
        if not isinstance(item, dict) or not {'source_document_id', 'slug', 'reason'} <= item.keys() or not item.keys() <= {'source_document_id', 'slug', 'reason', 'page_index'}:
            raise ValueError('invalid mapping override fields')
        did = item['source_document_id']
        if type(did) is not int or did <= 0 or did in result or not isinstance(item['slug'], str) or not item['slug'] or not isinstance(item['reason'], str) or not item['reason'].strip():
            raise ValueError('invalid/duplicate mapping override')
        if 'page_index' in item and (type(item['page_index']) is not int or item['page_index'] < 0):
            raise ValueError('invalid override page_index')
        result[did] = item
    return result


class Mapper:
    def __init__(self, index, overrides=None):
        self.index, self.overrides = index, overrides or {}
        self.sources = {}
        for row in index.execute('SELECT id,slug FROM sources'):
            if row['slug'] in self.sources:
                raise ValueError('duplicate index source slug')
            self.sources[row['slug']] = row['id']
        self.titles = defaultdict(set)
        for row in index.execute('SELECT t.title,t.source_id,t.page_index,s.slug FROM toc t JOIN sources s ON s.id=t.source_id WHERE t.page_index IS NOT NULL'):
            if row['slug'] in ARTICLE_SLUGS:
                self.titles[normalize(row['title'])].add((row['slug'], row['page_index']))
        # Legacy index.db has no index on pages(source_id,page_index). Load text
        # once instead of full-scanning the table for every chunk candidate.
        self.pages = {}
        slugs_by_id = {sid: slug for slug, sid in self.sources.items()}
        for row in index.execute('SELECT source_id,page_index,markdown FROM pages'):
            key = (row['source_id'], row['page_index'])
            text = row['markdown']
            if key in self.pages or not isinstance(text, str):
                raise ValueError('invalid/duplicate index page')
            self.pages[key] = text
            slug = slugs_by_id.get(row['source_id'])
            if slug in ARTICLE_SLUGS:
                for line in text.splitlines():
                    if re.match(r'^\s*#{1,6}\s+', line):
                        self.titles[normalize(line.lstrip().lstrip('#').strip())].add((slug, row['page_index']))
        # Each mapper owns a bounded cache; sets for the entire corpus would be
        # much larger than its page texts. Entries are computed only on demand.
        self._page_shingles = lru_cache(maxsize=PAGE_SHINGLE_CACHE_SIZE)(self._build_page_shingles)
        for item in self.overrides.values():
            if item['slug'] not in self.sources:
                raise ValueError('override source absent from index')
            if 'page_index' in item and self.page(item['slug'], item['page_index']) is None:
                raise ValueError('override page absent from index')

    def page(self, slug, page):
        return self.pages.get((self.sources[slug], page))

    def _build_page_shingles(self, source_id, page_index):
        return shingles(self.pages[(source_id, page_index)])

    def map(self, did, name, content, raw_page):
        evidence = {'thresholds': THRESHOLDS}
        method = None
        slug = None
        candidates = []
        override = self.overrides.get(did)
        if override:
            slug, method = override['slug'], 'override_text'
            evidence['override_reason'] = override['reason']
            if 'page_index' in override:
                candidates = [override['page_index']]
        elif raw_page is not None:
            slug, method = SDOC_SLUG.get(did), 'curated_neighbor_text'
        else:
            method = 'article_title_text'
            titles = sorted(self.titles.get(normalize(name), set()))
            evidence['title_candidates'] = len(titles)
            if len(titles) != 1:
                return self.result('ambiguous' if titles else 'unmapped', method, evidence, 'title_collision' if titles else 'title_not_found')
            slug, page = titles[0]
            candidates = [page]
        if slug not in self.sources:
            return self.result('unmapped', method, evidence, 'source_not_found')
        evidence['candidate_slug'] = slug
        if not candidates:
            if raw_page is None:
                return self.result('unmapped', method, evidence, 'page_candidate_missing')
            candidates = [raw_page - 2, raw_page - 1, raw_page]
        grams = shingles(content)
        evidence['chunk_shingles'] = len(grams)
        if len(grams) < THRESHOLDS['min_shingles']:
            return self.result('unmapped', method, evidence, 'short_text')
        scores = []
        for page in candidates:
            record = self.page(slug, page)
            if record is not None:
                scores.append((len(grams & self._page_shingles(self.sources[slug], page)) / len(grams), page))
        scores.sort(key=lambda pair: (-pair[0], pair[1]))
        evidence['candidates'] = [{'page_index': page, 'overlap': score} for score, page in scores]
        if not scores or scores[0][0] < THRESHOLDS['overlap']:
            return self.result('unmapped', method, evidence, 'insufficient_overlap')
        if len(scores) > 1 and scores[0][0] - scores[1][0] < THRESHOLDS['margin']:
            return self.result('ambiguous', method, evidence, 'insufficient_margin')
        return {'source_id': self.sources[slug], 'source_slug': slug, 'page_index': scores[0][1], 'mapping_status': 'mapped', 'mapping_method': method, 'mapping_evidence': json.dumps(evidence, ensure_ascii=False, sort_keys=True)}

    @staticmethod
    def result(status, method, evidence, reason):
        evidence['reason'] = reason
        return {'source_id': None, 'source_slug': None, 'page_index': None, 'mapping_status': status, 'mapping_method': method, 'mapping_evidence': json.dumps(evidence, ensure_ascii=False, sort_keys=True)}
