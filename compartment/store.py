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

NODE_FIELDS = ("id", "kind", "run", "access", "origin", "created", "body")
JOURNAL_V2 = "state.v2"
JOURNAL_NODE = "state.node"
JOURNAL_EDGE = "state.edge"
LEGACY_LIMITATION = (
    "The legacy journal authenticated node bodies and surviving lineage only; "
    "this baseline does not prove earlier metadata or deleted lineage."
)
LEGACY_ADOPTION_REQUIRED = (
    "Legacy audit journal requires explicit adoption after reconciliation; set "
    "COMPARTMENT_ADOPT_LEGACY_AUDIT=1 for one startup or restore a signed backup"
)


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

    def initialize(self, *, adopt_legacy=False):
        with self.transaction(migrate=True) as tx:
            for statement in DDL:
                tx.sql(statement)
            tx.sql("INSERT INTO control_gate VALUES (1) ON CONFLICT DO NOTHING")
            tx.sql("INSERT INTO schema_versions VALUES (1) ON CONFLICT DO NOTHING")
            version = tx.journal_version()
            if version == 1:
                require(adopt_legacy, LEGACY_ADOPTION_REQUIRED)
                tx.adopt_legacy("operator-live", "explicit startup opt-in")
            else:
                tx.verify_journal()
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
        row = dict(row)
        if isinstance(row["body"], str):
            row["body"] = json.loads(row["body"])
        return {field: row[field] for field in NODE_FIELDS}

    @staticmethod
    def edge_record(row):
        return [row[field] for field in ("src", "dst", "reason")]

    def table_exists(self, name):
        if self.store.pg:
            return (
                self.sql("SELECT to_regclass(?) AS name", (name,)).fetchone()["name"]
                is not None
            )
        return bool(
            self.sql(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
            ).fetchone()
        )

    def get(self, id, kind=None):
        row = self.sql("SELECT * FROM nodes WHERE id=?", (id,)).fetchone()
        require(
            row and (kind is None or row["kind"] == kind), "Record unavailable", 404
        )
        return self.decode(row)

    def _locked_node(self, id):
        suffix = " FOR UPDATE" if self.store.pg else ""
        row = self.sql("SELECT * FROM nodes WHERE id=?" + suffix, (id,)).fetchone()
        require(row, "Record unavailable", 404)
        return row

    def all(self, kind=None, run=None):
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
        self._require_current_journal()
        id = id or uid()
        created = time.time()
        record = {
            "id": id,
            "kind": kind,
            "run": run,
            "access": access,
            "origin": origin,
            "created": created,
            "body": body,
        }
        self.sql(
            "INSERT INTO nodes VALUES (?,?,?,?,?,?,?)",
            (id, kind, run, access, origin, created, canonical(body)),
        )
        self._append_audit(origin, "create." + kind, id, record)
        if parent:
            self.link(parent, id, reason)
        self.audit(origin, "create." + kind, id, record)
        return id

    def change(self, id, actor, **fields):
        row = self._locked_node(id)
        self.verify_journal()
        node = self.decode(row)
        body = {**node["body"], **fields}
        self.sql("UPDATE nodes SET body=? WHERE id=?", (canonical(body), id))
        node["body"] = body
        self._append_audit(
            actor, "update." + node["kind"], id, self.node_record(node)
        )
        self.audit(actor, "update." + node["kind"], id, self.node_record(node))
        return body

    def link(self, src, dst, reason):
        self._require_current_journal()
        inserted = self.sql(
            "INSERT INTO edges VALUES (?,?,?) ON CONFLICT DO NOTHING",
            (src, dst, reason),
        )
        if inserted.rowcount:
            self._append_audit(
                "control",
                "lineage.link",
                digest([src, dst, reason]),
                [src, dst, reason],
            )

    def delete(self, id, actor, action):
        require(action in ("delete.memory", "expire.memory"), "Invalid delete action")
        self._locked_node(id)
        suffix = " FOR UPDATE" if self.store.pg else ""
        edges = list(
            self.sql(
                "SELECT src,dst,reason FROM edges WHERE src=? OR dst=? "
                "ORDER BY src,dst,reason" + suffix,
                (id, id),
            )
        )
        self.verify_journal()
        self.get(id)
        edges = list(
            self.sql(
                "SELECT src,dst,reason FROM edges WHERE src=? OR dst=? "
                "ORDER BY src,dst,reason",
                (id, id),
            )
        )
        self.sql("DELETE FROM edges WHERE src=? OR dst=?", (id, id))
        self.sql("DELETE FROM nodes WHERE id=?", (id,))
        for edge in edges:
            record = self.edge_record(edge)
            self._append_audit(actor, "lineage.unlink", digest(record), record)
        self._append_audit(actor, action, id, {})
            self.audit(actor, "lineage.unlink", digest(record), record)
        self.audit(actor, action, id, {})

    def _append_audit(self, actor, action, subject, body):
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
        if self.sql(
            "SELECT 1 FROM journal WHERE action=? LIMIT 1", (JOURNAL_V2,)
        ).fetchone():
            self.verify_journal()
            return
        if not self.sql("SELECT 1 FROM journal LIMIT 1").fetchone():
            require(
                not self.sql("SELECT 1 FROM nodes LIMIT 1").fetchone()
                and not self.sql("SELECT 1 FROM edges LIMIT 1").fetchone(),
                "Audit journal missing",
            )
            self._start_journal(self._baseline("new-store"))

    def adopt_legacy(self, source, reference):
        require(source in ("operator-live", "signed-snapshot"), "Invalid baseline")
        version = self.journal_version()
        if version == 2:
            return self.verify_journal()
        require(version == 1, "Legacy audit journal unavailable")
        legacy_head = self.verify_legacy_journal()
        self._start_journal(self._baseline(source, reference, legacy_head))
            return
        self.verify_journal(allow_legacy=True)
        self._append_audit("control", JOURNAL_V2, "store", {"version": 2})
        for row in self.sql("SELECT * FROM nodes ORDER BY id"):
            self._append_audit(
                "control", JOURNAL_NODE, row["id"], self.node_record(row)
            )
        for row in self.sql("SELECT src,dst,reason FROM edges ORDER BY src,dst,reason"):
            record = self.edge_record(row)
            self._append_audit("control", JOURNAL_EDGE, digest(record), record)
        return self.verify_journal()

    def audit(self, actor, action, subject, body):
        self._require_current_journal()
        self._append_audit(actor, action, subject, body)

    def _verify_journal(self, *, allow_legacy=False):
        previous = ""
        expected_nodes = {}
        known_edges = set()
        journal_v2 = False
        for i, r in enumerate(self.sql("SELECT * FROM journal ORDER BY seq"), 1):
            prior = previous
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
            if r["action"] == JOURNAL_V2:
                try:
                    baseline = json.loads(r["subject"])
                except (TypeError, ValueError):
                    baseline = None
                valid_baseline = (
                    baseline == self._baseline("new-store") and not prior
                ) or (
                    isinstance(baseline, dict)
                    and baseline.get("source")
                    in ("operator-live", "signed-snapshot")
                    and baseline.get("version") == 2
                    and baseline.get("limitation") == LEGACY_LIMITATION
                    and isinstance(baseline.get("legacy_head"), str)
                    and bool(baseline["legacy_head"])
                    and hmac.compare_digest(baseline["legacy_head"], prior)
                    and isinstance(baseline.get("reference"), str)
                    and bool(baseline["reference"])
                    and set(baseline)
                    == {"source", "version", "legacy_head", "limitation", "reference"}
                )
                require(
                    not journal_v2
                    and valid_baseline
                    and hmac.compare_digest(r["digest"], digest(baseline)),
                require(
                    not journal_v2
                    and r["subject"] == "store"
                    and hmac.compare_digest(r["digest"], digest({"version": 2})),
                    "Audit format failure",
                )
                journal_v2 = True
                expected_nodes.clear()
                known_edges.clear()
            elif r["action"] == JOURNAL_NODE:
                require(journal_v2, "Audit format failure")
                expected_nodes[r["subject"]] = r["digest"]
            elif r["action"] == JOURNAL_EDGE:
                require(
                    journal_v2 and hmac.compare_digest(r["subject"], r["digest"]),
                    "Audit format failure",
                )
                known_edges.add(r["subject"])
            elif r["action"].startswith(("create.", "update.")):
                expected_nodes[r["subject"]] = r["digest"]
            elif r["action"] in ("delete.memory", "expire.memory"):
                expected_nodes.pop(r["subject"], None)
            elif r["action"] == "lineage.link":
                require(
                    not journal_v2
                    or hmac.compare_digest(r["subject"], r["digest"]),
                    "Audit format failure",
                )
                known_edges.add(r["subject"])
            elif r["action"] == "lineage.unlink":
                require(
                    journal_v2
                    and hmac.compare_digest(r["subject"], r["digest"])
                    and r["subject"] in known_edges,
                    "Audit format failure",
                )
                known_edges.remove(r["subject"])
            elif r["action"].startswith("state."):
                require(False, "Audit format failure")
        require(journal_v2 or allow_legacy, "Audit journal upgrade required")
        actual = {
            row["id"]: digest(
                self.node_record(row) if journal_v2 else json.loads(row["body"])
            )
            for row in self.sql("SELECT * FROM nodes")
        }
        require(
            expected_nodes == actual, "Stored record differs from its audit history"
        )
        actual_edges = {
            digest(self.edge_record(row))
            for row in self.sql("SELECT src,dst,reason FROM edges")
        }
        if not previous:
            require(not actual and not actual_edges, "Audit journal missing")
            return "", 0
        require(journal_v2 or allow_legacy, LEGACY_ADOPTION_REQUIRED)
        require(
            known_edges == actual_edges
            if journal_v2
            else actual_edges <= known_edges,
            "Stored lineage differs from its audit history",
        )
        return previous, 2 if journal_v2 else 1

    def verify_journal(self):
        return self._verify_journal()[0]

    def verify_legacy_journal(self):
        head, version = self._verify_journal(allow_legacy=True)
        require(version == 1, "Legacy audit journal unavailable")
        return head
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
