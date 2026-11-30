"""Measure one committed Tx.change as signed journal history grows."""

import argparse
import csv
import math
import os
import sqlite3
import statistics
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path
from time import perf_counter_ns
from urllib.parse import parse_qsl, urlencode, urlsplit
from uuid import uuid4

from compartment.store import Store


TARGETS = (100, 1_000, 10_000, 50_000, 100_000)
WARMUPS = 2
SAMPLES = 20
ROUNDS = 3
FIELDS = ("engine", "round", "target_rows", "sample", "rows_before",
          "change_ms", "transaction_ms")


@contextmanager
def disposable_store(engine, root):
    key = "synthetic journal benchmark"
    if engine == "sqlite":
        yield Store(str(root / "bench.db"), root / "artifacts", key)
        return

    import psycopg
    from psycopg import sql

    admin_url = os.environ["JOURNAL_BENCHMARK_POSTGRES_URL"]
    parts = urlsplit(admin_url)
    if parts.scheme not in {"postgres", "postgresql"}:
        raise ValueError("Expected a PostgreSQL URL")
    name = "journal_bench_" + uuid4().hex
    options = [(k, v) for k, v in parse_qsl(parts.query) if k != "dbname"]
    db_url = f"{parts.scheme}://{parts.netloc}/{name}"
    if options:
        db_url += "?" + urlencode(options)
    with psycopg.connect(admin_url, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
        try:
            yield Store(db_url, root / "artifacts", key)
        finally:
            admin.execute(sql.SQL("DROP DATABASE {}").format(sql.Identifier(name)))


def count_rows(tx, table):
    return tx.sql("SELECT COUNT(*) AS n FROM " + table).fetchone()["n"]


def update(store, value):
    start = perf_counter_ns()
    with store.transaction() as tx:
        before_change = perf_counter_ns()
        tx.change("target", "benchmark", value=value)
        after_change = perf_counter_ns()
    committed = perf_counter_ns()
    return (after_change - before_change) / 1e6, (committed - start) / 1e6


def run_round(store, engine, round_id, writer, output):
    store.initialize()
    with store.transaction() as tx:
        tx.add("sample", {"value": 0}, id="target")
        for i in range(7):
            tx.add("sample", {"value": i}, id=f"child-{i}", parent="target")
        rows = count_rows(tx, "journal")
        assert count_rows(tx, "nodes") == 8 and count_rows(tx, "edges") == 7
    for target in TARGETS:
        # Grow only history. These signed public audit events have no graph side effects.
        with store.transaction() as tx:
            for index in range(rows, target - WARMUPS):
                tx.audit("benchmark", "benchmark.tick", "target", {"index": index})
        for i in range(WARMUPS):
            update(store, -(i + 1))
        with store.transaction(write=False) as tx:
            assert count_rows(tx, "journal") == target
        times = []
        for sample in range(SAMPLES):
            inside, elapsed = update(store, target + sample)
            writer.writerow((engine, round_id, target, sample + 1, target + sample,
                             f"{inside:.6f}", f"{elapsed:.6f}"))
            times.append(elapsed)
        rows = target + SAMPLES
        with store.transaction(write=False) as tx:
            assert count_rows(tx, "journal") == rows
            assert tx.get("target")["body"]["value"] == rows - 1
            assert tx.verify_journal()
        output.flush()
        p95 = sorted(times)[math.ceil(0.95 * len(times)) - 1]
        print(f"{engine} round {round_id} at {target:,} rows: "
              f"median {statistics.median(times):.2f} ms, p95 {p95:.2f} ms", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True, help="New CSV path")
    parser.add_argument("--engine", choices=("both", "sqlite", "postgres"), default="both")
    args = parser.parse_args()
    if args.engine != "sqlite" and not os.environ.get("JOURNAL_BENCHMARK_POSTGRES_URL"):
        parser.error("Set JOURNAL_BENCHMARK_POSTGRES_URL to a disposable cluster's admin URL")
    print(f"Python {sys.version.split()[0]}, SQLite {sqlite3.sqlite_version}", flush=True)
    with args.output.open("x", newline="") as output:
        writer = csv.writer(output, lineterminator="\n")
        writer.writerow(FIELDS)
        for round_id in range(1, ROUNDS + 1):
            engines = ("sqlite", "postgres") if round_id % 2 else ("postgres", "sqlite")
            for engine in engines:
                if args.engine not in ("both", engine):
                    continue
                with tempfile.TemporaryDirectory() as folder:
                    with disposable_store(engine, Path(folder)) as store:
                        run_round(store, engine, round_id, writer, output)


if __name__ == "__main__":
    main()
