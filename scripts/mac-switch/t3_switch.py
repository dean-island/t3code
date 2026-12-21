"""Local macOS T3 release pairing. Never run as root or inside the app being switched."""

import argparse
import contextlib
import fcntl
import hashlib
import json
import os
import plistlib
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from t3_build import BASE, LOCAL, OFFICIAL, VERSION, build, git, release, require

ROOT = Path(__file__).resolve().parents[2]
HOME = Path.home()
DATA = HOME / ".t3/userdata"
CHROME = HOME / "Library/Application Support/t3code-v2"
STATE = HOME / ".local/share/t3-switch"
CURRENT = STATE / "current.app"
DB = DATA / "statev2.sqlite"
OWNER = DATA / "server-owner.sqlite"
RUNTIME = DATA / "server-runtime.json"
APPS = {"official": OFFICIAL, "local": LOCAL}
LINKS = ("settings.json", "keybindings.json", "client-settings.json")


class Busy(Exception):
    pass


class LaunchError(Exception):
    pass


def run(*cmd):
    return subprocess.check_output(cmd, text=True, stderr=subprocess.DEVNULL).strip()


def digest(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def fingerprint(app):
    require(app.is_dir() and not app.is_symlink(), f"Expected bundle at {app}")
    subprocess.run(["codesign", "--verify", "--deep", "--strict", app], check=True)
    info = plistlib.loads((app / "Contents/Info.plist").read_bytes())
    require(
        info["CFBundleIdentifier"] == "com.t3tools.t3code", "Unexpected app identity"
    )
    electron = (
        app / "Contents/Frameworks/Electron Framework.framework/Resources/Info.plist"
    )
    version, commit, config = release(app)
    require(
        version == VERSION and info["CFBundleShortVersionString"] == version,
        "Different release",
    )
    return dict(
        version=version,
        commit=commit,
        electron=plistlib.loads(electron.read_bytes())["CFBundleVersion"],
        signature=digest(app / "Contents/_CodeSignature/CodeResources"),
        exe=digest(executable(app)),
        asar=digest(app / "Contents/Resources/app.asar"),
        public=hashlib.sha256(json.dumps(config, sort_keys=True).encode()).hexdigest(),
    )


def executable(app):
    return app / "Contents/MacOS/T3 Code (Beta)"


def migrations():
    source = git("show", BASE + ":apps/server/src/persistence/Migrations.ts")
    entries = [
        [int(n), name]
        for n, name in re.findall(r'\[\s*(\d+),\s*"([^"]+)",\s*\(\) => import', source)
    ]
    require(
        len(entries) == 164 and [i for i, _ in entries] == list(range(1, 165)),
        "Unexpected migration manifest",
    )
    return entries


def readonly(path):
    return contextlib.closing(
        sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0)
    )


def check_db(path, manifest, idle):
    with readonly(path) as db:
        recorded = [
            list(row)
            for row in db.execute(
                "select migration_id,name from effect_sql_migrations order by migration_id"
            )
        ]
        require(recorded == manifest, "Migration history mismatch")
        if idle:
            for table, states in [
                ("runs", ("preparing", "queued", "starting", "running", "waiting")),
                ("runtime_requests", ("pending",)),
            ]:
                if db.execute(
                    f"select 1 from orchestration_v2_projection_{table} where status in ({','.join('?' for _ in states)}) limit 1",
                    states,
                ).fetchone():
                    raise Busy("Finish active runs and pending requests first")


def locked():
    if not OWNER.exists():
        return False
    try:
        with readonly(OWNER) as db:
            db.execute("select count(*) from sqlite_schema").fetchone()
    except sqlite3.OperationalError as e:
        if e.sqlite_errorcode in (sqlite3.SQLITE_LOCKED, sqlite3.SQLITE_BUSY):
            return True
        raise
    return False


