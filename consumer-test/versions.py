import os
import sys

import minigraf

NUMBERS = "(query [:find ?n :where [?e :n ?n]])"
BUSY = "the cursor is already reading a batch"


def expect(code, call):
    try:
        call()
    except minigraf.MiniGrafError as error:
        assert f"[{code}]" in str(error), str(error)
    else:
        raise AssertionError(f"expected {code}")


def drain(cursor):
    count = 0
    while cursor.next_batch(1) is not None:
        count += 1
    return count


def versions(path):
    db = minigraf.open(path)
    empty = db.query(NUMBERS)
    assert empty.snapshot_version() == 0
    assert drain(empty) == 0
    assert empty.snapshot_version() == 0
    db.execute("(transact [[:a :n 1]])")
    db.execute("(transact [[:b :n 2]])")
    cursors = [(db.query(NUMBERS), 2), (db.prepare(NUMBERS).query(), 2),
               (db.query("(query [:find ?n :as-of 1 :where [?e :n ?n]])"), 1)]
    with db.begin_write() as tx:
        tx.execute("(transact [[:c :n 3]])")
        version = tx.commit_with_version()
    assert version == 3 and type(version) is int
    expect("API-018", tx.commit_with_version)
    for cursor, count in cursors:
        assert cursor.snapshot_version() == 2 < version
        assert drain(cursor) == count
        assert cursor.snapshot_version() == 2
        cursor.close()
        expect("API-018", cursor.snapshot_version)
    with db.query(NUMBERS) as cursor:
        assert sorted(cursor) == [[1], [2], [3]]
        assert cursor.snapshot_version() == version
    expect("API-018", cursor.snapshot_version)

    with db.begin_write() as tx:
        tx.execute(NUMBERS)
        assert tx.commit_with_version() is None
    with db.begin_write() as tx:
        tx.execute("(retract [[:absent :n 9]])")
        assert tx.commit() is None
    assert db.query(NUMBERS).snapshot_version() == 4


def reentry():
    db = minigraf.MiniGrafDb.open_in_memory()
    db.execute("(transact [[:a :n 1]])")
    seen = []

    class CallsBack(minigraf.Predicate):
        call = None

        def test(self, value):
            try:
                self.call()
            except minigraf.MiniGrafError as error:
                seen.append(str(error))
            return True

    predicate = CallsBack()
    db.register_predicate("callback?", predicate)
    query = "(query [:find ?n :where [?e :n ?n] [(callback? ?n)]])"
    for prepared in [False, True]:
        for method in ["snapshot_version", "next_batch"]:
            cursor = db.prepare(query).query() if prepared else db.query(query)
            predicate.call = (cursor.snapshot_version if method == "snapshot_version"
                              else lambda: cursor.next_batch(1))
            assert drain(cursor) == 1
            assert BUSY in seen.pop() and not seen
            assert cursor.snapshot_version() == 1
    with db.begin_write() as tx:
        tx.execute("(transact [[:b :n 2]])")
        predicate.call = tx.commit_with_version
        tx.execute("(query [:find ?n :where [:b :n ?n] [(callback? ?n)]])")
        assert "[INT-001]" in seen.pop() and not seen
        assert tx.commit_with_version() == 2


if __name__ == "__main__":
    versions(os.path.join(sys.argv[1], "versions.graph"))
    reentry()
    print("ok: read and commit versions")
