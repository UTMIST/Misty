"""Boot each installed workflow with its sibling physically absent."""

import base64
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timedelta, timezone
import hashlib
import http.client
import json
import os
from pathlib import Path
import select
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from threading import Barrier
from unittest.mock import patch
from urllib.parse import urlsplit

from dashboard import CLIENT, load_access
from project import FEATURES, build, prune_snapshot
from store import RETENTION, connect, insert, iso, prune

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = Path("scripts/telemetry")


TRACE = "a" * 32
KEY = "test-secret"


def install_workflow(root, feature):
    files = [
        SCRIPTS / f
        for f in (
            "dashboard.py",
            "dashboard_ui.py",
            "project.py",
            "store.py",
            "source_store.py",
        )
    ]
    files.append(Path("packages/auth/platform_auth/telemetry_contract.json"))
    if feature == "recording":
        files.extend(
            SCRIPTS / f
            for f in (
                "recording_projection.py",
                "recording_view.py",
                "recording_coverage.py",
            )
        )
        files.extend(
            Path("discord-bot") / f
            for f in (
                "package.json",
                "scripts/recording-report.js",
                "src/meeting/recordingProjection.js",
                "src/meeting/stopTrace.js",
                "src/telemetry.js",
                "src/telemetryContract.json",
            )
        )
    else:
        files.extend(SCRIPTS / f for f in ("health_projection.py", "health.py"))
    for file in files:
        (root / file).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / file, root / file)


def seed_collector(raw):
    # The raw store contains both workflows, even when the host includes one.
    now = iso(datetime.now(timezone.utc) - timedelta(minutes=2))
    base = dict(
        trace_id=TRACE, span_id="b" * 16, ts=now, elapsed_ms=0, dropped_before=0
    )
    with closing(connect(raw, "local")) as db:
        insert(
            db,
            dict(
                base,
                schema="misty.recording.v1",
                event_name="record.pdf_requested",
            ),
            "discord-bot",
            "synthetic",
            now,
        )
        insert(
            db,
            dict(
                base,
                schema="misty.telemetry.v1",
                span_id="c" * 16,
                event_id="d" * 32,
                service="discord-bot",
                operation="answer",
                environment="local",
                traffic="synthetic",
                deployment="unknown",
                process_id="e" * 16,
                event_name="start",
                result="started",
            ),
            "discord-bot",
            "synthetic",
            now,
        )
        db.commit()


def get(url, path, auth=True):
    headers = (
        {"Authorization": "Basic " + base64.b64encode(f"test:{KEY}".encode()).decode()}
        if auth
        else {}
    )
    with closing(
        http.client.HTTPConnection(url.hostname, url.port, timeout=5)
    ) as client:
        client.request("GET", path, headers=headers)
        res = client.getresponse()
        return res.status, res.read().decode()