def processes():
    result = {}
    for line in run("/bin/ps", "-axo", "uid=,pid=,ppid=,lstart=,comm=").splitlines():
        parts = line.split(None, 8)
        if len(parts) == 9 and parts[8] in {str(executable(a)) for a in APPS.values()}:
            result[int(parts[1])] = (
                int(parts[0]),
                int(parts[2]),
                " ".join(parts[3:8]),
                parts[8],
            )
    return result


def owner():
    procs = processes()
    if not procs and not locked() and not RUNTIME.exists():
        return None
    if not RUNTIME.exists() or not locked():
        raise Busy("Ambiguous GUI or server ownership")
    rt = json.loads(RUNTIME.read_text())
    server = rt["pid"]
    if server not in procs or rt["host"] not in ("127.0.0.1", "::1", "localhost"):
        raise Busy("External or orphan server")
    uid, gui, _, path = procs[server]
    if (
        set(procs) != {gui, server}
        or gui not in procs
        or procs[gui][3] != path
        or {uid, procs[gui][0]} != {os.getuid()}
    ):
        raise Busy("Unexpected process or CLI using the app")
    files = set(
        run("/usr/sbin/lsof", "-nP", "-a", "-p", str(server), "-Fn").splitlines()
    )
    if not all("n" + str(f) in files for f in (DB, OWNER, Path(path))):
        raise Busy("Unverified backend files")
    if (
        "n" + path
        not in run(
            "/usr/sbin/lsof", "-nP", "-a", "-p", str(gui), "-d", "txt", "-Fn"
        ).splitlines()
    ):
        raise Busy("Unverified GUI executable")
    if not any(
        line.startswith("n") and line.endswith(":" + str(rt["port"])) for line in files
    ):
        raise Busy("Unverified port")
    return (
        next(a for a in APPS.values() if str(executable(a)) == path),
        gui,
        server,
        procs,
    )


def check_profile():
    require(
        DATA.resolve() == DATA and CHROME.resolve() == CHROME and CHROME.is_dir(),
        "Unexpected profile",
    )
    for p in (DB, OWNER, RUNTIME):
        require(not p.is_symlink(), "Unexpected link " + str(p))
    for name in LINKS:
        p = DATA / name
        require(
            p.is_symlink() and p.resolve(strict=True).is_relative_to(HOME / "dotfiles"),
            "Check settings link " + name,
        )
    if (DATA / "desktop-update-restart").exists() or list(
        DATA.glob("*.undecryptable*")
    ):
        raise Busy("Resolve update or credential recovery first")
    if re.search(
        r"(?im)\b(?:t3code|t3)[.-](?:server|service)\b", run("launchctl", "list")
    ):
        raise Busy("Unload the T3 service first")
    check_db(DB, migrations(), True)


def sqlite_copy(source, target):
    with readonly(source) as src, contextlib.closing(sqlite3.connect(target)) as dst:
        src.backup(dst)
        dst.execute("pragma journal_mode=delete")
        require(
            dst.execute("pragma integrity_check").fetchall() == [("ok",)],
            "SQLite integrity failed",
        )


def snapshot_tree(src, dst):
    dst.mkdir(mode=0o700)
    for p in src.iterdir():
        if p.name in (
            "server-owner.sqlite",
            "server-owner.sqlite-journal",
            "server-runtime.json",
            "SingletonLock",
            "SingletonSocket",
            "SingletonCookie",
        ):
            continue
        out = dst / p.name
        if p.is_symlink():
            out.symlink_to(os.readlink(p))
        elif p.is_dir():
            snapshot_tree(p, out)
        elif p.is_file():
            suffix = re.search("-(wal|shm|journal)$", p.name)
            if suffix:
                base = p.with_name(p.name[: suffix.start()])
                if base.is_file() and not base.is_symlink():
                    with base.open("rb") as f:
                        if f.read(16) == b"SQLite format 3\0":
                            continue
            with p.open("rb") as f:
                sql = f.read(16) == b"SQLite format 3\0"
            if sql:
                sqlite_copy(p, out)
            else:
                shutil.copy2(p, out)
                require(digest(p) == digest(out), "Copy failed " + str(p))
        elif not p.is_socket():
            raise ValueError("Unknown file " + str(p))


