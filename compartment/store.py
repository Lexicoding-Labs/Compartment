"""Transactional object and lineage store. Mutating service calls serialize at the control-plane gate."""

import hashlib
import hmac
import json
import os
import sqlite3
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

DDL = [
    "CREATE TABLE IF NOT EXISTS schema_versions (version INTEGER PRIMARY KEY)",
    "CREATE TABLE IF NOT EXISTS control_gate (id INTEGER PRIMARY KEY)",
    """CREATE TABLE IF NOT EXISTS nodes (
        id TEXT PRIMARY KEY, kind TEXT NOT NULL, run TEXT NOT NULL, access TEXT NOT NULL,
        origin TEXT NOT NULL, created DOUBLE PRECISION NOT NULL, body TEXT NOT NULL)""",
    "CREATE INDEX IF NOT EXISTS nodes_run_kind ON nodes(run,kind)",
    "CREATE INDEX IF NOT EXISTS nodes_kind_created ON nodes(kind,created,id)",
    """CREATE TABLE IF NOT EXISTS edges (
        src TEXT REFERENCES nodes(id), dst TEXT REFERENCES nodes(id), reason TEXT NOT NULL,
        PRIMARY KEY(src,dst,reason))""",
    "CREATE INDEX IF NOT EXISTS edges_dst ON edges(dst)",
    """CREATE TABLE IF NOT EXISTS journal (
        seq BIGINT PRIMARY KEY, stamp DOUBLE PRECISION NOT NULL, actor TEXT NOT NULL,
        action TEXT NOT NULL, subject TEXT NOT NULL, digest TEXT NOT NULL, signature TEXT NOT NULL)""",
]

JOURNAL_VERSION = 2
JOURNAL_CHECKPOINT = "integrity.checkpoint.v2"


def uid():
    return str(uuid.uuid4())


def canonical(value):
    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )


def digest(value):
    return hashlib.sha256(canonical(value).encode()).hexdigest()


class Fault(Exception):
    def __init__(self, message, code=409):
        super().__init__(message)
        self.code = code


def require(condition, message, code=409):
    if not condition:
        raise Fault(message, code)


