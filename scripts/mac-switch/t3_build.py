import json
import os
import re
import struct
import subprocess
from pathlib import Path

OFFICIAL = Path("/Applications/T3 Code (Beta).app")
LOCAL = Path("/Applications/T3 Code (Local).app")
BASE = "54edf6af83e72fefa86c2977afdd762b9075101c"
VERSION = "0.1.18"
# Reviewed optional artifact fields. The release can decode them but drops them on rewrite.
ARTIFACT_CONTRACT = "a0420c9c7cb28266cb2215fc72c35fa3dbf80b56"
# Reviewed scroll shortcut commands. The release ignores the rules but keeps them in the file.
KEYBINDINGS_CONTRACT = "a57d5b8b630844b7e41eb2d7726c058b7ea00a8c"


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


def release(app):
    with (app / "Contents/Resources/app.asar").open("rb") as f:
        _, n, _, m = struct.unpack("<4I", f.read(16))
        index = json.loads(f.read(m))["files"]

        def read(entry):
            f.seek(8 + n + int(entry["offset"]))
            return f.read(entry["size"]).decode()

        package = json.loads(read(index["package.json"]))
        apps = index["apps"]["files"]
        preload = read(
            apps["desktop"]["files"]["dist-electron"]["files"]["preload.cjs"]
        )
        assets = apps["server"]["files"]["dist"]["files"]["client"]["files"]["assets"][
            "files"
        ]
        main = read(
            next(v for k, v in assets.items() if re.fullmatch("main-[^/]+[.]js", k))
        )
        config = {}
        for key, field in [
            ("CLERK_PUBLISHABLE_KEY", "clerkPublishableKey"),
            ("CLERK_JWT_TEMPLATE", "clerkJwtTemplate"),
            ("RELAY_URL", "relayUrl"),
            ("CLERK_CLI_OAUTH_CLIENT_ID", None),
        ]:
            match = re.search(
                r"VITE_(?:T3CODE_)?" + key + r'\s*:\s*[`"]([^`"]+)[`"]', main
            )
            require(match, "Missing public " + key)
            value = match[1]
            if field:
                require(
                    re.search(
                        '"' + field + r'"\s*:\s*"' + re.escape(value) + '"', preload
                    ),
                    "Desktop config mismatch for " + field,
                )
            config["T3CODE_" + key] = value
        return package["version"], package["t3codeCommitHash"], config


def git(*args):
    return subprocess.check_output(["git", *args], text=True).strip()


def build(out):
    version, base, config = release(OFFICIAL)
    require(
        os.getuid() != 0 and version == VERSION and base == BASE[:12],
        "Wrong release or user",
    )
    require(not git("status", "--porcelain"), "Clean the checkout before packaging")
    subprocess.run(["git", "merge-base", "--is-ancestor", BASE, "HEAD"], check=True)
    require(
        not git(
            "diff",
            "--name-only",
            BASE,
            "HEAD",
            "--",
            "apps/server/src/persistence",
            "packages/contracts",
            ":(exclude)packages/contracts/src/orchestrationV2.ts",
            ":(exclude)packages/contracts/src/keybindings.ts",
        )
        and git("rev-parse", "HEAD:packages/contracts/src/orchestrationV2.ts")
        in {ARTIFACT_CONTRACT, git("rev-parse", BASE + ":packages/contracts/src/orchestrationV2.ts")}
        and git("rev-parse", "HEAD:packages/contracts/src/keybindings.ts")
        in {KEYBINDINGS_CONTRACT, git("rev-parse", BASE + ":packages/contracts/src/keybindings.ts")},
        "Review store changes before building",
    )
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("T3CODE_", "VITE_", "CSC_", "APPLE_"))
    }
    env["PATH"] = str(Path.cwd() / "node_modules/.bin") + os.pathsep + env["PATH"]
    env.update(config, RUSTUP_TOOLCHAIN="1.95.0", CSC_IDENTITY_AUTO_DISCOVERY="false")
    subprocess.run(
        [
            "node",
            "scripts/build-desktop-artifact.ts",
            "--platform",
            "mac",
            "--target",
            "zip",
            "--arch",
            "arm64",
            "--build-version",
            version,
            "--output-dir",
            str(out),
        ],
        env=env,
        check=True,
    )
