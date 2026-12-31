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
# The Node major T3 pins in package.json. The shell default may be older.
NODE_BIN = "/opt/homebrew/opt/node@26/bin"


class Busy(Exception):
    pass


class LaunchError(Exception):
    pass


def run(*cmd):
    return subprocess.check_output(cmd, text=True, stderr=subprocess.DEVNULL).strip()


def digest(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def fingerprint(app, expected=VERSION):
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
        version == expected and info["CFBundleShortVersionString"] == version,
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
        entries and [i for i, _ in entries] == list(range(1, len(entries) + 1)),
        "Unexpected migration manifest",
    )
    return entries


@contextlib.contextmanager
def readonly(path):
    # A clean shutdown removes the WAL. Some SQLite builds then fail on
    # the first read in mode=ro. Only a private, stable copy can be immutable.
    with contextlib.ExitStack() as stack:
        try:
            uri = path.as_uri() + "?mode=ro"
            if path != OWNER:
                before = path.stat()
                with path.open("rb") as f:
                    header = f.read(20)
                wal = path.with_name(path.name + "-wal")
                journal = path.with_name(path.name + "-journal")
                if (
                    header[18:20] == b"\x02\x02"
                    and not wal.exists()
                    and not journal.exists()
                ):
                    tmp = stack.enter_context(tempfile.TemporaryDirectory())
                    copy = Path(tmp) / "snapshot.sqlite"
                    shutil.copyfile(path, copy)
                    after = path.stat()
                    if (
                        wal.exists()
                        or journal.exists()
                        or not os.path.samestat(before, after)
                        or before.st_mtime_ns != after.st_mtime_ns
                        or before.st_size != after.st_size
                    ):
                        raise Busy(f"Database changed while copying {path}")
                    uri = copy.as_uri() + "?mode=ro&immutable=1"
            with contextlib.closing(sqlite3.connect(uri, uri=True, timeout=0)) as db:
                yield db
        except sqlite3.Error as error:
            if path == OWNER:
                raise
            raise ValueError(
                f"SQLite error reading {path} ({getattr(error, 'sqlite_errorname', 'unknown')}): {error}"
            ) from error


def check_db(path, manifest, idle):
    with readonly(path) as db:
        recorded = [
            list(row)
            for row in db.execute(
                "select migration_id,name from effect_sql_migrations order by migration_id"
            )
        ]
        require(recorded == manifest, "Migration history mismatch")
        runs, pending = db.execute("""
            SELECT (SELECT count(*) FROM orchestration_v2_projection_runs
                WHERE status IN ('preparing','starting','running','waiting')
                -- T3 leaves held messages queued across restarts.
                OR (status='queued' AND json_extract(payload_json,'$.queueHeld') IS NOT 1)),
                (SELECT count(*) FROM orchestration_v2_projection_runtime_requests
                WHERE status='pending')
        """).fetchone()
        if idle and (runs or pending):
            raise Busy(
                f"Finish active runs ({runs}) and pending requests ({pending}) before switching."
            )
        return runs, pending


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


def backend_worker(pid, proc, server, path):
    uid, parent, _, exe = proc
    if (uid, parent, exe) != (os.getuid(), server, path):
        return False
    app = Path(path).parents[2]
    server_dist = app / "Contents/Resources/app.asar/apps/server/dist"
    dist = server_dist.as_uri()
    dist = dist.replace("%28", "(").replace("%29", ")")
    prefix = f'{path} --input-type=module -e const baseUrl = "{dist}/native-'
    try:
        command = run("/bin/ps", "-ww", "-p", str(pid), "-o", "command=")
    except subprocess.CalledProcessError:
        raise Busy("Process changed during inspection. Retry.") from None
    # The packaged backend also runs Cursor in a child Electron process.
    if command == f"{path} {server_dist}/bin.mjs __cursor-sdk-worker":
        return True
    return command.startswith(prefix) and bool(
        re.match(r'[\w-]+\.mjs";', command[len(prefix) :])
    )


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
        any(
            not backend_worker(pid, procs[pid], server, path)
            for pid in procs.keys() - {gui, server}
        )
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
        {gui: procs[gui], server: procs[server]},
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
        sdk="1.7.0",
    )


def validated_pair():
    pair = json.loads((STATE / "pair.json").read_text())
    require(pair_for(LOCAL, pair["head"]) == pair, "Changed build pair")
    return pair_id(pair)


