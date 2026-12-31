import contextlib
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
import t3_switch as t


class SwitchTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        data = self.root / "userdata"
        state = self.root / "state"
        chrome = self.root / "chrome"
        for p in (state, data, chrome):
            p.mkdir()
        self.enterContext(
            patch.multiple(
                t,
                STATE=state,
                HOME=self.root,
                CHROME=chrome,
                DATA=data,
                DB=data / "statev2.sqlite",
                CURRENT=state / "current.app",
                RUNTIME=data / "runtime",
                OWNER=data / "owner",
            )
        )
        self.enterContext(patch.object(t, "processes", return_value={}))
        self.enterContext(
            patch.object(
                t, "run", side_effect=AssertionError("Unexpected external action")
            )
        )
        self.enterContext(patch.object(t, "migrations", return_value=[[1, "first"]]))
        self.enterContext(
            patch.object(
                t.subprocess, "run", side_effect=AssertionError("Unexpected launch")
            )
        )
        self.enterContext(patch.dict(os.environ, {}, clear=True))
        (self.root / "dotfiles").mkdir()
        for name in t.LINKS:
            p = self.root / "dotfiles" / name
            p.write_text("{}")
            (data / name).symlink_to(p)
        self.db = self.enterContext(contextlib.closing(sqlite3.connect(t.DB)))
        self.db.executescript("""PRAGMA journal_mode=WAL;
        CREATE TABLE effect_sql_migrations(migration_id,name);
        INSERT INTO effect_sql_migrations VALUES(1,'first');
        CREATE TABLE orchestration_v2_projection_runs(status,payload_json DEFAULT '{}');
        CREATE TABLE orchestration_v2_projection_runtime_requests(status);
        CREATE TABLE messages(body);
        INSERT INTO messages VALUES('uncheckpointed');""")

    def test_wal_and_links(self):
        self.assertTrue(Path(str(t.DB) + "-wal").is_file())
        t.backup("sample")
        dest = next(t.STATE.glob("backup-*"))
        self.assertTrue((dest / "verified.json").exists())
        with t.readonly(dest / "userdata" / t.DB.name) as db:
            self.assertEqual(
                db.execute("select body from messages").fetchone(), ("uncheckpointed",)
            )
        for name in t.LINKS:
            self.assertTrue((dest / "userdata" / name).is_symlink())
            self.assertEqual((dest / "resolved" / name).read_text(), "{}")
        self.assertFalse(list(dest.rglob("*-wal")))

    def test_manifest(self):
        for wrong in ([], [[1, "other"]], [[1, "first"], [2, "later"]]):
            with self.assertRaises(ValueError):
                t.check_db(t.DB, wrong, False)

    def test_busy(self):
        for table, status in [
            ("runs", "running"),
            ("runs", "queued"),
            ("runtime_requests", "pending"),
        ]:
            self.db.execute(
                f"INSERT INTO orchestration_v2_projection_{table}(status) VALUES(?)", (status,)
            )
            self.db.commit()
            with self.assertRaises(t.Busy):
                t.check_db(t.DB, t.migrations(), True)
            self.db.execute(f"DELETE FROM orchestration_v2_projection_{table}")
            self.db.commit()

    def test_held_queue_is_idle(self):
        self.db.execute(
            "INSERT INTO orchestration_v2_projection_runs VALUES('queued','{\"queueHeld\":true}')"
        )
        self.db.commit()
        self.assertEqual(t.check_db(t.DB, t.migrations(), True), (0, 0))

    def test_ambiguous(self):
        t.RUNTIME.write_text("{}")
        with self.assertRaises(t.Busy):
            t.owner()

    def test_selection(self):
        self.assertEqual(t.selected(), t.OFFICIAL)
        t.atomic_link(t.LOCAL)
        self.assertEqual(t.selected(), t.LOCAL)
        t.atomic_link(self.root)
        with self.assertRaises(ValueError):
            t.selected()

    def test_no_validation(self):
        with self.assertRaises(ValueError):
            t.switch(t.LOCAL, False)
        self.assertEqual(t.selected(), t.OFFICIAL)

    def prepare(self):
        (t.STATE / "pair.json").write_text("{}")
        self.enterContext(patch.object(t, "validated_pair", return_value="pair"))
        self.enterContext(patch.object(t, "check_profile"))
        self.enterContext(patch.object(t, "backup"))
        self.enterContext(patch.object(t, "warn_keychain"))

    def test_dry_run(self):
        self.prepare()
        t.switch(t.LOCAL, True)
        t.backup.assert_not_called()
        self.assertFalse(t.CURRENT.is_symlink())

    def test_race(self):
        self.prepare()
        self.enterContext(
            patch.object(t, "owner", side_effect=[(t.OFFICIAL, 1), (t.OFFICIAL, 2)])
        )
        with self.assertRaises(ValueError):
            t.switch(t.LOCAL, False)

    def test_wrong_app(self):
        self.prepare()
        self.enterContext(patch.object(t.subprocess, "run"))
        self.enterContext(
            patch.object(t, "owner", side_effect=[None, None, None, (t.OFFICIAL, 1)])
        )
        with self.assertRaises(t.LaunchError):
            t.switch(t.LOCAL, False)
        self.assertFalse(t.CURRENT.is_symlink())

    def test_switch(self):
        self.prepare()
        self.enterContext(patch.object(t.subprocess, "run"))
        shim = self.root / ".t3/bin/t3"
        shim.parent.mkdir(parents=True)
        for target in (t.LOCAL, t.OFFICIAL):
            shim.write_text(str(t.executable(target)))
            with patch.object(t, "owner", side_effect=[None, None, None, (target, 1)]):
                t.switch(target, False)
            self.assertEqual(t.selected(), target)

    def test_veto(self):
        self.prepare()
        self.enterContext(patch.object(t, "owner", return_value=(t.OFFICIAL, 123)))
        with patch.object(t, "run", return_value="false") as quit_app:
            with self.assertRaises(t.Busy):
                t.switch(t.LOCAL, False)
            quit_app.assert_called_once()
        self.assertFalse(t.CURRENT.is_symlink())

    def test_native_worker(self):
        path = str(t.executable(t.OFFICIAL))
        proc = (os.getuid(), 42, "start", path)
        cmd = (
            path
            + ' --input-type=module -e const baseUrl = "file:///Applications/T3%20Code%20(Beta).app/Contents/Resources/app.asar/apps/server/dist/native-Ab_c-D.mjs";'
        )
        with patch.object(t, "run", return_value=cmd):
            self.assertTrue(t.backend_worker(43, proc, 42, path))
            self.assertFalse(t.backend_worker(43, proc, 1, path))
        with patch.object(t, "run", return_value=path + " bin.mjs"):
            self.assertFalse(t.backend_worker(43, proc, 42, path))

    def test_cursor_sdk_worker_requires_exact_command_and_owner(self):
        for app in (t.LOCAL, t.OFFICIAL):
            path = str(t.executable(app))
            proc = (os.getuid(), 42, "start", path)
            entry = app / "Contents/Resources/app.asar/apps/server/dist/bin.mjs"
            cmd = f"{path} {entry} __cursor-sdk-worker"
            with patch.object(t, "run", return_value=cmd):
                self.assertTrue(t.backend_worker(43, proc, 42, path))
                self.assertFalse(t.backend_worker(43, proc, 1, path))
                self.assertFalse(
                    t.backend_worker(43, (os.getuid() + 1, 42, "start", path), 42, path)
                )
                self.assertFalse(t.backend_worker(43, proc, 42, path + " other"))
            for other in (
                cmd + " --extra",
                cmd.replace(str(entry), "/tmp/bin.mjs"),
                f"{path} {entry} status",
            ):
                with patch.object(t, "run", return_value=other):
                    self.assertFalse(t.backend_worker(43, proc, 42, path))

    def test_keychain_warning(self):
        with (
            patch.object(t.sys.stdin, "isatty", return_value=True),
            patch("builtins.input", side_effect=["n", "yes"]) as prompt,
        ):
            with self.assertRaises(t.Busy):
                t.warn_keychain()
            t.warn_keychain()
            t.warn_keychain()
            self.assertEqual(prompt.call_count, 2)

    def test_rebuild_while_official_runs(self):
        t.processes.return_value = {
            1: (os.getuid(), 0, "start", str(t.executable(t.OFFICIAL)))
        }
        t.local_idle()
        t.processes.return_value[2] = (
            os.getuid(),
            1,
            "start",
            str(t.executable(t.LOCAL)),
        )
        with self.assertRaises(t.Busy):
            t.local_idle()

    def test_install_replaces_older_release(self):
        apps = self.root / "Applications"
        local = apps / t.LOCAL.name
        candidate = t.STATE / "candidate"
        new = candidate / t.LOCAL.name
        for app, version in ((local, "0.1.0"), (new, t.VERSION)):
            app.mkdir(parents=True)
            (app / "version").write_text(version)
        (t.STATE / "pair.json").write_text('{"local": {"version": "0.1.0"}}')
        pair = {"local": {"version": t.VERSION}}
        (candidate / "pair.json").write_text(t.json.dumps(pair))

        def fingerprint(app, expected=t.VERSION):
            version = (app / "version").read_text()
            t.require(version == expected, "Different release")
            return {"version": version}

        with (
            patch.object(t, "LOCAL", local),
            patch.object(t, "fingerprint", side_effect=fingerprint),
            patch.object(t, "pair_for", return_value=pair),
            patch.object(
                t, "run", side_effect=lambda _, src, dst: t.shutil.copytree(src, dst)
            ),
        ):
            t.install(expected_head="head")
        self.assertEqual((local / "version").read_text(), t.VERSION)
        self.assertEqual(t.json.loads((t.STATE / "pair.json").read_text()), pair)
        (previous,) = apps.glob(".t3-previous-*.app")
        self.assertEqual((previous / "version").read_text(), "0.1.0")

    def close_checkpointed_db(self):
        # macOS can retain empty sidecars after close. Reproduce the packaged server shutdown.
        self.assertEqual(
            self.db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone(), (0, 0, 0)
        )
        self.db.close()
        for suffix in ("-wal", "-shm"):
            Path(str(t.DB) + suffix).unlink(missing_ok=True)

    def test_clean_shutdown_wal(self):
        self.close_checkpointed_db()
        self.assertFalse(Path(str(t.DB) + "-wal").exists())
        self.assertEqual(t.check_db(t.DB, t.migrations(), True), (0, 0))
        t.backup("closed")
        self.assertFalse(Path(str(t.DB) + "-wal").exists())
        backup = next(t.STATE.glob("backup-*/userdata/statev2.sqlite"))
        with t.readonly(backup) as db:
            self.assertEqual(
                db.execute("select body from messages").fetchone(), ("uncheckpointed",)
            )

    def test_writer_during_closed_copy(self):
        self.close_checkpointed_db()
        original = t.shutil.copyfile

        def copy(src, dst):
            original(src, dst)
            Path(str(src) + "-wal").touch()

        with patch.object(t.shutil, "copyfile", side_effect=copy):
            with self.assertRaises(t.Busy):
                t.check_db(t.DB, t.migrations(), True)

    def test_failed_query_identifies_database(self):
        broken = self.root / "broken.sqlite"
        broken.write_text("not a valid database")
        with self.assertRaisesRegex(ValueError, "broken.sqlite"):
            t.check_db(broken, t.migrations(), False)
