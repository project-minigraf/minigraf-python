import json as _json
import uuid as _uuid

from .minigraf_ffi import (
    FactFilter,
    FactOrder,
    FactRecord,
    IncomingRef,
    IncomingRefBudget,
    IncomingRefs,
    MiniGrafAccumulator,
    MiniGrafAggregate,
    MiniGrafCursor,
    MiniGrafDb,
    MiniGrafError,
    MiniGrafFactLog,
    MiniGrafBindValue,
    MiniGrafLogWriter,
    MiniGrafPredicate,
    MiniGrafPreparedQuery,
    MiniGrafUdfError,
    MiniGrafValue,
    MiniGrafWriteTransaction,
    OpenOptions,
    Overridable,
    SyncMode,
    TxOptions,
    overridable_defaults,
)

# Shorter names for the objects.
Cursor = MiniGrafCursor
FactLog = MiniGrafFactLog
LogWriter = MiniGrafLogWriter
Value = MiniGrafValue
BindValue = MiniGrafBindValue
PreparedQuery = MiniGrafPreparedQuery
Predicate = MiniGrafPredicate
Aggregate = MiniGrafAggregate
Accumulator = MiniGrafAccumulator
UdfError = MiniGrafUdfError
WriteTransaction = MiniGrafWriteTransaction

#: ``valid_to`` of a fact that is valid forever.
VALID_TIME_FOREVER = 2**63 - 1

#: ``wal_checkpoint_threshold`` that never checkpoints: no automatic checkpoint
#: and none when the handle closes. Call ``checkpoint()`` yourself.
WAL_CHECKPOINT_NEVER = 2**63 - 1

#: The override list that applies when ``allow_overrides`` is not given:
#: the Rust ``Overridable::DEFAULTS``, read from the core library.
OVERRIDABLE_DEFAULTS = tuple(overridable_defaults())


def open(
    path,
    *,
    read_only=None,
    page_cache_size=None,
    allow_unlocked=None,
    wal_checkpoint_threshold=None,
    max_derived_facts=None,
    max_results=None,
    synchronous=None,
    query_memory_limit=None,
    allow_overrides=None,
    transaction_chunk_facts=None,
    max_iterations=None,
):
    """Open a file-backed database. An option left as ``None`` keeps its default.

    ``minigraf.open("app.graph", read_only=True)`` opens the file read-only:
    any number of read-only handles can share it, and writes raise
    ``MiniGrafError`` with code API-014. ``query_memory_limit`` caps the bytes
    one query may hold; a query that would hold more raises QRY-012.

    ``allow_overrides`` lists the ``Overridable`` keywords query text may use
    to override these settings; it replaces ``OVERRIDABLE_DEFAULTS`` (``None``)
    and ``[]`` refuses them all (API-025). ``max_iterations`` limits the
    rounds of each stratum of a rule query (INT-020 beyond), and
    ``transaction_chunk_facts`` the facts a transaction stages before it is
    written in chunks.
    """
    return MiniGrafDb.open_with_options(
        path,
        OpenOptions(
            read_only=read_only,
            page_cache_size=page_cache_size,
            allow_unlocked=allow_unlocked,
            wal_checkpoint_threshold=wal_checkpoint_threshold,
            max_derived_facts=max_derived_facts,
            max_results=max_results,
            synchronous=synchronous,
            query_memory_limit=query_memory_limit,
            allow_overrides=None if allow_overrides is None else list(allow_overrides),
            transaction_chunk_facts=transaction_chunk_facts,
            max_iterations=max_iterations,
        ),
    )


# ─── Bind values for prepared queries (#181) ─────────────────────────────────


def Entity(entity):
    """Bind an entity (a UUID or its string). It also fits a value slot as a ref."""
    return MiniGrafBindValue.ENTITY(str(entity))


def TxCount(n):
    """Bind ``:as-of $slot`` to the transaction counter ``n``."""
    return MiniGrafBindValue.TX_COUNT(n)


def Timestamp(ms):
    """Bind ``:as-of $slot`` or ``:valid-at $slot`` to Unix milliseconds."""
    return MiniGrafBindValue.TIMESTAMP(ms)


#: Bind ``:valid-at $slot`` to every valid time, like ``:any-valid-time``.
ANY_VALID_TIME = MiniGrafBindValue.ANY_VALID_TIME()

