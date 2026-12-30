from pathlib import Path
import runpy

contract = runpy.run_path(str(Path(__file__).parents[1] / "consumer-test" / "versions.py"))


def test_versions_of_reads_and_commits(tmp_path):
    contract["versions"](str(tmp_path / "versions.graph"))


def test_a_user_function_cannot_call_what_runs_it():
    contract["reentry"]()
