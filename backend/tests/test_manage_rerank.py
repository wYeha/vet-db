import sqlite3
import manage_rerank
from manage_rerank import summary


def test_missing_does_not_create_ledger(tmp_path):
    path=tmp_path/'absent.db'
    assert summary(path,'2026-12-08')['available'] is False
    assert not path.exists()


def test_legacy_and_unknown_usage_are_explicit(tmp_path):
    path=tmp_path/'usage.db'
    with sqlite3.connect(path) as db:
        db.executescript('CREATE TABLE rerank_budget_daily(day_utc,attempts,reserved_nanorub); CREATE TABLE rerank_usage_attempts(day_utc,reported_total_tokens,outcome);')
        db.execute("INSERT INTO rerank_budget_daily VALUES('2026-12-08',5,2000000000)")
        db.executemany("INSERT INTO rerank_usage_attempts VALUES('2026-12-08',?,?)",[(123,'success'),(0,'success'),(None,'rerank_network_error')])
        db.commit()
    before=path.read_bytes()
    result=summary(path,'2026-12-08')
    assert result['reported_total_tokens']==123 and result['reported_attempts']==2
    assert result['legacy_attempts_without_usage']==2 and result['unknown_attempts']==3
    assert result['reserved_budget_rub']==2 and path.read_bytes()==before


def test_concurrent_writer_does_not_mix_snapshots(tmp_path, monkeypatch):
    path = tmp_path / 'usage.db'
    connect = sqlite3.connect
    with connect(path) as db:
        db.execute('PRAGMA journal_mode=WAL')
        db.executescript('CREATE TABLE rerank_budget_daily(day_utc,attempts,reserved_nanorub); CREATE TABLE rerank_usage_attempts(day_utc,reported_total_tokens,outcome);')
        db.execute("INSERT INTO rerank_budget_daily VALUES('2026-12-08',1,10)")
        db.execute("INSERT INTO rerank_usage_attempts VALUES('2026-12-08',5,'success')")

    class ConcurrentConnection(sqlite3.Connection):
        def execute(self, sql, *args, **kwargs):
            cursor = super().execute(sql, *args, **kwargs)
            if sql.startswith('SELECT attempts,'):
                with connect(path) as writer:
                    writer.execute('UPDATE rerank_budget_daily SET attempts=2,reserved_nanorub=20')
                    writer.execute("INSERT INTO rerank_usage_attempts VALUES('2026-12-08',7,'success')")
            return cursor

    monkeypatch.setattr(manage_rerank.sqlite3, 'connect', lambda *a, **k: connect(*a, **k, factory=ConcurrentConnection))
    result = summary(path, '2026-12-08')
    assert result['attempts'] == result['tracked_attempts'] == 1
    assert result['reported_total_tokens'] == 5
