import logging

from sqlalchemy import create_engine, text

from app.db_timing import clean, instrument
from app.logging_config import request_context


def _engine(slow_ms):
    engine = create_engine("sqlite://")
    instrument(engine, slow_ms)
    return engine


def test_adds_queries_to_the_current_request():
    engine = _engine(slow_ms=10_000)
    ctx = {"traceId": "t"}
    token = request_context.set(ctx)
    try:
        with engine.connect() as conn:
            conn.execute(text("select 1"))
            conn.execute(text("select :x"), {"x": 2})
    finally:
        request_context.reset(token)
    assert ctx["dbQueries"] == 2
    assert ctx["dbMs"] >= 0


def test_outside_a_request_counts_nothing():
    engine = _engine(slow_ms=10_000)
    with engine.connect() as conn:
        conn.execute(text("select 1"))
    assert request_context.get() is None


def test_logs_slow_queries_without_values(caplog):
    engine = _engine(slow_ms=0)
    with caplog.at_level(logging.WARNING), engine.connect() as conn:
        conn.execute(text("select 'ana@x.cl' as correo,\n :x as n"), {"x": 5})
    slow = [r for r in caplog.records if r.getMessage() == "Consulta lenta"]
    assert len(slow) == 1
    assert slow[0].sql == "select '?' as correo, ? as n"
    assert "ana@x.cl" not in slow[0].sql


def test_clean_bounds_long_sql():
    assert clean("select " + "x," * 1000).endswith("…")
