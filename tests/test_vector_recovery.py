import unittest
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import tempfile
from ingest.recover_vector_mappings import ExactCorpus, discriminative, recover
from ingest.vector_mapping import index_fingerprint

class RecoveryTests(unittest.TestCase):
    def test_exact_boundary_and_duplicates(self):
        corpus=ExactCorpus([('book',0,'Alpha beta gamma delta'),('book',1,'epsilon zeta eta theta'),('other',0,'Alpha beta gamma delta')])
        self.assertEqual(corpus.locations('delta epsilon','book'), [('book',0,1)])
        self.assertEqual(corpus.locations('Alpha beta gamma delta','book'), [('book',0,0)])
        self.assertEqual(len(corpus.locations('Alpha beta gamma delta')),2)
        self.assertFalse(corpus.locations('beta gamma changed delta','book'))

    def test_articles_do_not_span(self):
        corpus=ExactCorpus([('vic_articles_avian',0,'alpha beta'),('vic_articles_avian',1,'gamma delta')])
        self.assertFalse(corpus.locations('beta gamma'))

    def test_generic_and_short(self):
        for text in ('Introduction', '# Introduction to the diagnosis of infectious diseases in poultry farms', 'one two three four five six seven eight'):
            self.assertFalse(discriminative(text))
        self.assertTrue(discriminative('Specific bacterial cultures confirm infection; isolate affected poultry before treatment begins.'))

    def test_full_normalization_without_fuzzy(self):
        corpus=ExactCorpus([('b',0,'**Specific** bacterial cultures confirm infection.')])
        self.assertEqual(corpus.locations('Specific bacterial cultures confirm infection'), [('b',0,0)])
        self.assertFalse(corpus.locations('Specific bacterial cultures may confirm infection'))
        self.assertFalse(corpus.locations('culture'))

    def test_staging_preserves_original_and_metadata(self):
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder)
            index, vectors, output, report = (root / n for n in ('index.db','vectors.db','stage.db','report.json'))
            text='Specific bacterial cultures confirm infection; isolate affected poultry before treatment begins.'
            with closing(sqlite3.connect(index)) as db, db:
                db.executescript('CREATE TABLE sources(id,slug,num_pages); CREATE TABLE pages(source_id,page_index,markdown);')
                db.execute('INSERT INTO sources VALUES (1,?,1)',('book',))
                db.execute('INSERT INTO pages VALUES (1,0,?)',(text,))
            with closing(sqlite3.connect(vectors)) as db, db:
                db.executescript('CREATE TABLE meta(key PRIMARY KEY,value); CREATE TABLE documents(source_document_id PRIMARY KEY,name,source_slug,mapping_status); CREATE TABLE chunks(chunk_id PRIMARY KEY,source_document_id,content,chunk_number,raw_page_number,source_id,source_slug,page_index,mapping_status,mapping_method,mapping_evidence,embedding BLOB);')
                db.executemany('INSERT INTO meta VALUES (?,?)',[('index_fingerprint',index_fingerprint(index)),('report',json.dumps({'text_ids_without_vectors':[]}))])
                db.execute("INSERT INTO documents VALUES (999,'unknown',NULL,'unmapped')")
                db.execute("INSERT INTO chunks VALUES (1,999,?,0,1,NULL,NULL,NULL,'unmapped','old','{}',?)",(text,b'unchanged vector'))
            original=vectors.read_bytes()
            result=recover(index,vectors,output,report)
            self.assertEqual(result['accepted_count'],1)
            self.assertEqual(vectors.read_bytes(),original)
            with closing(sqlite3.connect(output)) as db, db:
                self.assertEqual(db.execute('SELECT embedding FROM chunks').fetchone()[0],b'unchanged vector')
                meta=dict(db.execute('SELECT key,value FROM meta'))
                self.assertEqual(json.loads(meta['report'])['eligible_chunks'],1)
                self.assertEqual(db.execute('SELECT source_slug,mapping_status FROM documents').fetchone(),('book','mapped'))
            with self.assertRaises(FileExistsError):
                recover(index,vectors,output,root/'another.json')
            self.assertEqual(vectors.read_bytes(),original)

if __name__ == '__main__':
    unittest.main()
