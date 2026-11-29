"""Write transactions (minigraf#824): begin, execute, commit or roll back."""

import json
import threading

import pytest

import minigraf
from minigraf import MiniGrafDb, MiniGrafError, Predicate, SyncMode

NAMES = "(query [:find ?n :where [?e :person/name ?n]])"
SETUP = '(transact [[:alice :person/name "Alice"] [:bob :person/name "Bob"]])'


def names(result):
    return sorted(row[0] for row in json.loads(result)["results"])


def code(err):
    return str(err).split("[", 1)[1][:7]


@pytest.fixture
def db():
    db = MiniGrafDb.open_in_memory()
    db.execute(SETUP)
    return db


def test_commit_reads_its_own_writes(tmp_path):
    path = str(tmp_path / "g.graph")
    db = minigraf.open(path)
    db.execute(SETUP)
    tx = db.begin_write()
    assert json.loads(tx.execute('(transact [[:carol :person/name "Carol"]])')) == {"ok": True}
    tx.execute('(retract [[:bob :person/name "Bob"]])')
    assert names(tx.execute(NAMES)) == ["Alice", "Carol"]

    # Another thread reads the committed state meanwhile.
    seen = []
    t = threading.Thread(target=lambda: seen.append(names(db.execute(NAMES))))
    t.start()
    t.join(30)
    assert seen == [["Alice", "Bob"]]

    tx.commit()
    assert names(db.execute(NAMES)) == ["Alice", "Carol"]
    del tx, db
    assert names(minigraf.open(path).execute(NAMES)) == ["Alice", "Carol"]


def test_rollback(db):
    tx = db.begin_write()
    tx.execute('(transact [[:carol :person/name "Carol"]])')
    tx.rollback()
    assert names(db.execute(NAMES)) == ["Alice", "Bob"]


def test_with_block_rolls_back_unless_committed(db):
    with db.begin_write() as tx:
        tx.execute('(transact [[:carol :person/name "Carol"]])')
    assert names(db.execute(NAMES)) == ["Alice", "Bob"], "no commit on a clean exit"

    with pytest.raises(RuntimeError):
        with db.begin_write() as tx:
            tx.execute('(transact [[:dave :person/name "Dave"]])')
            raise RuntimeError("boom")
    assert names(db.execute(NAMES)) == ["Alice", "Bob"], "rolled back on an exception"
    db.execute('(transact [[:erin :person/name "Erin"]])')  # the lock is free

    with db.begin_write() as tx:
        tx.execute('(transact [[:frank :person/name "Frank"]])')
        tx.commit()
    assert names(db.execute(NAMES)) == ["Alice", "Bob", "Erin", "Frank"]


def test_finished_transaction_is_api018(db):
    tx = db.begin_write()
    tx.commit()
    with pytest.raises(MiniGrafError) as e:
        tx.execute(NAMES)
    assert code(e.value) == "API-018"
    with pytest.raises(MiniGrafError) as e:
        tx.commit()
    assert code(e.value) == "API-018"
    tx.rollback()  # does nothing
    assert not tx.is_open()


def test_failed_statement_stays_open(db):
    tx = db.begin_write()
    with pytest.raises(MiniGrafError) as e:
        tx.execute("(transact [[:a")
    assert code(e.value) == "PRS-004"
    tx.execute('(transact [[:carol :person/name "Carol"]])')
    tx.commit()
    assert names(db.execute(NAMES)) == ["Alice", "Bob", "Carol"]


def test_begin_thread_gets_int001(db):
    with db.begin_write() as tx:
        with pytest.raises(MiniGrafError) as e:
            db.execute(NAMES)
        assert code(e.value) == "INT-001"
        tx.commit()
    db.execute(NAMES)


def test_options(tmp_path, db):
    with pytest.raises(MiniGrafError) as e:
        db.begin_write(chunk_facts=-1)
    assert code(e.value) == "API-017"

    path = str(tmp_path / "g.graph")
    file_db = minigraf.open(path)
    with file_db.begin_write(synchronous=SyncMode.NORMAL, chunk_facts=2) as tx:
        for i in range(5):
            tx.execute(f'(transact [[:p{i} :person/name "P{i}"]])')
        tx.commit()
    del tx, file_db
    assert len(names(minigraf.open(path).execute(NAMES))) == 5

    ro = minigraf.open(path, read_only=True)
    with pytest.raises(MiniGrafError) as e:
        ro.begin_write()
    assert code(e.value) == "API-014"


def test_user_function_calling_its_own_transaction_gets_int001(db):
    """minigraf#886: such a call waited on the transaction forever."""
    seen = []

    class CallsItsTx(Predicate):
        def __init__(self, tx):
            self.tx = tx

        def test(self, value):
            for call in (lambda: self.tx.execute(NAMES), self.tx.commit, self.tx.rollback):
                try:
                    call()
                    seen.append("no error")
                except MiniGrafError as e:
                    seen.append(code(e))
            seen.append(self.tx.is_open())
            return True

    tx = db.begin_write()
    db.register_predicate("calls-tx?", CallsItsTx(tx))
    query = "(query [:find ?n :where [?e :person/name ?n] [(calls-tx? ?n)]])"
    assert names(tx.execute(query)) == ["Alice", "Bob"]
    assert seen == ["INT-001", "INT-001", "INT-001", True] * 2
    # The refused commit and rollback left it open.
    assert tx.is_open()
    tx.execute('(transact [[:carol :person/name "Carol"]])')
    tx.commit()
    assert names(db.execute(NAMES)) == ["Alice", "Bob", "Carol"]


