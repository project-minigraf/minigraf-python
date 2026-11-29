"""The consumer contract every binding checks (spec §4): in memory,
file-backed across a reopen, MiniGrafError for invalid Datalog, and a user
predicate and aggregate (#180).

Usage: python contract.py <empty directory>
"""

import json
import os
import sys

import minigraf
from minigraf import Accumulator, Aggregate, MiniGrafDb, MiniGrafError, Predicate, UdfError, Value
from minigraf import IncomingRef, IncomingRefBudget, IncomingRefs

QUERY = "(query [:find ?n :where [?e :name ?n]])"


def names(db):
    return [row[0] for row in json.loads(db.execute(QUERY))["results"]]


mem = MiniGrafDb.open_in_memory()
mem.execute('(transact [[:alice :name "Alice"]])')
assert names(mem) == ["Alice"], "query in memory returns Alice"
print("ok: in memory")

mem.execute('(transact [[:bob :name "Bob"]])')
prepared = mem.prepare("(query [:find ?n :where [?e :name $name] [?e :name ?n]])")
for name in ("Alice", "Bob"):
    found = json.loads(prepared.execute(name=name))["results"]
    assert found == [[name]], f"prepared query finds {name}"
typed = json.loads(prepared.execute(name=Value.TEXT("Alice")))["results"]
assert typed == [["Alice"]], "prepared query takes a typed value"
print("ok: prepared query runs with plain and typed bind values")

mem.execute('(transact [[:alice :tags #{1 "x"}]])')
tags = json.loads(mem.execute("(query [:find ?t :where [?e :tags ?t]])"))["results"]
assert tags == [[["x", 1]]], "a set value comes back as an array"
member = mem.prepare("(query [:find ?t :where [?e :tags ?t] [(in? 1 $s)]])")
assert json.loads(member.execute(s={1, 2}))["results"] == [[["x", 1]]], "a set binds"
print("ok: set values come back and bind")

mem.execute("(transact [[:alice :age 30] [:bob :age 12]])")


class Adult(Predicate):
    def test(self, value):
        return value.value >= 18


class Product(Aggregate):
    def accumulator(self):
        return ProductAcc()


class ProductAcc(Accumulator):
    def __init__(self):
        self.product = 1

    def step(self, value):
        if value.value == 0:
            raise UdfError.Failed("zero")
        self.product *= value.value

    def finish(self, count):
        return Value.INT64(self.product)


mem.register_predicate("adult?", Adult())
mem.register_aggregate("product", Product())
adults = json.loads(mem.execute("(query [:find ?n :where [?e :age ?a] [(adult? ?a)] [?e :name ?n]])"))
assert adults["results"] == [["Alice"]], "a user predicate filters rows"
product = json.loads(mem.execute("(query [:find (product ?a) :where [?e :age ?a]])"))
assert product["results"] == [[360]], "a user aggregate folds values"
mem.execute("(transact [[:carol :age 0]])")
try:
    mem.execute("(query [:find (product ?a) :where [?e :age ?a]])")
except MiniGrafError.Query as e:
    assert e.msg.startswith("[QRY-014]") and "zero" in e.msg, "a raising UDF is QRY-014"
else:
    sys.exit("a raising aggregate did not fail the query")
print("ok: user predicate and aggregate, a raise is QRY-014")

try:
    mem.execute("(query [:find")
except MiniGrafError:
    print("ok: invalid Datalog raises MiniGrafError")
else:
    sys.exit("invalid Datalog did not raise MiniGrafError")

path = os.path.join(sys.argv[1], "test.graph")
db = MiniGrafDb.open(path)
db.execute('(transact [[:bob :name "Bob"]])')
db.checkpoint()
del db  # releases the file lock; the binding has no close()
again = MiniGrafDb.open(path)
assert names(again) == ["Bob"], "query after reopen returns Bob"
print("ok: file-backed survives reopen")

# minigraf#872: the override list, the new open options and a prepared setter.
assert minigraf.OVERRIDABLE_DEFAULTS == (
    minigraf.Overridable.MAX_DERIVED_FACTS,
    minigraf.Overridable.MAX_RESULTS,
    minigraf.Overridable.MAX_ITERATIONS,
), "the default override list comes from core"
limited = minigraf.open(
    os.path.join(sys.argv[1], "overrides.graph"),
    allow_overrides=[],
    transaction_chunk_facts=2,
    max_iterations=1000,
)
limited.execute("(transact [[:a :edge :b] [:b :edge :c] [:c :edge :d]])")
limited.execute("(rule [(reach ?x ?y) [?x :edge ?y]])")
limited.execute("(rule [(reach ?x ?y) [?x :edge ?z] (reach ?z ?y)])")
reach = "(query [:find ?x ?y :where (reach ?x ?y)])"
try:
    limited.execute("(query [:find ?x ?y :where (reach ?x ?y) :max-derived-facts 10])")
except MiniGrafError.Api as e:
    assert e.msg.startswith("[API-025]"), "an empty list refuses the keyword"
else:
    sys.exit("an empty override list did not refuse :max-derived-facts")
pq = limited.prepare(reach)
derived = pq.with_max_iterations(1)
try:
    derived.execute()
except MiniGrafError as e:
    assert e.msg.startswith("[INT-020]"), "the derived query has its own limit"