def inventory(root):
    return {
        str(p.relative_to(root)): (
            "link " + os.readlink(p) if p.is_symlink() else digest(p)
        )
        for p in root.rglob("*")
        if p.is_symlink() or p.is_file()
    }


def backup(pair):
    dest = STATE / ("backup-" + str(time.time_ns()))
    size = sum(
        p.stat().st_size
        for root in (DATA, CHROME)
        for p in root.rglob("*")
        if not p.is_symlink() and p.is_file()
    )
    require(
        shutil.disk_usage(STATE).free > 3 * size,
        "Insufficient space for backup and restore test",
    )
    dest.mkdir(mode=0o700)
    for src in (DATA, CHROME):
        snapshot_tree(src, dest / src.name)
    (dest / "resolved").mkdir()
    for name in LINKS:
        shutil.copy2(DATA / name, dest / "resolved" / name)
    index = inventory(dest)
    with tempfile.TemporaryDirectory(dir=STATE) as tmp:
        restored = Path(tmp) / "restore"
        shutil.copytree(dest, restored, symlinks=True)
        require(inventory(restored) == index, "Restore mismatch")
        check_db(restored / "userdata" / DB.name, migrations(), True)
    require(owner() is None, "A writer appeared during backup")
    (dest / "verified.json").write_text(json.dumps(dict(pair=pair, files=index)))
    print("Verified offline snapshot", dest)


def pair_id(pair):
    return hashlib.sha256(json.dumps(pair, sort_keys=True).encode()).hexdigest()


def pair_for(app, commit):
    official = fingerprint(OFFICIAL)
    local = fingerprint(app)
    require(
        official["commit"] == BASE[:12] and local["commit"] == commit[:12],
        "Build provenance mismatch",
    )
    for k in ("electron", "public", "version"):
        require(official[k] == local[k], k + " mismatch")
    return dict(
        official=official,
        local=local,
        base=BASE,
        head=commit,
        migrations=migrations(),
        sdk="1.6.1",
    )


def validated_pair():
    pair = json.loads((STATE / "pair.json").read_text())
    require(pair_for(LOCAL, pair["head"]) == pair, "Changed build pair")
    key = pair_id(pair)
    require(
        (STATE / "acceptance.txt").read_text().strip() == key,
        "Isolated account acceptance required",
    )
    return key


def selected():
    if CURRENT.is_symlink():
        path = Path(os.readlink(CURRENT))
        require(path in APPS.values(), "Invalid selection")
        return path
    require(not CURRENT.exists(), "Unexpected selection file")
    return OFFICIAL


def atomic_link(target):
    with tempfile.TemporaryDirectory(dir=STATE) as tmp:
        link = Path(tmp) / "current.app"
        link.symlink_to(target)
        os.replace(link, CURRENT)


def wait_idle():
    for _ in range(120):
        if not processes() and not locked() and not RUNTIME.exists():
            return
        time.sleep(0.5)
    raise Busy("Quit cancelled or server still active. No force quit attempted.")


