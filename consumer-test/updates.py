import json
import os
import sys
import uuid

import minigraf

UPDATE = """(update [:where [?e :task/status :draft]
    :retract [[?e :task/status :draft]] :assert [[?e $attr $next]]
    :max-work $work :max-writes $writes])"""
STATUS = "(query [:find ?s :where [?e :task/status ?s] :order-by [?s]])"
BINDINGS = dict(attr=minigraf.Value.KEYWORD(":task/status"),
                next=minigraf.Value.KEYWORD(":ready"), work=1000, writes=6)


def rows(result):
    return json.loads(result)["results"]


def expect(code, call):
    try:
        call()
    except minigraf.MiniGrafError as error:
        assert f"[{code}]" in str(error), str(error)
    else:
        raise AssertionError(f"expected {code}")


def updates(path):
    db = minigraf.open(path)
    expect("API-028", lambda: db.execute(UPDATE))
    with db.begin_write() as tx:
        tx.execute("(transact [[:a :task/status :draft] [:b :task/status :draft] [:c :task/status :draft]])")
        for code, changes in [("QRY-016", dict(work=0)), ("QRY-017", dict(writes=5)),
                              ("API-024", dict(attr=":status"))]:
            expect(code, lambda: tx.execute_with(UPDATE, BINDINGS, **changes))
            assert rows(tx.execute(STATUS)) == [[":draft"]] * 3
        expect("API-017", lambda: tx.execute_with("invalid", bad=2**63))
        assert json.loads(tx.execute_with(UPDATE, BINDINGS, writes=6)) == {"ok": True}
        assert rows(tx.execute_with("(query [:find ?s :where [?e :task/status ?s] [(= ?s $wanted)]])",
                                    wanted=minigraf.Value.KEYWORD(":ready"))) == [[":ready"]] * 3
        tx.execute("(update [:where [?e :task/status :ready] :assert [[?e :seen true]] :max-work 1000 :max-writes 3])")
        tx.commit()
    for call in [lambda: tx.execute_with("invalid", bad=2**63),
                 lambda: tx.execute_with("invalid", bad=minigraf.Entity("invalid")),
                 lambda: tx.execute(UPDATE)]:
        expect("API-018", call)
    del tx, db
    db = minigraf.open(path)
    assert rows(db.execute(STATUS)) == [[":ready"]] * 3
    for explicit in [False, True]:
        with db.begin_write() as tx:
            tx.execute_with("(update [:where [?e :task/status :ready] :retract [[?e :task/status :ready]] :max-work 1000 :max-writes 3])")
            assert rows(tx.execute(STATUS)) == []
            if explicit:
                tx.rollback()
        assert rows(db.execute(STATUS)) == [[":ready"]] * 3
    tx = db.begin_write()
    tx.execute_with("(query [:find ?s :where [?e :task/status ?s]])", None)
    tx.rollback()


def stored_types():
    db = minigraf.MiniGrafDb.open_in_memory()
    target = uuid.UUID("00000000-0000-0000-0000-000000000007")
    values = [target, minigraf.Value.KEYWORD(":" + str(target)), str(target),
              '\"]) (transact [[:evil :n 1]])']
    with db.begin_write() as tx:
        tx.execute("(transact [[:e :seed 1]])")
        for value in values:
            tx.execute_with("(update [:where [?e :seed 1] :assert [[?e :value $v]] :max-work 100 :max-writes 1])", v=value)
        for predicate in ["ref?", "keyword?"]:
            assert len(rows(tx.execute_with(f"(query [:find ?v :where [?e :value ?v] [({predicate} ?v)]])"))) == 1
        assert len(rows(tx.execute("(query [:find ?v :where [?e :value ?v]])"))) == 4
        assert len(tx.incoming_refs(str(target), 1, 100).links) == 1
        tx.commit()
    with db.fact_log(minigraf.FactFilter(attributes=[":value"])) as log:
        actual = [record.value for record in log]
    assert len(actual) == 4
    expected = [minigraf.Value.REF(str(target)), values[1], minigraf.Value.TEXT(values[2]), minigraf.Value.TEXT(values[3])]
    assert all(value in actual for value in expected)


def reentry():
    db = minigraf.MiniGrafDb.open_in_memory()
    seen = []

    class Callback(minigraf.Predicate):
        def test(self, value):
            calls = [lambda: tx.execute("invalid"),
                     lambda: tx.execute_with("invalid", bad=2**63),
                     lambda: tx.execute_with("invalid", bad=minigraf.Entity("invalid")),
                     lambda: tx.incoming_refs("invalid", -1, -1), tx.commit, tx.rollback]
            for call in calls:
                expect("INT-001", call)
                seen.append(True)
            return True

    db.register_predicate("callback?", Callback())
    with db.begin_write() as tx:
        tx.execute("(transact [[:a :task/status :draft]])")
        query = "(query [:find ?s :where [?e :task/status ?s] [(callback? ?s)]])"
        assert rows(tx.execute(query)) == [[":draft"]]
        assert rows(tx.execute_with(query)) == [[":draft"]]
        assert seen == [True] * 12
        tx.execute_with(UPDATE, BINDINGS)
        tx.commit()


if __name__ == "__main__":
    updates(os.path.join(sys.argv[1], "updates.graph"))
    stored_types()
    reentry()
    print("ok: updates, types, rollback, reopen and reentry")