_I64_MIN, _I64_MAX = -(2**63), 2**63 - 1


def _plain_value(name, v):
    """A plain Python value as a ``MiniGrafValue``, or ``None`` if it is none."""
    if isinstance(v, MiniGrafValue):
        return v
    # bool before int: True is an int in Python.
    if isinstance(v, bool):
        return MiniGrafValue.BOOL(v)
    if isinstance(v, int):
        if not _I64_MIN <= v <= _I64_MAX:
            raise MiniGrafError.Api(
                f"[API-017] invalid argument: slot ${name}: {v} is outside the 64-bit integer range"
            )
        return MiniGrafValue.INT64(v)
    if isinstance(v, float):
        return MiniGrafValue.FLOAT64(v)
    if isinstance(v, str):
        return MiniGrafValue.TEXT(v)
    if v is None:
        return MiniGrafValue.NULL()
    if isinstance(v, (set, frozenset)):
        return MiniGrafValue.SET([_set_element(name, e) for e in v])
    return None


def _set_element(name, e):
    """An element of a Python set as a ``MiniGrafValue``. A UUID is a ref.
    ``minigraf.Value`` is not hashable, so keyword elements need
    ``Value.SET([...])``."""
    value = _plain_value(name, e)
    if value is not None:
        return value
    if isinstance(e, _uuid.UUID):
        return MiniGrafValue.REF(str(e))
    raise TypeError(
        f"slot ${name}: cannot put a {type(e).__name__} in a set; use bool, int, float, "
        "str, None, uuid.UUID, or Value.SET([...]) for keywords"
    )


def _bind_value(name, v):
    """A plain Python value or a typed form as a ``MiniGrafBindValue``."""
    if isinstance(v, MiniGrafBindValue):
        return v
    value = _plain_value(name, v)
    if value is not None:
        return MiniGrafBindValue.VALUE(value)
    if isinstance(v, _uuid.UUID):
        return MiniGrafBindValue.ENTITY(str(v))
    raise TypeError(
        f"slot ${name}: cannot bind a {type(v).__name__}; use bool, int, float, str, "
        "None, set, frozenset, uuid.UUID, a minigraf.Value or "
        "minigraf.Entity/TxCount/Timestamp/ANY_VALID_TIME"
    )


def _bindings(mapping, kwargs):
    merged = dict(mapping or {})
    merged.update(kwargs)
    return {name: _bind_value(name, v) for name, v in merged.items()}


_prepared_execute = MiniGrafPreparedQuery.execute
_prepared_query = MiniGrafPreparedQuery.query


def _execute(self, bindings=None, /, **kwargs):
    """Run the query with its slots bound, from a dict and/or keyword
    arguments named without the ``$``; returns JSON like ``MiniGrafDb.execute``.
    Plain ``bool``, ``int``, ``float``, ``str``, ``None`` and ``uuid.UUID``
    values bind as they are."""
    return _prepared_execute(self, _bindings(bindings, kwargs))


def _query(self, bindings=None, /, **kwargs):
    """Run the query with its slots bound, as ``execute`` does, and return a
    cursor over its rows."""
    return _prepared_query(self, _bindings(bindings, kwargs))


MiniGrafPreparedQuery.execute = _execute
MiniGrafPreparedQuery.query = _query


# ─── Write transactions (minigraf#824) ───────────────────────────────────────

_begin_write_with = MiniGrafDb.begin_write_with
_incoming_refs = MiniGrafWriteTransaction.incoming_refs
_tx_execute_with = MiniGrafWriteTransaction.execute_with


def _begin_write(self, *, synchronous=None, chunk_facts=None):
    """Begin a write transaction. An option left as ``None`` is the database's:
    ``synchronous`` (``SyncMode.FULL``/``NORMAL``) for this commit's WAL sync,
    ``chunk_facts`` for the facts it stages before a file database writes it
    in chunks. Use it as a context manager, which rolls back on exit unless
    it was committed::

        with db.begin_write() as tx:
            tx.execute('(transact [[:alice :balance 90]])')
            tx.commit()

    While it is open it holds the write lock: on this thread, database calls
    raise INT-001; on other threads, writes and begins wait until it ends.
    """
    return _begin_write_with(
        self, TxOptions(synchronous=synchronous, chunk_facts=chunk_facts)
    )


