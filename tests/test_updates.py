import json
from pathlib import Path
import runpy
import uuid

import minigraf

contract = runpy.run_path(str(Path(__file__).parents[1] / "consumer-test" / "updates.py"))


def test_updates_commit_reopen_rollback_and_precedence(tmp_path):
    contract["updates"](str(tmp_path / "updates.graph"))


def test_updates_preserve_stored_types():
    contract["stored_types"]()


def test_update_queries_refuse_callback_reentry():
    contract["reentry"]()


def test_cookbook_cascade_retains_exactly_six_facts():
    root = uuid.uuid5(uuid.NAMESPACE_OID, ":root")
    child = uuid.uuid5(uuid.NAMESPACE_OID, ":child")
    db = minigraf.MiniGrafDb.open_in_memory()
    db.execute(f'''(transact {{:valid-from "2000-01-01" :valid-to "2001-01-01"}} [
        [:root :kind :message] [:root :text "post"]
        [:child :kind :message] [:child :reply-of #uuid "{root}"]
        [:leaf :kind :message] [:leaf :reply-of #uuid "{child}"]
        [:alias :kind :message] [:alias :reply-of :root]
        [:fan :likes #uuid "{root}"] [:fan :likes :root]
        [:tag :tags #uuid "{child}"] [:tag :tags :child]
        [:outside :text "unrelated"]
        [:audit :mentions #uuid "{root}"]])''')
    db.execute("(rule [(reach ?p ?p) [?p :kind :message]])")
    db.execute("""(rule [(reach ?p ?m) [?p :kind :message]
        [?c :reply-of ?edge] [(ref? ?edge)] [(= ?edge ?p)]
        (reach ?c ?m)])""")
    with db.begin_write() as tx:
        result = tx.execute_with(
            """(update [:where (reach $root ?m)
                (or
                    (and [?m ?a ?v] [(ref? ?m)] [?e :kind :message] [(= ?e ?m)])
                    (and [?e :likes ?v] [(ref? ?v)] [(= ?v ?m)]
                         [?e ?a ?v] [(= ?a :likes)])
                    (and [?e :tags ?v] [(ref? ?v)] [(= ?v ?m)]
                         [?e ?a ?v] [(= ?a :tags)]))
                :retract [[?e ?a ?v]] :any-valid-time
                :max-work 10000 :max-writes 100])""",
            root=minigraf.Entity(root),
        )
        assert json.loads(result) == {"ok": True}
        tx.commit()
    remaining = json.loads(db.execute(
        "(query [:find ?e ?a ?v :where [?e ?a ?v] :any-valid-time])"
    ))["results"]
    expected = [
        [str(uuid.uuid5(uuid.NAMESPACE_OID, entity)), attribute, value]
        for entity, attribute, value in [
            (":alias", ":kind", ":message"),
            (":alias", ":reply-of", ":root"),
            (":fan", ":likes", ":root"),
            (":tag", ":tags", ":child"),
            (":outside", ":text", "unrelated"),
            (":audit", ":mentions", str(root)),
        ]
    ]
    assert sorted(remaining) == sorted(expected)
