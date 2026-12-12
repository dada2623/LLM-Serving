"""Transactional bucket retention and predictor snapshot storage on the PVC."""

import json
import os
import sqlite3
import tempfile
from contextlib import closing
from dataclasses import asdict

from .contracts import TARGETS, Observation

BUCKET_CAPACITY = 500
STATE_VERSION = "xgboost-v1"


class SampleStore:
    def __init__(self, directory, legacy_path, capacity=BUCKET_CAPACITY):
        self.path = directory / "samples.sqlite3"
        self.capacity = capacity
        with closing(self.connect()) as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS migration (name TEXT PRIMARY KEY);
                CREATE TABLE IF NOT EXISTS sample (
                    sequence INTEGER PRIMARY KEY,
                    request_id TEXT NOT NULL,
                    model TEXT NOT NULL,
                    runtime TEXT NOT NULL,
                    route TEXT NOT NULL,
                    target TEXT NOT NULL,
                    queue INTEGER NOT NULL,
                    cache INTEGER NOT NULL,
                    prefix INTEGER NOT NULL,
                    observation TEXT NOT NULL,
                    UNIQUE (request_id, target)
                );
                CREATE INDEX IF NOT EXISTS sample_bucket
                ON sample (model, runtime, route, target, queue, cache, prefix, sequence);
                CREATE INDEX IF NOT EXISTS sample_training_order
                ON sample (model, runtime, route, target, sequence);
            """)
            self.migrate(conn, legacy_path)

    def connect(self):
        return sqlite3.connect(self.path, timeout=2)

    def migrate(self, conn, legacy_path):
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            if conn.execute("SELECT 1 FROM migration WHERE name = 'legacy-observations'").fetchone():
                return
            if legacy_path.is_file():
                with legacy_path.open() as stream:
                    rows = json.load(stream)
                if rows is not None:
                    if not isinstance(rows, list):
                        raise ValueError("legacy observations must be a JSON array")
                    for row in rows:
                        self.insert(conn, Observation.parse(row))
            conn.execute("INSERT INTO migration (name) VALUES ('legacy-observations')")

    def insert(self, conn, observation):
        if conn.execute("SELECT 1 FROM sample WHERE request_id = ? LIMIT 1", (observation.request_id,)).fetchone():
            return
        payload = json.dumps(asdict(observation), separators=(",", ":"), allow_nan=False)
        group = observation.features.group()
        for target in TARGETS:
            if observation.label(target) is None:
                continue
            bucket = (*group, target, *observation.features.bucket(target))
            conn.execute("""
                INSERT INTO sample (request_id, model, runtime, route, target, queue, cache, prefix, observation)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (observation.request_id, *bucket, payload))
            conn.execute("""
                DELETE FROM sample WHERE sequence IN (
                    SELECT sequence FROM sample
                    WHERE model = ? AND runtime = ? AND route = ? AND target = ?
                      AND queue = ? AND cache = ? AND prefix = ?
                    ORDER BY sequence DESC LIMIT -1 OFFSET ?
                )
            """, (*bucket, self.capacity))

    def observe(self, observation):
        with closing(self.connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            self.insert(conn, observation)

    def observations(self):
        with closing(self.connect()) as conn:
            # A single read statement keeps training and validation selections
            # together while new observations can still commit through WAL.
            for model, runtime, route, target, payload in conn.execute("""
                SELECT model, runtime, route, target, observation FROM sample
                ORDER BY model, runtime, route, target, sequence
            """):
                yield ((model, runtime, route), target), Observation.parse(json.loads(payload))

    def bucket_counts(self):
        counts = {target: {} for target in TARGETS}
        with closing(self.connect()) as conn:
            for target, queue, cache, prefix, count in conn.execute("""
                SELECT target, queue, cache, prefix, COUNT(*) FROM sample
                GROUP BY target, queue, cache, prefix
            """):
                counts[target][(queue, cache, prefix)] = count
        return counts


def atomic_json(path, payload):
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, prefix=f".{path.name}.", delete=False) as stream:
        temporary = stream.name
        try:
            json.dump(payload, stream, allow_nan=False, separators=(",", ":"))
            stream.flush()
            os.fsync(stream.fileno())
            stream.close()
            os.replace(temporary, path)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)
