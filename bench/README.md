# Nightly binding benchmarks (Refs project-minigraf/minigraf#776 P16)

Run from this worktree after building the local binding. No released package
is loaded as a fallback. Build on Linux:

```sh
python3 -m venv target/bench-venv
source target/bench-venv/bin/activate
pip install "maturin>=1.5,<2"
export CARGO_TARGET_DIR="$PWD/target/p16"
cargo build --bin uniffi-bindgen
maturin develop --release
target/bench-venv/bin/python bench/nightly.py --test
```

With `--test`, the script runs each operation once and checks the expected result
without timing it. Omit it only in GitHub Actions to collect median latency (nanoseconds)
in `binding-results.json`. Do not run timed cases on a developer laptop or
on the occupied benchmark machine.

IDs use `binding/python/` and the six suffixes
`prepared_execute/1k`, `cursor_batch_1/1k`, `cursor_batch_256/1k`,
`set_roundtrip/2`, `predicate/1k`, `aggregate/1k`.

Fixtures contain 1,000 deterministic integer facts and one two-element set.
Timing excludes setup, query preparation, function registration, and result checks.
It includes decoding results and closing cursors. Each call that takes a set creates
a new one. The callbacks run in Python.

The [core binding benchmark guide](https://github.com/project-minigraf/minigraf/blob/main/docs/BINDING_BENCHMARKS.md) lists which jobs run where, how each build records and verifies
its source commit, the dedicated Bencher testbeds, and cases that are tested
only by hand. Each job allows a provisional 5–15 minutes plus setup. The
core `bindings` matrix uses a temporary Cargo patch to build this binding against
the core commit it measures, without changing the dependency in this repository.
In the original rollout, the Python binding PR needed to land before the core
workflow PRs. Phase B called for dispatching the core jobs one at a time, then
checking the uploaded measurements and their benchmark history.
