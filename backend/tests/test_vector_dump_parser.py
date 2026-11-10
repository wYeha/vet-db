"""Offline lexer/grammar tests, including byte boundaries and hostile SQL."""
from io import BytesIO
from pathlib import Path
import sys

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from ingest.sql_dump_parser import DumpError, DumpParser

FIXTURES = Path(__file__).parent / 'fixtures' / 'vectors'


def parse(sql, **kwargs):
    parser = DumpParser(BytesIO(sql if isinstance(sql, bytes) else sql.encode('utf-8')), 'fixture.sql', **kwargs)
    return list(parser), parser.stats


@pytest.mark.parametrize('block_size', [1, 2, 7, 65536])
def test_literals_and_boundaries(block_size):
    rows, stats = parse((FIXTURES / 'literals.sql').read_bytes(), block_size=block_size)
    assert stats == {'statements': 7, 'ignored_statements': 4, 'empty_statements': 0, 'rows': 4}
    assert rows[0].values == {'name': "Bird's guide; (edition)", 'id': '1', 'contents': "line one;\nline two '' ( ) "}
    assert rows[1].values['name'] == "Escapes\n\tАB\\'"
    assert rows[1].values['contents'] is None
    assert rows[2].values['embedding_qwen3_embedding_4b'] == '[1e-2, -2.0, +3]'
    assert rows[3].values['embedding_qwen3_embedding_4b'] == ['1', '-2e+1', '3.0']


@pytest.mark.parametrize('block_size', [1, 2, 7, 65536])
def test_empty_commands_between_inserts(block_size):
    rows, stats = parse((FIXTURES / 'empty_statements.sql').read_bytes(), block_size=block_size)
    assert [row.values['id'] for row in rows] == ['501', '502']
    assert rows[0].values['content'] == 'Synthetic text; with ;; inside its literal.'
    assert rows[1].values['content'] == 'Second synthetic text; ;;INSERT is literal content.'
    assert stats == {'statements': 7, 'ignored_statements': 0, 'empty_statements': 5, 'rows': 2}


@pytest.mark.parametrize('sql', [
    ';; DROP TABLE sources;',
    ";; INSERT INTO source_document(id,name) VALUES(1,evil());",
    ";; INSERT INTO source_document(id,name) VALUES(1,'unfinished');; COPY source_document FROM stdin;",
    ";; INSERT INTO source_document(id,name) VALUES(1,'truncated')",
])
def test_empty_commands_do_not_hide_unsupported_or_truncated_sql(sql):
    with pytest.raises(DumpError):
        parse(sql, block_size=1)


@pytest.mark.parametrize('sql', [
    'COPY knowledge_base_chunks FROM stdin;',
    'PGDMP\\binary',
    'DELETE FROM source_document;',
    "INSERT INTO source_document (id,name) VALUES (1, evil());",
    "INSERT INTO source_document (id,name) VALUES (1,'secret'::regclass);",
    "INSERT INTO source_document (id,name,unknown) VALUES (1,'a',NULL);",
    "INSERT INTO source_document (id,id,name) VALUES (1,1,'a');",
    "INSERT INTO source_document VALUES (1,'a');",
    "INSERT INTO source_document (id,name) VALUES (1);",
    "INSERT INTO source_document (id,name) VALUES (1,'unterminated)",
    "INSERT INTO source_document (id,name) VALUES (1,$tag$unterminated)",
    "INSERT INTO source_document (id,name) VALUES (1,E'\\q');",
    "INSERT INTO source_document (id,name) VALUES (1,E'\\uZZZZ');",
    "INSERT INTO source_document (id,name) VALUES (1,E'\\U00110000');",
    "INSERT INTO source_document (id,name) VALUES (1,'secret')",
    "INSERT INTO other.source_document (id,name) VALUES (1,'a');",
    "UPDATE source_document SET embedding_qwen3_embedding_4b='[1]' WHERE id=1;",
    "UPDATE knowledge_base_chunks SET content='secret' WHERE id=1;",
    "UPDATE knowledge_base_chunks SET embedding_qwen3_embedding_4b='[1]' WHERE id=1 OR id=2;",
    "UPDATE knowledge_base_chunks SET embedding_qwen3_embedding_4b='[1]',content='secret' WHERE id=1;",
    "UPDATE knowledge_base_chunks SET embedding_qwen3_embedding_4b='[1]' WHERE id=(SELECT 1);",
    'SET search_path = malicious;',
    "SELECT pg_catalog.set_config('search_path','malicious',false);",
    '/* truncated',
    b"INSERT INTO source_document (id,name) VALUES (1,'\xff');",
])
def test_fail_closed(sql):
    with pytest.raises(DumpError) as error:
        parse(sql, block_size=1)
    assert 'fixture.sql: byte offset' in str(error.value)
    assert 'secret' not in str(error.value)
    assert 'malicious' not in str(error.value)


def test_statement_limit():
    with pytest.raises(DumpError, match='size limit'):
        parse("INSERT INTO source_document (id,name) VALUES (1,'" + 'x' * 500 + "');", max_bytes=100, block_size=7)


@pytest.mark.parametrize('block_size', [1, 2, 7])
def test_escape_bytes_are_decoded_as_utf8(block_size):
    rows, _ = parse(r"INSERT INTO source_document(id,name) VALUES(1,E'\xC3\xA9\303\251');", block_size=block_size)
    assert rows[0].values['name'] == 'éé'
    with pytest.raises(DumpError, match='escaped UTF-8'):
        parse(r"INSERT INTO source_document(id,name) VALUES(1,E'\xFF');", block_size=block_size)


def test_offsets_include_bom_and_utf8():
    prefix = '\ufeffINSERT INTO source_document(id,name) VALUES(1,\'ёж\');'
    with pytest.raises(DumpError) as error:
        parse((prefix + '\x00').encode('utf-8'), block_size=1)
    assert f'offset {len(prefix.encode("utf-8"))}' in str(error.value)


def test_streams_rows_before_reading_whole_file():
    class SmallReads(BytesIO):
        def read(self, n=-1):
            assert 0 < n <= 7
            return super().read(n)
    stream = SmallReads(b"INSERT INTO source_document(id,name) VALUES (1,'first'),(2,'second');")
    parser = DumpParser(stream, block_size=7)
    iterator = iter(parser)
    assert next(iterator).values['id'] == '1'
    assert stream.tell() < len(stream.getvalue())
    assert len(list(iterator)) == 1
