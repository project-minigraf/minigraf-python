from pathlib import Path
import runpy

contract = runpy.run_path(str(Path(__file__).parents[1] / "consumer-test" / "updates.py"))


def test_updates_commit_reopen_rollback_and_precedence(tmp_path):
    contract["updates"](str(tmp_path / "updates.graph"))


def test_updates_preserve_stored_types():
    contract["stored_types"]()


def test_update_queries_refuse_callback_reentry():
    contract["reentry"]()
