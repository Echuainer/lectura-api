"""Times every query of the engine, like TimedDataSource in api-colegio-smart.

Adds up the current request (dbQueries, dbMs in the access line: a slow endpoint with many fast queries is an N+1)
and logs as "Consulta lenta" (same message as the Java service) the ones above DB_SLOW_QUERY_MS, with the SQL
without values (parameters travel apart and quoted literals are replaced). The traceId links it to its endpoint.
"""
import logging
import re
import time

from sqlalchemy import event
from sqlalchemy.engine import Engine

from app.logging_config import request_context

log = logging.getLogger("lectura.db")
_STRING_LITERAL = re.compile(r"'(?:[^']|'')*'")
_WHITESPACE = re.compile(r"\s+")
_MAX_SQL = 600


def clean(sql: str) -> str:
    """No literals (they may carry personal data), one line, bounded."""
    one_line = _WHITESPACE.sub(" ", _STRING_LITERAL.sub("'?'", sql)).strip()
    return one_line if len(one_line) <= _MAX_SQL else one_line[:_MAX_SQL] + "…"


def instrument(engine: Engine, slow_ms: float) -> None:
    @event.listens_for(engine, "before_cursor_execute")
    def _start(conn, cursor, statement, parameters, context, executemany):
        context._db_started = time.perf_counter()

    @event.listens_for(engine, "after_cursor_execute")
    def _end(conn, cursor, statement, parameters, context, executemany):
        elapsed_ms = (time.perf_counter() - context._db_started) * 1000
        ctx = request_context.get()
        if ctx is not None:  # outside a request (worker, sweeps) there is nothing to add to
            ctx["dbQueries"] = ctx.get("dbQueries", 0) + 1
            ctx["dbMs"] = ctx.get("dbMs", 0.0) + elapsed_ms
        if elapsed_ms >= slow_ms:
            log.warning("Consulta lenta", extra={"durationMs": round(elapsed_ms, 1), "sql": clean(statement)})