INCOMING_TARGET = "82958a33-8334-5ef8-ae38-de39ce3fab69"
INCOMING_SOURCE = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
INCOMING_SETUP = f'''(transact [[#uuid "{INCOMING_SOURCE}" :edge #uuid "{INCOMING_TARGET}"]
    [#uuid "{INCOMING_SOURCE}" :other #uuid "{INCOMING_TARGET}"]
    [:alias :edge :target] [:text :edge "{INCOMING_TARGET}"]
    [:set :edge #{{#uuid "{INCOMING_TARGET}"}}]])'''


def incoming_links(tx):
    result = tx.incoming_refs(INCOMING_TARGET.upper(), 2, 100)
    assert isinstance(result, minigraf.IncomingRefs.COMPLETE)
    assert 2 <= result.records_examined <= 100
    assert all(isinstance(link, minigraf.IncomingRef) for link in result.links)
    return {(link.source, link.attribute) for link in result.links}


def test_incoming_refs_outcomes_and_retry(db):
    for name in ("IncomingRef", "IncomingRefBudget", "IncomingRefs"):
        assert name in minigraf.__all__
    tx = db.begin_write()
    empty = tx.incoming_refs(INCOMING_TARGET, 0, 0)
    assert isinstance(empty, minigraf.IncomingRefs.COMPLETE)
    assert empty.links == [] and empty.records_examined == 0
    tx.execute(INCOMING_SETUP)
    for links, records, budget in (
        (1, 100, minigraf.IncomingRefBudget.LINKS),
        (2, 1, minigraf.IncomingRefBudget.RECORDS),
        (0, 0, minigraf.IncomingRefBudget.RECORDS),
    ):
        result = tx.incoming_refs(INCOMING_TARGET, links, records)
        assert isinstance(result, minigraf.IncomingRefs.EXHAUSTED)
        assert result.budget == budget and result.records_examined <= records
        assert not hasattr(result, "links")
        assert tx.is_open()
    assert incoming_links(tx) == {(INCOMING_SOURCE, ":edge"), (INCOMING_SOURCE, ":other")}
    tx.rollback()
    with db.begin_write() as tx:
        assert tx.incoming_refs(INCOMING_TARGET, 0, 0).links == []


def test_incoming_refs_commit_reopen_and_rollback(tmp_path):
    path = str(tmp_path / "incoming.graph")
    db = minigraf.open(path)
    with db.begin_write() as tx:
        tx.execute(INCOMING_SETUP)
        assert len(incoming_links(tx)) == 2
        tx.commit()
    with pytest.raises(MiniGrafError, match=r"\[API-018\]"):
        tx.incoming_refs(INCOMING_TARGET, 2, 100)
    del tx, db
    db = minigraf.open(path)
    with db.begin_write() as tx:
        assert len(incoming_links(tx)) == 2
        tx.execute(f'(retract [[#uuid "{INCOMING_SOURCE}" :edge #uuid "{INCOMING_TARGET}"]])')
        assert incoming_links(tx) == {(INCOMING_SOURCE, ":other")}
    with db.begin_write() as tx:
        assert len(incoming_links(tx)) == 2


def invalid_incoming_calls(tx, target=INCOMING_TARGET):
    yield lambda: tx.incoming_refs("invalid", 2, 100)
    for n in (-1, 2**63, -(2**63) - 1):
        for links, records in ((n, 100), (2, n)):
            yield lambda links=links, records=records: tx.incoming_refs(target, links, records)
            yield lambda links=links, records=records: tx.incoming_refs(
                target=target, max_links=links, max_records=records
            )


def test_incoming_refs_invalid_budgets_preserve_precedence(db):
    with db.begin_write() as tx:
        for call in invalid_incoming_calls(tx):
            with pytest.raises(MiniGrafError, match=r"\[API-017\]"):
                call()
        tx.execute(INCOMING_SETUP)
        assert len(incoming_links(tx)) == 2
        tx.commit()
    for call in invalid_incoming_calls(tx, "invalid"):
        with pytest.raises(MiniGrafError, match=r"\[API-018\]"):
            call()


def test_incoming_refs_callback_reentry_before_validation(db):
    seen = []

    class CallsItsTx(Predicate):
        def __init__(self, tx):
            self.tx = tx

        def test(self, value):
            calls = [lambda: self.tx.incoming_refs(INCOMING_TARGET, 2, 100)]
            calls.extend(invalid_incoming_calls(self.tx, "invalid"))
            for call in calls:
                try:
                    call()
                    seen.append("no error")
                except MiniGrafError as error:
                    seen.append(code(error))
            return True

    with db.begin_write() as tx:
        db.register_predicate("incoming?", CallsItsTx(tx))
        assert names(tx.execute("(query [:find ?n :where [?e :person/name ?n] [(incoming? ?n)]])")) == ["Alice", "Bob"]
        assert seen == ["INT-001"] * 28
        tx.execute(INCOMING_SETUP)
        assert len(incoming_links(tx)) == 2
        tx.commit()
