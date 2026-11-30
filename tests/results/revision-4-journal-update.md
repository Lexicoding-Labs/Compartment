# Revision 4 journal update latency

The measured revision was `0066218a411ba1c4bf849acd27341b3de9e88c34` on November 30, 2026. Its source tree matched the Daybreak revision 4 patch applied to base `a5afd2bc64a17611460f2544db5a2bdd7f0c7ff3`.

## Committed update latency

The timer starts before opening the database connection and stops after commit and connection close. Times include transaction setup, locking, integrity verification, the node write, the signed audit append and commit.

| Starting journal entries | SQLite median | SQLite p95 | PostgreSQL median | PostgreSQL p95 |
| ---: | ---: | ---: | ---: | ---: |
| 100 | 0.70 ms | 0.84 ms | 2.27 ms | 2.64 ms |
| 1,000 | 3.36 ms | 3.74 ms | 4.99 ms | 5.43 ms |
| 10,000 | 30.34 ms | 32.49 ms | 32.03 ms | 32.95 ms |
| 50,000 | 152.53 ms | 161.68 ms | 152.81 ms | 178.78 ms |
| 100,000 | 302.37 ms | 365.78 ms | 302.96 ms | 445.96 ms |

From 10,000 to 100,000 entries, each additional 10,000 entries added 30.2 ms to SQLite median update latency and 30.1 ms to PostgreSQL on this host (endpoint estimates). At 100,000 entries, median time inside `Tx.change` accounted for 99.8% and 99.4% of the respective median transaction times. Revision 4 replays the signed history before each update.

## Time inside Tx.change

This second timer isolates the method call inside the same measured transactions.

| Starting journal entries | SQLite median | SQLite p95 | PostgreSQL median | PostgreSQL p95 |
| ---: | ---: | ---: | ---: | ---: |
| 100 | 0.49 ms | 0.58 ms | 0.98 ms | 1.14 ms |
| 1,000 | 3.13 ms | 3.48 ms | 3.65 ms | 3.91 ms |
| 10,000 | 29.97 ms | 32.01 ms | 30.51 ms | 31.42 ms |
| 50,000 | 151.91 ms | 161.08 ms | 150.94 ms | 176.81 ms |
| 100,000 | 301.77 ms | 365.15 ms | 301.17 ms | 442.37 ms |

## Workload and environment

Each sample updated one existing node and committed through the normal store transaction. Eight live nodes and seven edges stayed fixed. Signed synthetic audit events increased history without changing the graph. Three fresh databases per engine each contributed 20 measured updates after two warm-ups per size (60 observations per engine and size, 600 total). The first measured update began at the stated entry count. Each subsequent update added one entry, so the last began 19 entries higher. Engines ran serially, with the order reversed in round two. The tables pool samples across rounds and use the nearest-rank p95.

The host was an Apple M5 MacBook Air with 16 GB RAM and macOS 27.3. Python 3.11.16 used SQLite 3.53.1 and psycopg 3.2.13 with PostgreSQL 16.2 on a private Unix socket. Both databases used their default local durability settings. Each sample opened a fresh connection. The workload had one writer, warm data and a small fixed graph. Network latency, cold starts, concurrent writers and growing live state require separate measurements.

## Regression results

| Regression suite | SQLite 3.53.1 | PostgreSQL 16.2 |
| --- | ---: | ---: |
| Update, migration, backup and restore journal regressions | 5/5 | 5/5 |
| Existing control tests | 19/19 | 19/19 |

All 48 executions passed with zero skips. Repository test discovery with PostgreSQL enabled ran 29 cases. A test runner then routed the same 19 control tests to isolated PostgreSQL schemas through the production Store. Both runs used the same source as the benchmark.

## Integration status

The implementation PR (#6) merged at `97856a947fbd09fb5ee7d7608175072e4c7fffca` while these measurements were being collected. Test discovery on that merge failed during import. In `compartment/store.py`, consecutive `Tx.all` declarations on lines 174 and 175 leave the first declaration without a body. Removing that line alone exposes another indentation error in the deletion path. Comparison with the measured revision also shows mixed journal migration and restore implementations. The 48 passes and latency figures above apply to the saved revision. The merge needs a separate integration repair.

## Reproduce the measurements

From a checkout containing this benchmark and the measured Git object, install the project requirements and set `JOURNAL_BENCHMARK_POSTGRES_URL` to an admin URL on a disposable PostgreSQL cluster. These commands load the measured source into a temporary directory and run the benchmark with it. The runner creates and removes one uniquely named database per PostgreSQL round. SQLite uses temporary files. Choose a new CSV path for every run.

```sh
benchmark_source=$(mktemp -d)
git archive 0066218a411ba1c4bf849acd27341b3de9e88c34 compartment | tar -x -C "$benchmark_source"
PYTHONPATH="$benchmark_source" python tests/benchmark_journal_update.py --output update-latency.csv
```

Use `--engine sqlite` or `--engine postgres` to run one engine. The accompanying CSV contains both timers and the pre-update journal length for every sample.