class DashboardHostTests(unittest.TestCase):
    def test_retention_keeps_resource_samples_at_and_after_the_cutoff(self):
        cutoff = datetime(2026, 11, 20, tzinfo=timezone.utc)
        now = cutoff + RETENTION
        times = [
            "2026-11-19T23:59:59.999999Z",
            iso(cutoff),
            "2026-11-20T00:00:00.000001Z",
        ]
        with tempfile.TemporaryDirectory() as folder:
            for table in ("railway_samples", "health_resources"):
                with self.subTest(table=table):
                    path = Path(folder) / table
                    if table == "railway_samples":
                        connection = connect(path, "local")
                    else:
                        connection = sqlite3.connect(path)
                        connection.executescript("""
                            create table meta(key text primary key, value text);
                            insert into meta values('environment','local'),('storage_kind','misty.telemetry.snapshot');
                        """)
                        connection.execute(
                            "insert into meta values('generated',?)", (iso(now),)
                        )
                    with closing(connection) as db:
                        db.execute(f"create table {table}(observed_at text)")
                        db.executemany(
                            f"insert into {table} values(?)", [(t,) for t in times]
                        )
                        db.commit()
                        if table == "railway_samples":
                            prune(db, now)
                        else:
                            prune_snapshot(path, "local", now)
                        self.assertCountEqual(
                            [
                                r[0]
                                for r in db.execute(f"select observed_at from {table}")
                            ],
                            times[1:],
                        )

    @unittest.skipUnless("health" in FEATURES, "health view is not installed")
    def test_fractional_retention_matches_build_and_both_pruners(self):
        cutoff = datetime(2026, 11, 20, microsecond=123456, tzinfo=timezone.utc)
        prefix = "2026-11-20T00:00:00."
        times = [
            prefix + fraction + "Z"
            for fraction in ("123", "123455", "123456", "123457")
        ]
        with tempfile.TemporaryDirectory() as folder:
            raw, snapshot = Path(folder) / "raw", Path(folder) / "snapshot"
            now = cutoff + RETENTION
            with closing(connect(raw, "local")) as db:
                db.execute(
                    "create table railway_samples(service,observed_at,cpu_cores,memory_bytes,deployed_at)"
                )
                db.executemany(
                    "insert into railway_samples values('gateway',?,1,1,null)",
                    [(t,) for t in times],
                )
                db.commit()
                for when in (now, now - timedelta(seconds=1)):
                    build(raw, snapshot, "local", when)
                    if when < now:
                        prune_snapshot(snapshot, "local", now)
                    with closing(sqlite3.connect(snapshot)) as view:
                        self.assertCountEqual(
                            [
                                t
                                for (t,) in view.execute(
                                    "select observed_at from health_resources"
                                )
                            ],
                            times[2:],
                        )
                prune(db, now)
                self.assertCountEqual(
                    [
                        t
                        for (t,) in db.execute(
                            "select observed_at from railway_samples"
                        )
                    ],
                    times[2:],
                )

    def test_offline_prune_expires_recording_cursor_and_clips_coverage_windows(self):
        cutoff = datetime(2026, 11, 20, tzinfo=timezone.utc)
        old, boundary, recent = [iso(cutoff + timedelta(seconds=s)) for s in (-1, 0, 1)]
        with tempfile.TemporaryDirectory() as folder:
            snapshot = Path(folder) / "snapshot"
            with closing(sqlite3.connect(snapshot)) as db:
                db.executescript("""
                    create table meta(key text primary key, value text);
                    insert into meta values('environment','local'),('storage_kind','misty.telemetry.snapshot');
                    create table recording_cursor(event_id text, ts text);
                    create table recording_classes(source_id text, first_seen text, last_seen text);
                    create table recording_windows(source_id text, start text, end text);
                    create table health_source_windows(source_id text, start text, end text);
                """)
                db.execute("insert into meta values('generated',?)", (recent,))
                db.execute("insert into recording_cursor values('expired', ?)", (old,))
                fixtures = [
                    ("expired", old, old),
                    ("edge", old, boundary),
                    ("current", recent, recent),
                ]
                for table in (
                    "recording_classes",
                    "recording_windows",
                    "health_source_windows",
                ):
                    db.executemany(f"insert into {table} values(?,?,?)", fixtures)
                db.commit()
                for expected_cursor in ([], [("keep", boundary)]):
                    if expected_cursor:
                        db.executemany(
                            "insert into recording_cursor values(?,?)", expected_cursor
                        )
                        db.commit()
                    prune_snapshot(snapshot, "local", cutoff + RETENTION)
                    self.assertEqual(
                        db.execute("select * from recording_cursor").fetchall(),
                        expected_cursor,
                    )
                    for table in (
                        "recording_classes",
                        "recording_windows",
                        "health_source_windows",
                    ):
                        with self.subTest(table=table):
                            self.assertEqual(
                                db.execute(
                                    f"select * from {table} order by source_id"
                                ).fetchall(),
                                [
                                    ("current", recent, recent),
                                    ("edge", boundary, boundary),
                                ],
                            )
                    self.assertEqual(
                        db.execute(
                            "select value from meta where key='generated'"
                        ).fetchone(),
                        (recent,),
                    )

    def test_collector_commands_reject_snapshot_foreign_and_wrong_environment_stores(
        self,
    ):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            raw, snapshot, foreign = (
                root / name for name in ("raw", "snapshot", "foreign")
            )
            seed_collector(raw)
            build(raw, snapshot, "local")
            foreign.touch(mode=0o600)
            with closing(sqlite3.connect(foreign)) as db:
                db.execute("create table unrelated(value text)")
            # A valid older collector can require DDL on open. A wrong environment
            # must be refused before any of that upgrade is committed.
            with closing(sqlite3.connect(raw)) as db:
                db.execute("drop index event_time")
            for path, env in (
                (snapshot, "local"),
                (foreign, "local"),
                (raw, "production"),
            ):
                before = path.read_bytes()
                export = root / "empty.jsonl"
                export.touch()
                source = ["--service", "discord-bot", "--traffic", "synthetic"]
                for command, options in (
                    ("status", []),
                    ("summary", []),
                    ("prune", []),
                    ("import", [*source, "--input", export]),
                    (
                        "railway",
                        [
                            *source,
                            "--environment-id",
                            "00000000-0000-4000-8000-000000000001",
                            "--service-id",
                            "00000000-0000-4000-8000-000000000002",
                        ],
                    ),
                ):
                    with self.subTest(command=command, target=path.name):
                        result = subprocess.run(
                            [
                                sys.executable,
                                ROOT / SCRIPTS / "collect.py",
                                command,
                                "--db",
                                path,
                                "--environment",
                                env,
                                *options,
                            ],
                            env={**os.environ, "RAILWAY_VIEWER_TOKEN": ""},
                            capture_output=True,
                        )
                        self.assertNotEqual(result.returncode, 0)
                        self.assertIn(b"StoreMismatch", result.stderr)
                        self.assertEqual(path.read_bytes(), before)
            with closing(connect(raw, "local")) as db:
                self.assertIsNotNone(
                    db.execute(
                        "select 1 from sqlite_master where name='event_time'"
                    ).fetchone()
                )
                self.assertEqual(
                    db.execute("select count(*) from events").fetchone()[0], 2
                )

    @unittest.skipUnless("health" in FEATURES, "health view is not installed")
    def test_rejected_snapshot_import_can_be_retried_and_projected_from_collector(self):
        with tempfile.TemporaryDirectory() as folder:
            raw, snapshot, export = (
                Path(folder) / name
                for name in ("collector", "snapshot", "export.jsonl")
            )
            seed_collector(raw)
            build(raw, snapshot, "local")
            with closing(sqlite3.connect(raw)) as db:
                receipt = json.loads(
                    db.execute(
                        "select payload from events where operation='answer'"
                    ).fetchone()[0]
                )
            receipt.update(event_id="f" * 32, span_id="f" * 16)
            export.write_text(
                json.dumps({"timestamp": receipt["ts"], "message": json.dumps(receipt)})
                + "\n"
            )
            command = [
                sys.executable,
                ROOT / SCRIPTS / "collect.py",
                "import",
                "--environment",
                "local",
                "--service",
                "discord-bot",
                "--traffic",
                "synthetic",
                "--input",
                export,
                "--db",
            ]
            before = snapshot.read_bytes()
            refused = subprocess.run([*command, snapshot], capture_output=True)
            self.assertNotEqual(refused.returncode, 0)
            self.assertEqual(snapshot.read_bytes(), before)

            accepted = subprocess.run([*command, raw], capture_output=True, check=True)
            self.assertEqual(json.loads(accepted.stdout)["added"], 1)
            build(raw, snapshot, "local")
            with closing(sqlite3.connect(snapshot)) as view:
                self.assertEqual(
                    view.execute(
                        "select count(*) from health_runs where operation='answer'"
                    ).fetchone()[0],
                    2,
                )

    def test_snapshot_operations_preserve_a_mixed_database_from_an_older_collector(
        self,
    ):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            raw, mixed = root / "raw", root / "mixed"
            seed_collector(raw)
            seed_collector(mixed)
            with closing(sqlite3.connect(mixed)) as db, db:
                db.execute(
                    "insert into meta values('generated',?)",
                    (iso(datetime.now(timezone.utc)),),
                )
            output = root / "output"
            before = mixed.read_bytes()
            for operation in (
                lambda: build(raw, mixed, "local"),
                lambda: prune_snapshot(mixed, "local"),
                lambda: build(mixed, output, "local"),
            ):
                with self.assertRaises(ValueError):
                    operation()
                self.assertEqual(mixed.read_bytes(), before)
                self.assertFalse(output.exists())

    def test_generic_metadata_does_not_identify_a_snapshot_and_legacy_snapshots_still_rebuild(
        self,
    ):
        with tempfile.TemporaryDirectory() as folder:
            raw, target = (Path(folder) / name for name in ("raw", "target"))
            seed_collector(raw)
            with closing(sqlite3.connect(target)) as db, db:
                db.executescript("""
                    create table meta(key text primary key,value text);
                    insert into meta values('environment','local'),('generated','2026-11-20T12:00:00.000Z');
                    create table inventory(item text);
                    insert into inventory values('only copy');
                """)
            before = target.read_bytes()
            for operation in (
                lambda: prune_snapshot(target, "local"),
                lambda: build(raw, target, "local"),
            ):
                with self.subTest(operation=operation), self.assertRaises(ValueError):
                    operation()
                self.assertEqual(target.read_bytes(), before)
            legacy = Path(folder) / "legacy"
            build(raw, legacy, "local")
            with closing(sqlite3.connect(legacy)) as db, db:
                db.execute("delete from meta where key='storage_kind'")
            prune_snapshot(legacy, "local")
            build(raw, legacy, "local")
            with closing(sqlite3.connect(legacy)) as db:
                self.assertEqual(
                    db.execute(
                        "select value from meta where key='storage_kind'"
                    ).fetchone(),
                    ("misty.telemetry.snapshot",),
                )

    @unittest.skipUnless("health" in FEATURES, "health view is not installed")
    def test_first_build_preserves_collector_created_while_projecting(self):
        import health_projection

        with tempfile.TemporaryDirectory() as folder:
            source, destination = (
                Path(folder) / name for name in ("source", "destination")
            )
            seed_collector(source)
            materialize = health_projection.materialize

            def concurrent_open(*args, **kwargs):
                self.assertFalse(destination.exists())
                seed_collector(destination)
                materialize(*args, **kwargs)

            with patch.object(
                health_projection, "materialize", side_effect=concurrent_open
            ):
                with self.assertRaises(FileExistsError):
                    build(source, destination, "local")
            with closing(connect(destination, "local", existing=True)) as db:
                self.assertEqual(
                    db.execute("select count(*) from events").fetchone(), (2,)
                )
            self.assertEqual(list(Path(folder).glob(".telemetry-snapshot-*")), [])

    def test_snapshot_setup_failures_release_backup_and_allow_retry(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            source, destination = root / "source", root / "snapshot"
            seed_collector(source)
            build(source, destination, "local")
            original = destination.read_bytes()
            real_connect = sqlite3.connect
            for failure in ("create", "open"):
                with self.subTest(failure=failure):
                    backups = []

                    def open_db(path, *args, **kwargs):
                        if Path(path).name.startswith(".telemetry-snapshot-"):
                            raise sqlite3.OperationalError("cannot open snapshot")
                        db = real_connect(path, *args, **kwargs)
                        if path == "":
                            backups.append(db)
                        return db

                    with patch("project.sqlite3.connect", side_effect=open_db):
                        if failure == "create":
                            with (
                                patch("project.tempfile.mkstemp", side_effect=OSError),
                                self.assertRaises(OSError),
                            ):
                                build(source, destination, "local")
                        else:
                            with self.assertRaisesRegex(
                                sqlite3.OperationalError, "cannot open"
                            ):
                                build(source, destination, "local")
                    self.assertEqual(destination.read_bytes(), original)
                    self.assertEqual(list(root.glob(".telemetry-snapshot-*")), [])
                    self.assertEqual(len(backups), 1)
                    with self.assertRaises(sqlite3.ProgrammingError):
                        backups[0].execute("select 1")
            build(source, destination, "local")

    def test_failed_upgrade_rolls_back_schema_and_preserves_events_for_retry(self):
        with tempfile.TemporaryDirectory() as folder:
            raw = Path(folder) / "raw"
            seed_collector(raw)
            with closing(sqlite3.connect(raw)) as db:
                db.execute("drop index event_time")
            before = raw.read_bytes()

            def fail(db):
                db.execute("create table interrupted_upgrade(dummy int)")
                raise sqlite3.OperationalError("interrupted")

            with patch("store.configure_sources", side_effect=fail):
                with self.assertRaisesRegex(sqlite3.OperationalError, "interrupted"):
                    connect(raw, "local")
            self.assertEqual(raw.read_bytes(), before)
            with closing(connect(raw, "local")) as db:
                self.assertEqual(
                    db.execute("select count(*) from events").fetchone()[0], 2
                )
                self.assertIsNotNone(
                    db.execute(
                        "select 1 from sqlite_master where name='event_time'"
                    ).fetchone()
                )

    def test_simultaneous_first_opens_bind_exactly_one_environment(self):
        for environments in (("local", "local"), ("local", "staging")):
            with (
                self.subTest(environments=environments),
                tempfile.TemporaryDirectory() as folder,
            ):
                raw = Path(folder) / "raw"
                ready = Barrier(2)

                def open_store(env):
                    ready.wait(timeout=5)
                    try:
                        with closing(connect(raw, env)) as db:
                            return db.execute(
                                "select value from meta where key='environment'"
                            ).fetchone()[0]
                    except ValueError:
                        return None

                with ThreadPoolExecutor(max_workers=2) as pool:
                    results = list(pool.map(open_store, environments))
                with closing(sqlite3.connect(raw)) as db:
                    bound = db.execute(
                        "select value from meta where key='environment'"
                    ).fetchone()[0]
                    self.assertIn(bound, environments)
                    self.assertEqual(
                        results, [env if env == bound else None for env in environments]
                    )
                    self.assertEqual(
                        db.execute("pragma integrity_check").fetchone(), ("ok",)
                    )

    def test_access_rejects_public_file_link_and_fifo(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            access = root / "access.json"
            access.write_text(
                json.dumps(
                    [
                        dict(
                            user="ops",
                            environment="local",
                            role="lead",
                            sha256="f" * 64,
                        )
                    ]
                )
            )
            access.chmod(0o640)
            with self.assertRaises(ValueError):
                load_access(access)
            access.chmod(0o600)
            self.assertIn(("local", "ops"), load_access(access))
            link = root / "link"
            link.symlink_to(access)
            with self.assertRaises(OSError):
                load_access(link)
            fifo = root / "fifo"
            os.mkfifo(fifo, 0o600)
            with self.assertRaises(ValueError):
                load_access(fifo)

    @unittest.skipUnless(
        shutil.which("node"), "Node is required to execute dashboard JavaScript"
    )
    def test_dashboard_client_refreshes_only_live_pages(self):
        harness = """
            const assert = require('node:assert/strict');
            const vm = require('node:vm');
            const client = require('node:fs').readFileSync(0, 'utf8');
            for (const [search, live] of [['?end=2026-11-20T12:00:00Z',false],['?end=',true],['?hours=6',true]]) {
                const timers = [];
                let reloads = 0;
                vm.runInNewContext(client, {
                    document: {
                        querySelector: () => null,
                        addEventListener: () => {},
                    },
                    location: {search, reload: () => reloads++},
                    URLSearchParams,
                    setTimeout: (callback, delay) => timers.push([callback, delay]),
                });
                assert.equal(timers.length, Number(live));
                for (const [callback, delay] of timers) {
                    assert.equal(delay, 60000);
                    callback();
                }
                assert.equal(reloads, Number(live));
            }
        """
        subprocess.run(["node", "-e", harness], input=CLIENT, check=True, timeout=10)

    def exercise(self, feature):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            install_workflow(root, feature)
            raw = root / "raw.sqlite"
            snap = root / "snap.sqlite"
            seed_collector(raw)
            env = {**os.environ, "PYTHONPATH": "", "PYTHONNOUSERSITE": "1"}
            cli = [
                sys.executable,
                str(root / SCRIPTS / "project.py"),
                "--environment",
                "local",
                "--snapshot",
                str(snap),
            ]
            subprocess.run([*cli, "--db", str(raw)], env=env, check=True, timeout=10)
            subprocess.run([*cli, "--prune"], env=env, check=True, timeout=10)
            table = "attempts" if feature == "recording" else "health_runs"
            with closing(sqlite3.connect(snap)) as db:
                tables = {
                    r[0]
                    for r in db.execute(
                        "select name from sqlite_master where type='table'"
                    )
                }
                self.assertNotIn(
                    "health_runs" if feature == "recording" else "attempts", tables
                )
                self.assertEqual(
                    db.execute(f"select count(*) from {table}").fetchone()[0], 1
                )
            access = root / "grants.json"
            access.touch(mode=0o600)
            access.write_text(
                json.dumps(
                    [
                        dict(
                            user="test",
                            environment="local",
                            role="lead",
                            sha256=hashlib.sha256(KEY.encode()).hexdigest(),
                        )
                    ]
                )
            )
            server = subprocess.Popen(
                [
                    sys.executable,
                    str(root / SCRIPTS / "dashboard.py"),
                    "--environment",
                    "local",
                    "--db",
                    str(raw),
                    "--snapshot",
                    str(snap),
                    "--access",
                    str(access),
                    "--port",
                    "0",
                ],
                env=env,
                stdout=subprocess.PIPE,
                text=True,
            )
            try:
                self.assertTrue(
                    select.select([server.stdout], [], [], 10)[0],
                    "dashboard startup timeout",
                )
                url = urlsplit(
                    server.stdout.readline().strip().removeprefix("Listening on ")
                )
                self.assertEqual(url.hostname, "127.0.0.1")

                self.assertEqual(get(url, "/", False)[0], 401)
                status, body = get(url, "/")
                self.assertEqual(status, 200)
                heading = (
                    "Recording outcomes"
                    if feature == "recording"
                    else "Workflow health"
                )
                self.assertIn(heading, body)
                for query in (
                    "traffic=&traffic=member",
                    "hours=1&hours=",
                    "unexpected=",
                ):
                    with self.subTest(query=query):
                        self.assertEqual(get(url, "/?" + query)[0], 400)
                for query in ("", "?end="):
                    status, live = get(url, "/" + query)
                    self.assertEqual(status, 200)
                    self.assertIn('name="end" value="" placeholder="', live)
                end = iso(datetime.now(timezone.utc))
                status, historical = get(url, "/?end=" + end)
                self.assertEqual(status, 200)
                self.assertIn(f'name="end" value="{end}"', historical)
                saved = snap.with_suffix(".saved")
                snap.rename(saved)
                shutil.copyfile(raw, snap)
                self.assertEqual(get(url, "/")[0], 503)
                saved.replace(snap)
                self.assertEqual(get(url, "/")[0], 200)
                absent_route = (
                    "/local/health" if feature == "recording" else "/local/overview"
                )
                self.assertNotIn(absent_route, body)
                self.assertEqual(get(url, absent_route)[0], 404)
                self.assertEqual(get(url, "/production/health")[0], 403)
                self.assertEqual(get(url, "/local/attempt/" + TRACE)[0], 403)
                with closing(sqlite3.connect(snap)) as db, db:
                    db.execute("delete from meta where key='generated'")
                status, outage = get(url, "/")
                self.assertEqual(status, 503)
                self.assertIn("Measurements unavailable", outage)
            finally:
                server.terminate()
                try:
                    server.wait(timeout=5)
                finally:
                    server.kill()
                    server.wait()
                    server.stdout.close()

    @unittest.skipUnless("recording" in FEATURES, "recording view is not installed")
    def test_recording_only(self):
        self.exercise("recording")

    @unittest.skipUnless("health" in FEATURES, "health view is not installed")
    def test_health_only(self):
        self.exercise("health")
