"""Bounded, streaming PostgreSQL data grammar. Input SQL is never executed.

Supported casts: text, vector, integer, bigint (optionally pg_catalog/public).
Everything outside the explicit data/envelope grammar fails closed.
"""
from collections import deque
from dataclasses import dataclass
import codecs
import re


class DumpError(ValueError):
    pass


@dataclass
class Row:
    operation: str
    table: str
    values: dict
    offset: int


class Lexer:
    def __init__(self, stream, filename, block_size, max_bytes):
        self.stream, self.filename = stream, str(filename)
        self.block_size, self.max_bytes = block_size, max_bytes
        self.buffer = deque()
        self.decoder = codecs.getincrementaldecoder('utf-8')('strict')
        self.eof = False
        self.first = True
        self.bytes_read = 0
        self.offset = self.start = 0

    def error(self, reason):
        raise DumpError(f'{self.filename}: byte offset {self.offset}: {reason}')

    def peek(self, n=0):
        while len(self.buffer) <= n and not self.eof:
            block = self.stream.read(self.block_size)
            pending = len(self.decoder.getstate()[0])
            try:
                decoded = self.decoder.decode(block, final=not block)
            except UnicodeDecodeError as exc:
                self.offset = self.bytes_read - pending + exc.start
                self.error('invalid UTF-8')
            self.bytes_read += len(block)
            if self.first and decoded:
                self.first = False
                if decoded.startswith('\ufeff'):
                    self.offset = self.start = 3
                    decoded = decoded[1:]
            self.buffer.extend(decoded)
            if not block:
                self.eof = True
        return self.buffer[n] if len(self.buffer) > n else ''

    def take(self):
        c = self.peek()
        if c:
            self.buffer.popleft()
            self.offset += len(c.encode('utf-8'))
            if c == '\x00':
                self.error('NUL unsupported')
            if self.offset - self.start > self.max_bytes:
                self.error('statement/literal size limit exceeded')
        return c

    def token(self):
        while True:
            if self.peek() and self.peek().isspace():
                self.take()
            elif self.peek() == '-' and self.peek(1) == '-':
                while self.peek() and self.take() != '\n':
                    pass
            elif self.peek() == '/' and self.peek(1) == '*':
                self.take(); self.take()
                depth = 1
                while depth:
                    if not self.peek():
                        self.error('unterminated comment')
                    a = self.take()
                    if a == '/' and self.peek() == '*':
                        self.take(); depth += 1
                    elif a == '*' and self.peek() == '/':
                        self.take(); depth -= 1
            else:
                break
        c = self.peek()
        if not c:
            return ('EOF', None)
        escape = c in 'eE' and self.peek(1) == "'"
        if escape:
            self.take(); c = self.peek()
        if c in ("'", '"'):
            quote = self.take()
            value = bytearray()
            while True:
                c = self.take()
                if not c:
                    self.error('unterminated quoted literal')
                if c == quote:
                    if self.peek() == quote:
                        self.take(); value.extend(quote.encode('utf-8')); continue
                    break
                byte_value = None
                if escape and c == '\\':
                    c = self.take()
                    simple = {'n': '\n', 'r': '\r', 't': '\t', 'b': '\b', 'f': '\f', "'": "'", '"': '"', '\\': '\\'}
                    if c in simple:
                        c = simple[c]
                    elif c in ('u', 'U', 'x'):
                        count = {'u': 4, 'U': 8, 'x': 2}[c]
                        digits = ''.join(self.take() for _ in range(count))
                        if len(digits) != count or not re.fullmatch('[0-9a-fA-F]+', digits):
                            self.error('invalid escape')
                        try:
                            if c == 'x':
                                byte_value = int(digits, 16)
                            else:
                                c = chr(int(digits, 16))
                                c.encode('utf-8')
                        except (ValueError, UnicodeError):
                            self.error('invalid Unicode escape')
                    elif c in '01234567' and c:
                        digits = c
                        for _ in range(2):
                            if self.peek() and self.peek() in '01234567':
                                digits += self.take()
                        byte_value = int(digits, 8)
                        if byte_value > 255:
                            self.error('octal escape exceeds one byte')
                    else:
                        self.error('unsupported escape')
                if c == '\x00' or byte_value == 0:
                    self.error('NUL literal unsupported')
                value.extend(bytes([byte_value]) if byte_value is not None else c.encode('utf-8'))
            try:
                decoded = value.decode('utf-8')
            except UnicodeDecodeError:
                self.error('invalid escaped UTF-8')
            return ('STRING' if quote == "'" else 'IDENT', decoded)
        if c == '$':
            delim = self.take()
            while self.peek() and (self.peek().isalnum() or self.peek() == '_'):
                delim += self.take()
            if self.take() != '$' or (len(delim) > 1 and delim[1].isdigit()):
                self.error('invalid dollar quote')
            delim += '$'
            value = bytearray()
            while True:
                if not self.peek():
                    self.error('unterminated dollar quote')
                if all(self.peek(i) == ch for i, ch in enumerate(delim)):
                    for _ in delim:
                        self.take()
                    return ('STRING', value.decode('utf-8'))
                value.extend(self.take().encode('utf-8'))
        if c.isalpha() or c == '_':
            value = self.take()
            while self.peek() and (self.peek().isalnum() or self.peek() in '_$'):
                value += self.take()
            return ('WORD', value.lower())
        if c.isdigit() or c in '+-.':
            if c == '.' and not self.peek(1).isdigit():
                return (self.take(), '.')
            value = self.take()
            while self.peek() and self.peek() in '0123456789.eE+-':
                value += self.take()
            if not re.fullmatch(r'[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?', value):
                self.error('invalid number')
            return ('NUMBER', value)
        if c == ':' and self.peek(1) == ':':
            self.take(); self.take()
            return ('CAST', '::')
        if c in '(),;=[]':
            return (self.take(), c)
        self.error('unsupported token')