else:
    sys.exit("with_max_iterations(1) did not limit the derived query")
assert len(json.loads(pq.execute())["results"]) == 6, "the receiver is unchanged"
print("ok: override list, open options and a prepared setter")


# minigraf#824: write transactions through the installed package.
tx_path = os.path.join(sys.argv[1], "tx.graph")
txdb = minigraf.open(tx_path)
txdb.execute('(transact [[:alice :name "Alice"]])')
with txdb.begin_write(chunk_facts=1000) as tx:
    tx.execute('(transact [[:bob :name "Bob"]])')
    assert sorted(names(tx)) == ["Alice", "Bob"], "the transaction reads its own write"
    tx.commit()
with txdb.begin_write() as tx:
    tx.execute('(transact [[:carol :name "Carol"]])')
    tx.rollback()
try:
    with txdb.begin_write() as tx:
        tx.execute('(transact [[:dave :name "Dave"]])')
        raise ValueError("leave the block")
except ValueError:
    pass
assert sorted(names(txdb)) == ["Alice", "Bob"], "rollback and an exception discard"
try:
    tx.execute(QUERY)
except MiniGrafError.Api as e:
    assert e.msg.startswith("[API-018]"), "a finished transaction is API-018"
else:
    sys.exit("a finished transaction ran a statement")
del tx, txdb
assert sorted(names(minigraf.open(tx_path))) == ["Alice", "Bob"], "the commit survives reopen"
print("ok: write transactions commit, roll back and survive reopen")

# minigraf#925: typed incoming references and Python integer boundaries.
assert all(name in minigraf.__all__ for name in ("IncomingRef", "IncomingRefBudget", "IncomingRefs"))
target = "82958a33-8334-5ef8-ae38-de39ce3fab69"
source = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
setup = f'''(transact [[#uuid "{source}" :edge #uuid "{target}"]
    [#uuid "{source}" :other #uuid "{target}"] [:alias :edge :target]])'''


def complete(tx):
    result = tx.incoming_refs(target.upper(), 2, 100)
    assert isinstance(result, IncomingRefs.COMPLETE)
    assert result.records_examined <= 100
    assert all(isinstance(link, IncomingRef) for link in result.links)
    return {(link.source, link.attribute) for link in result.links}


def expect_code(expected, call):
    try:
        call()
    except MiniGrafError as error:
        assert error.msg.startswith(f"[{expected}]")
    else:
        raise AssertionError(f"expected {expected}")


def invalid_calls(tx, target):
    yield lambda: tx.incoming_refs("invalid", 2, 100)
    for n in (-1, 2**63, -(2**63) - 1):
        for links, records in ((n, 100), (2, n)):
            yield lambda links=links, records=records: tx.incoming_refs(target, links, records)
            yield lambda links=links, records=records: tx.incoming_refs(
                target=target, max_links=links, max_records=records
            )


incoming = MiniGrafDb.open_in_memory()
tx = incoming.begin_write()
empty = tx.incoming_refs(target, 0, 0)
assert isinstance(empty, IncomingRefs.COMPLETE) and empty.links == [] and empty.records_examined == 0
for call in invalid_calls(tx, target):
    expect_code("API-017", call)
tx.execute(setup)
for links, records, budget in ((1, 100, IncomingRefBudget.LINKS), (2, 1, IncomingRefBudget.RECORDS)):
    result = tx.incoming_refs(target, links, records)
    assert isinstance(result, IncomingRefs.EXHAUSTED) and result.budget == budget
    assert result.records_examined <= records and not hasattr(result, "links")
assert complete(tx) == {(source, ":edge"), (source, ":other")}
tx.rollback()
for call in invalid_calls(tx, "invalid"):
    expect_code("API-018", call)
with incoming.begin_write() as tx:
    assert tx.incoming_refs(target, 0, 0).links == []

incoming_path = os.path.join(sys.argv[1], "incoming.graph")
incoming = minigraf.open(incoming_path)
with incoming.begin_write() as tx:
    tx.execute(setup)
    tx.commit()
expect_code("API-018", lambda: tx.incoming_refs(target, 2, 100))
del tx, incoming
incoming = minigraf.open(incoming_path)
with incoming.begin_write() as tx:
    assert complete(tx) == {(source, ":edge"), (source, ":other")}
    tx.execute(f'(retract [[#uuid "{source}" :edge #uuid "{target}"]])')
    assert complete(tx) == {(source, ":other")}
with incoming.begin_write() as tx:
    assert complete(tx) == {(source, ":edge"), (source, ":other")}

seen = []


class IncomingCallsItsTx(Predicate):
    def __init__(self, tx):
        self.tx = tx

    def test(self, value):
        expect_code("INT-001", lambda: self.tx.incoming_refs(target, 2, 100))
        for call in invalid_calls(self.tx, "invalid"):
            expect_code("INT-001", call)
        seen.append(True)
        return True


with incoming.begin_write() as tx:
    incoming.register_predicate("incoming?", IncomingCallsItsTx(tx))
    tx.execute('(transact [[:probe :n 1]])')
    tx.execute('(query [:find ?n :where [?e :n ?n] [(incoming? ?n)]])')
    assert seen == [True]
    assert complete(tx) == {(source, ":edge"), (source, ":other")}
    tx.commit()
print("ok: incoming references, retry, reopen, rollback and error precedence")