class Store:
    def __init__(self, url, artifacts, key):
        self.url, self.directory, self.key = url, Path(artifacts), key.encode()
        self.pg = url.startswith(("postgresql://", "postgres://"))
        self.directory.mkdir(parents=True, exist_ok=True)

    def connect(self):
        if self.pg:
            import psycopg
            from psycopg.rows import dict_row

            return psycopg.connect(self.url, row_factory=dict_row)
        db = sqlite3.connect(self.url, isolation_level=None, timeout=30)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        return db

    def initialize(self, *, migrate=True):
        with self.transaction(migrate=True) as tx:
            for statement in DDL:
                tx.sql(statement)
            tx.sql("INSERT INTO control_gate VALUES (1) ON CONFLICT DO NOTHING")
            tx.sql("INSERT INTO schema_versions VALUES (1) ON CONFLICT DO NOTHING")
            if migrate:
                tx.upgrade_journal()

    @contextmanager
    def transaction(self, *, write=True, migrate=False):
        db = self.connect()
        try:
            tx = Tx(self, db)
            if self.pg:
                if migrate:
                    tx.sql("SELECT pg_advisory_xact_lock(930871)")
                elif write:
                    tx.sql("SELECT id FROM control_gate WHERE id=1 FOR UPDATE")
                else:
                    tx.sql("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            else:
                tx.sql("BEGIN IMMEDIATE" if write else "BEGIN")
            yield tx
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()


class Tx:
    def __init__(self, store, db):
        self.store, self.db = store, db

    def sql(self, sql, args=()):
        return self.db.execute(sql.replace("?", "%s") if self.store.pg else sql, args)

    @staticmethod
    def decode(row):
        return {**dict(row), "body": json.loads(row["body"])}

    @staticmethod
    def node_record(row):
        return {
            key: (
                json.loads(row[key])
                if key == "body" and isinstance(row[key], str)
                else row[key]
            )
            for key in ("id", "kind", "run", "access", "origin", "created", "body")
        }

    def get(self, id, kind=None):
        row = self.sql("SELECT * FROM nodes WHERE id=?", (id,)).fetchone()
        require(
            row and (kind is None or row["kind"] == kind), "Record unavailable", 404
        )
        return self.decode(row)

    def all(self, kind=None, run=None, limit=None):
        filters, args = [], []
        for name, val in (("kind", kind), ("run", run)):
            if val is not None:
                filters.append(name + "=?")
                args.append(val)
        where = " WHERE " + " AND ".join(filters) if filters else ""
        query = "SELECT * FROM nodes" + where + " ORDER BY created,id"
        if limit is not None:
            query += " LIMIT ?"
            args.append(limit)
        return [
            self.decode(r)
            for r in self.sql(query, args)
        ]

    def add(
        self,
        kind,
        body,
        *,
        run="",
        origin="control",
        access="org",
        id=None,
        parent=None,
        reason="contains",
    ):
        id = id or uid()
        created = time.time()
        self.sql(
            "INSERT INTO nodes VALUES (?,?,?,?,?,?,?)",
            (id, kind, run, access, origin, created, canonical(body)),
        )
        if parent:
            self.link(parent, id, reason)
        self.audit(
            origin,
            "create." + kind,
            id,
            {
                "id": id,
                "kind": kind,
                "run": run,
                "access": access,
                "origin": origin,
                "created": created,
                "body": body,
            },
        )
        return id

    def change(self, id, actor, **fields):
        node = self.get(id)
        body = {**node["body"], **fields}
        self.sql("UPDATE nodes SET body=? WHERE id=?", (canonical(body), id))
        self.audit(actor, "update." + node["kind"], id, {**node, "body": body})
        return body

    def link(self, src, dst, reason):
        inserted = self.sql(
            "INSERT INTO edges VALUES (?,?,?) ON CONFLICT DO NOTHING",
            (src, dst, reason),
        )
        if inserted.rowcount:
            self.audit(
                "control",
                "lineage.link",
                digest([src, dst, reason]),
                [src, dst, reason],
            )

    def delete(self, id, actor, action):
        self.get(id)
        edges = list(
            self.sql(
                "SELECT src,dst,reason FROM edges WHERE src=? OR dst=? "
                "ORDER BY src,dst,reason",
                (id, id),
            )
        )
        for edge in edges:
            value = [edge["src"], edge["dst"], edge["reason"]]
            self.audit(actor, "lineage.unlink", digest(value), value)
        self.sql("DELETE FROM edges WHERE src=? OR dst=?", (id, id))
        self.sql("DELETE FROM nodes WHERE id=?", (id,))
        self.audit(actor, action, id, {})

    def audit(self, actor, action, subject, body):
        prev = self.sql(
            "SELECT seq,signature FROM journal ORDER BY seq DESC LIMIT 1"
        ).fetchone()
        seq, previous = (prev["seq"] + 1, prev["signature"]) if prev else (1, "")
        row = [seq, time.time(), actor, action, subject, digest(body)]
        sig = hmac.new(
            self.store.key, canonical([previous, *row]).encode(), "sha256"
        ).hexdigest()
        self.sql("INSERT INTO journal VALUES (?,?,?,?,?,?,?)", (*row, sig))

    def upgrade_journal(self):
        checkpoint = self.sql(
            "SELECT 1 FROM journal WHERE action=?", (JOURNAL_CHECKPOINT,)
        ).fetchone()
        if not checkpoint:
            self.verify_journal(allow_legacy=True)
            self.audit(
                "control",
                JOURNAL_CHECKPOINT,
                "schema",
                {"version": JOURNAL_VERSION},
            )
            for row in self.sql("SELECT * FROM nodes ORDER BY id"):
                self.audit(
                    "control", "integrity.node", row["id"], self.node_record(row)
                )
            edges = self.sql(
                "SELECT src,dst,reason FROM edges ORDER BY src,dst,reason"
            )
            for edge in edges:
                value = [edge["src"], edge["dst"], edge["reason"]]
                self.audit("control", "integrity.edge", digest(value), value)
        self.sql(
            "INSERT INTO schema_versions VALUES (?) ON CONFLICT DO NOTHING",
            (JOURNAL_VERSION,),
        )
        self.verify_journal()

    def verify_journal(self, *, allow_legacy=False):
        previous = ""
        expected_nodes = {}
        known_edges = set()
        complete_records = False
        for i, r in enumerate(self.sql("SELECT * FROM journal ORDER BY seq"), 1):
            row = [
                r[k] for k in ("seq", "stamp", "actor", "action", "subject", "digest")
            ]
            expected = hmac.new(
                self.store.key, canonical([previous, *row]).encode(), "sha256"
            ).hexdigest()
            require(
                r["seq"] == i and hmac.compare_digest(expected, r["signature"]),
                "Audit integrity failure",
            )
            previous = expected
            if r["action"] == JOURNAL_CHECKPOINT:
                require(
                    not complete_records
                    and r["subject"] == "schema"
                    and r["digest"] == digest({"version": JOURNAL_VERSION}),
                    "Audit integrity failure",
                )
                expected_nodes = {}
                known_edges = set()
                complete_records = True
            elif r["action"] == "integrity.node":
                require(
                    complete_records and r["subject"] not in expected_nodes,
                    "Audit integrity failure",
                )
                expected_nodes[r["subject"]] = r["digest"]
            elif r["action"] == "integrity.edge":
                require(
                    complete_records
                    and r["subject"] == r["digest"]
                    and r["subject"] not in known_edges,
                    "Audit integrity failure",
                )
                known_edges.add(r["subject"])
            elif r["action"].startswith(("create.", "update.")):
                expected_nodes[r["subject"]] = r["digest"]
            elif r["action"].startswith(("delete.", "expire.")):
                expected_nodes.pop(r["subject"], None)
            elif r["action"] == "lineage.link":
                require(
                    r["subject"] == r["digest"] and r["subject"] not in known_edges,
                    "Audit integrity failure",
                )
                known_edges.add(r["subject"])
            elif r["action"] == "lineage.unlink":
                require(
                    r["subject"] == r["digest"] and r["subject"] in known_edges,
                    "Audit integrity failure",
                )
                known_edges.remove(r["subject"])
        actual = {
            row["id"]: digest(
                self.node_record(row) if complete_records else json.loads(row["body"])
            )
            for row in self.sql("SELECT * FROM nodes")
        }
        require(
            expected_nodes == actual, "Stored record differs from its audit history"
        )
        actual_edges = {
            digest([edge["src"], edge["dst"], edge["reason"]])
            for edge in self.sql("SELECT src,dst,reason FROM edges")
        }
        require(
            actual_edges == known_edges
            if complete_records
            else actual_edges <= known_edges,
            "Stored lineage differs from its audit history",
        )
        versions = [
            row["version"]
            for row in self.sql("SELECT version FROM schema_versions ORDER BY version")
        ]
        require(
            versions == [1, JOURNAL_VERSION]
            if complete_records
            else allow_legacy and versions == [1],
            "Unsupported audit schema",
        )
        return previous

    def artifact(self, run, task, actor, name, content, access="org"):
        data = canonical(content).encode()
        checksum = hashlib.sha256(data).hexdigest()
        path = self.store.directory / checksum
        if not path.exists():
            tmp = self.store.directory / uid()
            with tmp.open("xb") as f:
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, path)
        return self.add(
            "evidence",
            {"name": name, "sha256": checksum, "bytes": len(data)},
            run=run,
            origin=actor,
            access=access,
            parent=task,
            reason="produced evidence",
        )

    def read_artifact(self, id):
        meta = self.get(id, "evidence")["body"]
        raw = (self.store.directory / meta["sha256"]).read_bytes()
        require(
            hashlib.sha256(raw).hexdigest() == meta["sha256"],
            "Artifact integrity failure",
        )
        return raw