class DumpParser:
    CHUNK_COLUMNS = frozenset('id content content_type content_name embedding page_number chunk_number chapter_title keywords created_at source_document_id'.split())
    DOCUMENT_COLUMNS = frozenset('id name language contents created_at'.split())
    VECTOR_COLUMN = 'embedding_qwen3_embedding_4b'

    def __init__(self, stream, filename='<stream>', block_size=65536, max_bytes=16 * 1024 * 1024):
        if block_size < 1 or max_bytes < 1:
            raise ValueError('positive parser limits required')
        self.lex = Lexer(stream, filename, block_size, max_bytes)
        self.current = None
        self.stats = {'statements': 0, 'ignored_statements': 0, 'empty_statements': 0, 'rows': 0}

    def peek(self):
        if self.current is None:
            self.current = self.lex.token()
        return self.current

    def pop(self):
        value = self.peek()
        self.current = None
        return value

    def accept(self, kind, value=None):
        token = self.peek()
        if token[0] == kind and (value is None or token[1] == value):
            self.pop()
            return True
        return False

    def expect(self, kind, value=None):
        if not self.accept(kind, value):
            self.lex.error('unexpected syntax or truncated statement')

    def identifier(self):
        kind, value = self.pop()
        if kind not in ('IDENT', 'WORD'):
            self.lex.error('identifier required')
        return value

    def qualified(self):
        name = self.identifier()
        if self.accept('.'):
            if name not in ('public', 'pg_catalog'):
                self.lex.error('unsupported schema')
            name = self.identifier()
        return name

    def literal(self):
        kind, value = self.pop()
        if kind == 'WORD' and value == 'null':
            value = None
        elif kind == 'WORD' and value == 'array':
            self.expect('[')
            value = []
            if not self.accept(']'):
                while True:
                    item = self.literal()
                    if isinstance(item, list):
                        self.lex.error('nested arrays unsupported')
                    value.append(item)
                    if self.accept(']'):
                        break
                    self.expect(',')
        elif kind == 'NUMBER':
            # Preserve decimal spelling for exact integer validation downstream.
            value = value
        elif kind != 'STRING':
            self.lex.error('literal required; expressions forbidden')
        if self.accept('CAST'):
            if self.qualified() not in ('text', 'vector', 'integer', 'bigint'):
                self.lex.error('unsupported cast')
        return value

    def __iter__(self):
        while self.peek()[0] != 'EOF':
            offset = self.lex.offset
            op = self.pop()
            if op == (';', ';'):
                # PostgreSQL permits empty commands, including dump `);;INSERT`.
                # Only a top-level separator qualifies; all other grammar stays strict.
                self.stats['statements'] += 1
                self.stats['empty_statements'] += 1
                self.lex.start = self.lex.offset
                continue
            if op == ('WORD', 'insert'):
                self.expect('WORD', 'into')
                table = self.qualified()
                if table not in ('knowledge_base_chunks', 'source_document'):
                    self.lex.error('unsupported INSERT table')
                allowed = self.CHUNK_COLUMNS if table == 'knowledge_base_chunks' else self.DOCUMENT_COLUMNS
                required = {'id', 'content', 'source_document_id', 'page_number', 'chunk_number'} if table == 'knowledge_base_chunks' else {'id', 'name'}
                self.expect('(')
                columns = [self.identifier()]
                while self.accept(','):
                    columns.append(self.identifier())
                self.expect(')')
                if len(set(columns)) != len(columns) or not set(columns) <= allowed or not required <= set(columns):
                    self.lex.error('unknown, duplicate or missing target columns')
                self.expect('WORD', 'values')
                while True:
                    self.expect('(')
                    values = [self.literal()]
                    while self.accept(','):
                        values.append(self.literal())
                    self.expect(')')
                    if len(values) != len(columns):
                        self.lex.error('column/value count mismatch')
                    self.stats['rows'] += 1
                    yield Row('insert', table, dict(zip(columns, values)), offset)
                    if not self.accept(','):
                        break
            elif op == ('WORD', 'update'):
                if self.qualified() != 'knowledge_base_chunks':
                    self.lex.error('unsupported UPDATE table')
                self.expect('WORD', 'set')
                if self.identifier() != self.VECTOR_COLUMN:
                    self.lex.error('unsupported UPDATE column')
                self.expect('=')
                vector = self.literal()
                self.expect('WORD', 'where')
                if self.identifier() != 'id':
                    self.lex.error('UPDATE must select id')
                self.expect('=')
                ident = self.literal()
                self.stats['rows'] += 1
                yield Row('update', 'knowledge_base_chunks', {'id': ident, self.VECTOR_COLUMN: vector}, offset)
            elif op in (('WORD', 'begin'), ('WORD', 'commit')):
                self.stats['ignored_statements'] += 1
            elif op == ('WORD', 'set'):
                key = self.identifier()
                self.expect('=')
                value = self.pop()
                envelope = {
                    'statement_timeout': ('NUMBER', '0'), 'lock_timeout': ('NUMBER', '0'),
                    'idle_in_transaction_session_timeout': ('NUMBER', '0'),
                    'client_encoding': ('STRING', 'UTF8'), 'standard_conforming_strings': ('WORD', 'on'),
                    'check_function_bodies': ('WORD', 'false'), 'xmloption': ('WORD', 'content'),
                    'client_min_messages': ('WORD', 'warning'), 'row_security': ('WORD', 'off'),
                }
                if envelope.get(key) != value:
                    self.lex.error('unsupported SET envelope')
                self.stats['ignored_statements'] += 1
            elif op == ('WORD', 'select'):
                # The sole allowed pg_dump search_path envelope, never evaluated.
                self.expect('WORD', 'pg_catalog'); self.expect('.')
                self.expect('WORD', 'set_config'); self.expect('(')
                self.expect('STRING', 'search_path'); self.expect(',')
                self.expect('STRING', ''); self.expect(',')
                self.expect('WORD', 'false'); self.expect(')')
                self.stats['ignored_statements'] += 1
            else:
                self.lex.error('unsupported statement (COPY/binary/DDL forbidden)')
            self.expect(';')
            self.stats['statements'] += 1
            self.lex.start = self.lex.offset