def _execute_with(self, datalog, bindings=None, /, **kwargs):
    """Run a query or bounded update with plain or typed slot values.
    Keyword arguments override the mapping; returns the statement's JSON.
    """
    try:
        converted = _bindings(bindings, kwargs)
    except (MiniGrafError, TypeError) as conversion_error:
        # A rejected bind checks Rust's lifecycle without executing a statement.
        try:
            _tx_execute_with(self, datalog, {"invalid": MiniGrafBindValue.TX_COUNT(-1)})
        except MiniGrafError.Api as error:
            if "[API-017]" in str(error):
                raise conversion_error from None
            raise
        raise
    return _tx_execute_with(self, datalog, converted)


def _incoming_budget(value):
    # Let Rust reject out-of-i64 integers after its reentry and finished checks.
    if isinstance(value, int) and not _I64_MIN <= value <= _I64_MAX:
        return -1
    return value


def _tx_incoming_refs(self, target, max_links, max_records):
    """Discover scalar references with two exact budgets; require COMPLETE before
    deleting. EXHAUSTED has no partial links and leaves earlier writes staged.
    Invalid budgets are API-017, after reentry (INT-001) and finished (API-018).
    """
    return _incoming_refs(
        self, target, _incoming_budget(max_links), _incoming_budget(max_records)
    )


def _tx_exit(self, *exc):
    """Roll back unless committed; never commits on its own."""
    self.rollback()
    return False


MiniGrafDb.begin_write = _begin_write
MiniGrafWriteTransaction.incoming_refs = _tx_incoming_refs
MiniGrafWriteTransaction.execute_with = _execute_with


def _close_on_exit(self, *exc):
    self.close()
    return False


def _enter(self):
    return self


def _cursor_iter(self):
    """Iterate over rows (lists of JSON-decoded values), 1,000 rows per batch."""
    while True:
        batch = self.next_batch(1000)
        if batch is None:
            return
        yield from _json.loads(batch)


def _fact_log_iter(self):
    """Iterate over ``FactRecord``s, 1,000 per batch."""
    while True:
        batch = self.next_batch(1000)
        if batch is None:
            return
        yield from batch


def _writer_exit(self, exc_type, exc, tb):
    """Finish on a clean exit; abandon the build (no file) on an exception."""
    if not self.is_open():
        return False
    if exc_type is None:
        self.finish()
    else:
        self.close()
    return False


MiniGrafCursor.__iter__ = _cursor_iter
MiniGrafCursor.__enter__ = _enter
MiniGrafCursor.__exit__ = _close_on_exit
MiniGrafFactLog.__iter__ = _fact_log_iter
MiniGrafFactLog.__enter__ = _enter
MiniGrafFactLog.__exit__ = _close_on_exit
MiniGrafLogWriter.__enter__ = _enter
MiniGrafLogWriter.__exit__ = _writer_exit
MiniGrafWriteTransaction.__enter__ = _enter
MiniGrafWriteTransaction.__exit__ = _tx_exit

__all__ = [
    "ANY_VALID_TIME",
    "Accumulator",
    "Aggregate",
    "BindValue",
    "Cursor",
    "Entity",
    "FactFilter",
    "FactLog",
    "FactOrder",
    "FactRecord",
    "IncomingRef",
    "IncomingRefBudget",
    "IncomingRefs",
    "LogWriter",
    "MiniGrafAccumulator",
    "MiniGrafAggregate",
    "MiniGrafCursor",
    "MiniGrafDb",
    "MiniGrafError",
    "MiniGrafFactLog",
    "MiniGrafBindValue",
    "MiniGrafLogWriter",
    "MiniGrafPredicate",
    "MiniGrafPreparedQuery",
    "MiniGrafUdfError",
    "MiniGrafValue",
    "MiniGrafWriteTransaction",
    "OVERRIDABLE_DEFAULTS",
    "OpenOptions",
    "Overridable",
    "Predicate",
    "PreparedQuery",
    "SyncMode",
    "Timestamp",
    "TxCount",
    "TxOptions",
    "UdfError",
    "VALID_TIME_FOREVER",
    "WAL_CHECKPOINT_NEVER",
    "Value",
    "WriteTransaction",
    "open",
]
