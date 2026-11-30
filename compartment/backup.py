"""Portable authenticated snapshot. Restore requires a fresh database and the source audit key."""

import argparse
import hashlib
import hmac
import json
import os
import zipfile
from pathlib import Path

from .store import LEGACY_LIMITATION, Store, canonical, require

TABLES = {
    "schema_versions": ["version"],
    "nodes": ["id", "kind", "run", "access", "origin", "created", "body"],
    "edges": ["src", "dst", "reason"],
    "journal": ["seq", "stamp", "actor", "action", "subject", "digest", "signature"],
}
ORDER_BY = {
    "schema_versions": "version",
    "nodes": "id",
    "edges": "src,dst,reason",
    "journal": "seq",
}


def empty_tables():
    return {
        "schema_versions": [{"version": 1}],
        "nodes": [],
        "edges": [],
        "journal": [],
    }


def legacy_adoption(head):
    return {
        "legacy_head": head,
        "limitation": LEGACY_LIMITATION,
        "trust": "operator approved the reconciled live state for this signed snapshot",
    }


def backup(store, path, *, adopt_legacy=False):
    with store.transaction(write=False) as tx:
        present = {name for name in TABLES if tx.table_exists(name)}
        require(
            not present or present == set(TABLES),
            "Incomplete database schema",
        )
        adoption = None
        if not present:
            head, rows, evidence = "", empty_tables(), []
        else:
            version = tx.journal_version()
            if version == 1:
                require(
                    adopt_legacy,
                    "Legacy backup requires explicit --adopt-legacy after reconciliation",
                )
                head = tx.verify_legacy_journal()
                adoption = legacy_adoption(head)
            else:
                head = tx.verify_journal()
            rows = {
                name: [
                    dict(row)
                    for row in tx.sql(
                        "SELECT * FROM " + name + " ORDER BY " + ORDER_BY[name]
                    )
                ]
                for name in TABLES
            }
            evidence = tx.all("evidence")
        data = {"format": 1, "head": head, "tables": rows}
        if adoption:
            data["legacy_adoption"] = adoption
        manifest = canonical(data).encode()
        with zipfile.ZipFile(path, "x", zipfile.ZIP_DEFLATED) as z:
            z.writestr("snapshot.json", manifest)
            z.writestr("signature", hmac.new(store.key, manifest, "sha256").hexdigest())
            seen = set()
            for n in evidence:
                checksum = n["body"]["sha256"]
                if checksum not in seen:
                    z.writestr("artifacts/" + checksum, tx.read_artifact(n["id"]))
                    seen.add(checksum)


def restore(store, path):
    store.initialize()
    with zipfile.ZipFile(path) as z, store.transaction() as tx:
        require(
            not tx.all() and not tx.sql("SELECT 1 FROM journal").fetchone(),
            "Restore target must be empty",
        )
        raw = z.read("snapshot.json")
        require(
            hmac.compare_digest(
                z.read("signature").decode(),
                hmac.new(store.key, raw, "sha256").hexdigest(),
            ),
            "Invalid snapshot signature",
        )
        data = json.loads(raw)
        require(
            data["format"] == 1
            and data["tables"]["schema_versions"] == [{"version": 1}],
            "Unsupported snapshot",
        )
        for name in ("nodes", "edges", "journal"):
            cols = TABLES[name]
            q = (
                "INSERT INTO "
                + name
                + " ("
                + ",".join(cols)
                + ") VALUES ("
                + ",".join("?" for _ in cols)
                + ")"
            )
            for row in data["tables"][name]:
                tx.sql(q, [row[c] for c in cols])
        version = tx.journal_version()
        if version == 1:
            adoption = data.get("legacy_adoption")
            require(
                adoption is None or adoption == legacy_adoption(data["head"]),
                "Unsupported snapshot",
            )
            require(tx.verify_legacy_journal() == data["head"], "Audit head mismatch")
            tx.adopt_legacy("signed-snapshot", hashlib.sha256(raw).hexdigest())
        else:
            require("legacy_adoption" not in data, "Unsupported snapshot")
            require(tx.verify_journal() == data["head"], "Audit head mismatch")
        for n in tx.all("evidence"):
            checksum = n["body"]["sha256"]
            raw = z.read("artifacts/" + checksum)
            require(
                hashlib.sha256(raw).hexdigest() == checksum, "Artifact digest mismatch"
            )
            dest = store.directory / checksum
            dest.write_bytes(raw)
        from .runtime import intervene

        for r in tx.all("run"):
            if r["body"]["status"] == "active":
                intervene(tx, r["id"], "restore", "pause")
        for s in tx.all("schedule"):
            if s["body"]["enabled"]:
                tx.change(s["id"], "restore", enabled=False)
        tx.audit("restore", "snapshot.verified", "policy", {"head": data["head"]})


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["backup", "restore"])
    parser.add_argument("archive", type=Path)
    parser.add_argument(
        "--adopt-legacy",
        action="store_true",
        help="sign a reconciled legacy store while recording its trust limitation",
    )
    args = parser.parse_args()
    store = Store(
        os.environ["DATABASE_URL"], os.environ["ARTIFACT_DIR"], os.environ["AUDIT_KEY"]
    )
    if args.action == "backup":
        backup(store, args.archive, adopt_legacy=args.adopt_legacy)
    else:
        require(not args.adopt_legacy, "--adopt-legacy applies only to backup")
        restore(store, args.archive)


if __name__ == "__main__":
    main()