def switch(target, dry):
    current = owner()
    if current and current[0] == target and selected() == target:
        print("Already running", target)
        return
    print(
        "Plan: verify pair, check idle, quit if needed, snapshot, launch and verify",
        target,
    )
    require(
        (STATE / "pair.json").is_file(),
        "No validated pair. Stage and test the local build first.",
    )
    key = validated_pair()
    check_profile()
    if dry:
        return
    require(
        not any(k.startswith(("T3CODE_", "ELECTRON_")) for k in os.environ),
        "Run from a clean external terminal",
    )
    if current and current[0] != target:
        require(owner() == current, "Process identity changed")
        # Target a PID directly. Both apps have the same bundle identifier.
        script = f'ObjC.import("AppKit"); $.NSRunningApplication.runningApplicationWithProcessIdentifier({current[1]}).terminate'
        if run("/usr/bin/osascript", "-l", "JavaScript", "-e", script) != "true":
            raise Busy("Quit request declined")
        wait_idle()
    if current is None or current[0] != target:
        require(validated_pair() == key, "Changed pair")
        check_profile()
        require(owner() is None, "Concurrent launch")
        # One verified offline snapshot per build pair, never one per launch.
        if not any(
            json.loads(marker.read_text()).get("pair") == key
            for marker in STATE.glob("backup-*/verified.json")
        ):
            backup(key)
        check_profile()
        require(owner() is None, "Concurrent launch")
        subprocess.run(["/usr/bin/open", "-a", target], check=True)
    for _ in range(360):
        try:
            active = owner()
        except (Busy, FileNotFoundError, json.JSONDecodeError):
            active = None
        if active:
            if active[0] != target:
                raise LaunchError("Wrong app launched. Selection retained.")
            if str(executable(target)) in (HOME / ".t3/bin/t3").read_text():
                check_db(DB, migrations(), False)
                atomic_link(target)
                print("Verified", target)
                return
        time.sleep(0.5)
    raise LaunchError(
        "Launch unverified. Selection retained. Inspect running processes before retrying."
    )


def status():
    print("Selected", selected())
    try:
        print("Active (app, GUI, backend)", (owner() or ("none",))[:3])
    except Busy as e:
        print("Owner uncertain:", e)
    print("Profile", DATA, CHROME)
    for app in APPS.values():
        if app.is_dir():
            print(app, *release(app)[:2])
        else:
            print(app, "absent")
    print("Latest backup", max(STATE.glob("backup-*/verified.json"), default="none"))
    check_db(DB, migrations(), False)
    print("Migration history matches", BASE[:12])
    if (STATE / "candidate/pair.json").exists():
        print(
            "Staged candidate",
            pair_id(json.loads((STATE / "candidate/pair.json").read_text())),
        )
    if (STATE / "pair.json").exists():
        print("Validated pair", validated_pair())
    else:
        print("No accepted local build installed")


def rebuild():
    head = git("rev-parse", "HEAD")
    require(not git("status", "--porcelain"), "Clean the checkout before packaging")
    require(not (STATE / "candidate").is_symlink(), "Unexpected candidate link")
    with tempfile.TemporaryDirectory(dir=STATE) as tmp:
        stage = Path(tmp)
        repo = stage / "repo"
        subprocess.run(
            ["git", "clone", "--local", "--quiet", "--no-checkout", ROOT, repo],
            check=True,
        )
        with contextlib.chdir(repo):
            subprocess.run(["git", "checkout", "--quiet", "--detach", head], check=True)
            subprocess.run(["pnpm", "install", "--frozen-lockfile"], check=True)
            # pnpm may add its own executable to the local lockfile.
            subprocess.run(
                ["git", "restore", "--worktree", "pnpm-lock.yaml"], check=True
            )
            build(stage / "release")
        (archive,) = (stage / "release").glob("*.zip")
        candidate = stage / "candidate"
        run("ditto", "-x", "-k", archive, candidate)
        (app,) = candidate.glob("*.app")
        app.rename(candidate / LOCAL.name)
        pair = pair_for(candidate / LOCAL.name, head)
        (candidate / "pair.json").write_text(json.dumps(pair, indent=2))
        if (STATE / "candidate").exists():
            require(
                (STATE / "candidate/pair.json").is_file(), "Unknown candidate directory"
            )
            (STATE / "candidate").rename(STATE / f"candidate-{time.time_ns()}")
        candidate.rename(STATE / "candidate")
        print("Staged for isolated account tests", STATE / "candidate", pair_id(pair))