def warn_keychain():
    marker = STATE / "keychain-warning-seen"
    if (
        marker.is_file()
        and not marker.is_symlink()
        and marker.read_text() == "acknowledged"
    ):
        return
    print(
        "The local app is ad hoc signed. macOS may prompt for Keychain access or require you to sign in again. The profile backup excludes Keychain."
    )
    if not sys.stdin.isatty() or input(
        "Continue with this shared profile? [y/N] "
    ).strip().lower() not in ("y", "yes"):
        raise Busy("Switch cancelled before quitting T3.")
    with marker.open("x") as f:
        f.write("acknowledged")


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
        "Run t3-switch rebuild first.",
    )
    key = validated_pair()
    check_profile()
    if dry:
        return
    require(
        not any(k.startswith(("T3CODE_", "ELECTRON_")) for k in os.environ),
        "Run from a clean external terminal",
    )
    if target == LOCAL:
        warn_keychain()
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
        active = owner()
        print(
            "Active",
            f"{active[0]} (GUI {active[1]}, backend {active[2]})" if active else "none",
        )
    except Busy as e:
        print("Owner uncertain:", e)
    print("Profile", DATA, CHROME)
    for app in APPS.values():
        if app.is_dir():
            print(app, *release(app)[:2])
        else:
            print(app, "absent")
    print("Latest backup", max(STATE.glob("backup-*/verified.json"), default="none"))
    runs, pending = check_db(DB, migrations(), False)
    print(f"Active runs {runs}, pending requests {pending}")
    print("Migration history matches", BASE[:12])
    if (STATE / "pair.json").exists():
        validated_pair()
        print("Builds verified. Switch with t3-switch local or t3-switch official.")
    else:
        print("Run t3-switch rebuild to build and install the fork.")


def local_idle():
    if any(proc[3] == str(executable(LOCAL)) for proc in processes().values()):
        raise Busy(
            "Local build in use. Run t3-switch official and close local CLI sessions first."
        )


def rebuild():
    head = git("rev-parse", "HEAD")
    require(not git("status", "--porcelain"), "Clean the checkout before packaging")
    require(not (STATE / "candidate").is_symlink(), "Unexpected candidate link")
    with tempfile.TemporaryDirectory(dir=STATE) as tmp:
        stage = Path(tmp)
        repo = stage / "repo"
        os.environ["PATH"] = NODE_BIN + os.pathsep + os.environ["PATH"]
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
    install()


def install(*, expected_head=None):
    candidate = STATE / "candidate"
    require(candidate.resolve() == candidate, "Unexpected candidate path")
    pair = json.loads((candidate / "pair.json").read_text())
    require(
        pair
        == pair_for(candidate / LOCAL.name, expected_head or git("rev-parse", "HEAD")),
        "Rebuild the current checkout",
    )
    local_idle()
    require(not LOCAL.is_symlink(), "Unexpected local bundle link")
    if LOCAL.exists():
        old = json.loads((STATE / "pair.json").read_text())
        # The installed fork may predate the release this checkout targets.
        require(
            fingerprint(LOCAL, old["local"]["version"]) == old["local"],
            "Unknown local bundle",
        )
    check_db(DB, migrations(), False)
    with tempfile.TemporaryDirectory(dir=LOCAL.parent) as tmp:
        new = Path(tmp) / LOCAL.name
        run("ditto", candidate / LOCAL.name, new)
        require(
            fingerprint(new) == pair["local"],
            "Staging mismatch or owner changed",
        )
        local_idle()
        previous = LOCAL.parent / f".t3-previous-{time.time_ns()}.app"
        if LOCAL.exists():
            LOCAL.rename(previous)
        try:
            new.rename(LOCAL)
            require(fingerprint(LOCAL) == pair["local"], "Install mismatch")
            with tempfile.NamedTemporaryFile(dir=STATE, mode="w", delete=False) as f:
                json.dump(pair, f)
            os.replace(f.name, STATE / "pair.json")
        except BaseException:
            if LOCAL.exists() and not new.exists():
                LOCAL.rename(new)
            if previous.exists():
                previous.rename(LOCAL)
            raise
    print("Installed", LOCAL)


def main():
    os.chdir(ROOT)
    os.umask(0o077)
    parser = argparse.ArgumentParser(
        prog="t3-switch",
        description="Manage official and local T3 builds on one profile.",
    )
    commands = parser.add_subparsers(dest="action", required=True)
    for name, help_text in {
        "status": "Show selection, running processes, versions and backup",
        "rebuild": "Build the current commit and install it without switching",
        "local": "Switch to the local fork",
        "official": "Switch back to the official app",
        "launch": "Open the selected build",
    }.items():
        sub = commands.add_parser(name, help=help_text, description=help_text)
        if name != "status":
            sub.add_argument(
                "--dry-run",
                action="store_true",
                help="Check prerequisites without changing anything",
            )
    args = parser.parse_args()
    require(
        os.getuid() != 0 and sys.platform == "darwin",
        "Requires macOS and a non-root account",
    )
    require(STATE.resolve() == STATE, "Unexpected state path")
    if args.action == "status":
        return status()
    if args.dry_run:
        if args.action == "rebuild":
            local_idle()
            print("Would build", git("rev-parse", "HEAD"), "and install", LOCAL)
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
            local_idle()
            return rebuild()
        require("T3CODE_THREAD_ID" not in os.environ, "Use an external terminal")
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
