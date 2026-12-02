# minigraf (Python)

Python binding for [Minigraf](https://github.com/project-minigraf/minigraf), an embedded graph database. Open a local database file without a separate server or config file. Use bi-temporal Datalog queries to ask when a fact applied and when the database recorded it.

## Installation

```bash
pip install minigraf
```

Supports Python 3.9+ on Linux (x86_64, aarch64), macOS (universal2), and Windows (x86_64).

## Quick start

```python
import json
from minigraf import MiniGrafDb

# In-memory database
db = MiniGrafDb.open_in_memory()
db.execute('(transact [[:alice :name "Alice"] [:alice :age 30]])')

result = json.loads(db.execute("(query [:find ?n ?a :where [?e :name ?n] [?e :age ?a]])"))
print(result["results"])  # [["Alice", 30]]

# File-backed (persisted to disk)
db = MiniGrafDb.open("path/to/mydb.graph")
db.execute('(transact [[:bob :name "Bob"]])')
db.checkpoint()
```

## Building from source

Requires Rust stable toolchain and `maturin`.

```bash
pip install maturin
maturin develop
```

## Cascade release

The core release cascade sends a `core-release` event. The Python release
workflow on `main` selects `v2.x` for 2.x releases. It pins the matching
core version, commits and tags the source, and publishes the tested wheels to
PyPI. See the [release workflow notes on main](https://github.com/project-minigraf/minigraf-python/blob/main/README.md#cascade-release) for retries and rehearsals.

## License

MIT OR Apache-2.0