def install(report):
    candidate = STATE / "candidate"
    require(candidate.resolve() == candidate, "Unexpected candidate path")
    pair = json.loads((candidate / "pair.json").read_text())
    require(
        pair == pair_for(candidate / LOCAL.name, git("rev-parse", "HEAD")),
        "Rebuild the current checkout",
    )
    key = pair_id(pair)
    result = json.loads(report.read_text())
    require(
        result["pair"] == key
        and result["test_uid"] != os.getuid()
        and result["test_uid"] > 0
        and all(
            result[field] is True
            for field in (
                "keychain",
                "denial",
                "auth",
                "roundtrip",
                "restore",
                "single_writer",
                "updater",
                "ten_cycles",
            )
        ),
        "Isolated account tests incomplete",
    )
    require(not LOCAL.is_symlink(), "Unexpected local bundle link")
    if LOCAL.exists():
        old = json.loads((STATE / "pair.json").read_text())
        require(fingerprint(LOCAL) == old["local"], "Unknown local bundle")
    require(owner() is None, "Quit T3 before installing")
    check_profile()
    with tempfile.TemporaryDirectory(dir=LOCAL.parent) as tmp:
        new = Path(tmp) / LOCAL.name
        run("ditto", candidate / LOCAL.name, new)
        require(
            fingerprint(new) == pair["local"] and owner() is None,
            "Staging mismatch or owner changed",
        )
        previous = LOCAL.parent / f".t3-previous-{time.time_ns()}.app"
        if LOCAL.exists():
            LOCAL.rename(previous)
        try:
            new.rename(LOCAL)
            require(fingerprint(LOCAL) == pair["local"], "Install mismatch")
            for file, content in [
                ("pair.json", json.dumps(pair)),
                ("acceptance.txt", key),
            ]:
                with tempfile.NamedTemporaryFile(
                    dir=STATE, mode="w", delete=False
                ) as f:
                    f.write(content)
                os.replace(f.name, STATE / file)
        except BaseException:
            if LOCAL.exists() and not new.exists():
                LOCAL.rename(new)
            if previous.exists():
                previous.rename(LOCAL)
            raise
    print("Installed", LOCAL)


def main():
    original = Path.cwd()
    os.chdir(ROOT)
    os.umask(0o077)
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "action",
        choices=["status", "official", "local", "launch", "rebuild", "install"],
    )
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--report", type=Path)
    args = parser.parse_args()
    require(
        os.getuid() != 0 and sys.platform == "darwin",
        "Requires macOS and a non-root account",
    )
    require(STATE.resolve() == STATE, "Unexpected state path")
    if args.action == "status":
        return status()
    if args.dry_run:
        if args.action in ("rebuild", "install"):
            print("Would", args.action, git("rev-parse", "HEAD"), STATE / "candidate")
            return
        return switch(APPS.get(args.action, selected()), True)
    STATE.mkdir(mode=0o700, parents=True, exist_ok=True)
    require(
        STATE.stat().st_uid == os.getuid() and not STATE.stat().st_mode & 0o077,
        "Private state directory required",
    )
    with os.fdopen(
        os.open(STATE / "lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600), "r+"
    ) as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if args.action == "rebuild":
            return rebuild()
        require("T3CODE_THREAD_ID" not in os.environ, "Use an external terminal")
        if args.action == "install":
            if args.report is None:
                parser.error("--report required")
            return install(original / args.report)
        switch(APPS.get(args.action, selected()), False)


if __name__ == "__main__":
    try:
        main()
    except (Busy, BlockingIOError) as e:
        print(e, file=sys.stderr)
        sys.exit(3)
    except (ValueError, KeyError, FileNotFoundError, sqlite3.Error, StopIteration) as e:
        print(e, file=sys.stderr)
        sys.exit(4)
    except LaunchError as e:
        print(e, file=sys.stderr)
        sys.exit(6)
    except (OSError, subprocess.CalledProcessError) as e:
        print(e, file=sys.stderr)
        sys.exit(5)
