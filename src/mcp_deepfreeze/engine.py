"""Lock, verify, update and restore the servers in one client config."""

from __future__ import annotations

import datetime as _dt
import json
import os
import re
import shutil
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from . import __version__, docker, npm, pypi
from .config import ClientConfig, ServerEntry
from .launch import DOCKER, FLOATING, FROZEN, NPM, PYTHON, LaunchSpec, parse, rewrite_original_args
from .smoke import SmokeResult, smoke_test
from .util import (FreezeError, data_home, ephemeral_python, iso, manifest_changes, manifest_digest,
                   parse_cooldown, sha256_bytes, slug, tree_digest, tree_manifest, utc_now)

INDEX_VERSION = 1
MODES = ("direct", "run")


# ------------------------------------------------------------- the index --

class LockIndex:
    """The lock for one config: <dir>/mcp-deepfreeze/<config>.lock.json plus one folder per server."""

    def __init__(self, config_path: Path, lock_dir: Optional[Path] = None):
        self.config_path = Path(config_path).expanduser().resolve()
        parent = self.config_path.parent
        if lock_dir:
            self.dir = Path(lock_dir).expanduser().resolve()
        elif parent == Path.home().resolve():
            self.dir = parent / ".mcp-deepfreeze"
        else:
            self.dir = parent / "mcp-deepfreeze"
        stem = self.config_path.name
        for ext in (".json", ".toml", ".jsonc"):
            if stem.endswith(ext):
                stem = stem[: -len(ext)]
        self.stem = stem.lstrip(".") or "config"
        self.path = self.dir / f"{self.stem}.lock.json"
        self.files_dir = self.dir / self.stem
        if self.path.is_file():
            self.data = json.loads(self.path.read_text(encoding="utf-8"))
            if self.data.get("version") != INDEX_VERSION:
                raise FreezeError(f"{self.path} was written by a newer mcp-deepfreeze; upgrade to read it.")
        else:
            self.data = {"version": INDEX_VERSION, "config": self.config_path.name, "servers": {}}

    @property
    def servers(self) -> Dict[str, dict]:
        return self.data.setdefault("servers", {})

    def server_dir(self, name: str) -> Path:
        return self.files_dir / slug(name)

    def save(self) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        self.data["generator"] = f"mcp-deepfreeze {__version__}"
        tmp = self.path.with_name(self.path.name + ".tmp")
        tmp.write_text(json.dumps(self.data, indent=2, ensure_ascii=False, sort_keys=False) + "\n", encoding="utf-8")
        os.replace(tmp, self.path)


def lock_digest(files: Dict[str, bytes]) -> str:
    return sha256_bytes(json.dumps({k: sha256_bytes(v) for k, v in sorted(files.items())}, sort_keys=True).encode())


def read_lock_files(d: Path, names: List[str]) -> Dict[str, bytes]:
    out = {}
    for n in names:
        p = d / n
        if not p.is_file():
            raise FreezeError(f"Lock file missing: {p}")
        out[n] = p.read_bytes()
    return out


def package_map(kind: str, files: Dict[str, bytes]) -> Dict[str, str]:
    if kind == NPM:
        return npm.packages(files)
    if kind == PYTHON:
        return pypi.packages(files)
    return {}


# ------------------------------------------------------------- the store --

def store_path(kind: str, lsha: str, scripts: bool = False) -> Path:
    """Where one locked tree is installed. An install that ran npm install scripts
    gets its own folder, so turning scripts on later really runs them."""
    return data_home() / "store" / f"{kind}-{lsha[:24]}{'-scripts' if scripts else ''}"


def rec_store_path(rec: dict) -> Path:
    return store_path(rec["kind"], rec["lock_sha256"], uses_scripts(rec["kind"], rec.get("allow_scripts", False)))


def uses_scripts(kind: str, allow_scripts: bool) -> bool:
    return bool(allow_scripts) and kind == NPM


class _InstallLock:
    def __init__(self, path: Path):
        self.path = path

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        deadline = time.monotonic() + 600
        while True:
            try:
                fd = os.open(str(self.path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                os.write(fd, str(os.getpid()).encode())
                os.close(fd)
                return self
            except FileExistsError:
                try:
                    if time.time() - self.path.stat().st_mtime > 900:
                        self.path.unlink()
                        continue
                except FileNotFoundError:
                    continue
                if time.monotonic() > deadline:
                    raise FreezeError(f"Another install holds {self.path}; remove it if no install is running.") from None
                time.sleep(0.5)

    def __exit__(self, *exc):
        try:
            self.path.unlink()
        except FileNotFoundError:
            pass


def read_marker(target: Path) -> Optional[dict]:
    try:
        return json.loads((target / ".deepfreeze.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def script_mismatch(pinned: Optional[dict], got: Optional[dict]) -> List[str]:
    """Lines describing how install-script output differs from what the lock pins for this platform."""
    if not pinned or not got:
        return []
    want = pinned.get(got["platform"])
    if not want or want.get("sha256") == got["sha256"]:
        return []
    return ([f"install scripts wrote different files than the lock pins for {got['platform']}"]
            + manifest_changes(want.get("files") or {}, got["files"]))


def ensure_installed(kind: str, lock_dir: Path, lsha: str, spec: LaunchSpec,
                     allow_scripts: bool = False, log=None,
                     pinned_scripts: Optional[dict] = None) -> Tuple[Path, str, Optional[dict]]:
    """Install the locked tree into the content-addressed store, once.

    Returns (path, tree digest, script output). The script output is None
    unless npm install scripts ran; then it is {"platform", "sha256", "files"}
    for the files the scripts wrote. pinned_scripts is the lock's record of
    that output by platform: when it has this platform and the scripts wrote
    anything else (a different download, say), the install is refused.
    """
    scripts = uses_scripts(kind, allow_scripts)
    target = store_path(kind, lsha, scripts)
    with _InstallLock(target.with_name(target.name + ".lock")):
        marker = read_marker(target)
        if marker and marker.get("lock_sha256") == lsha:
            got = marker.get("scripts")
            bad = script_mismatch(pinned_scripts, got)
            if bad:
                raise FreezeError("\n".join(bad) + f"\nThe installed copy is {target}. Delete it to install "
                                  "again, or run `restore` and `lock --allow-scripts` if the new files are expected.")
            return target, marker["tree_sha256"], got
        if target.exists():
            shutil.rmtree(target)
        if log:
            log(f"installing the locked copy into {target}")
        got = None
        try:
            if kind == NPM:
                changes = npm.install(lock_dir, target, allow_scripts=scripts)
                if changes is not None:
                    got = {"platform": npm.script_platform(), "sha256": manifest_digest(changes), "files": changes}
                    bad = script_mismatch(pinned_scripts, got)
                    if bad:
                        raise FreezeError("\n".join(bad) + "\nRefusing to use it; nothing was installed. "
                                          "If the new files are expected, run `restore` and `lock --allow-scripts` to pin them.")
            else:
                pypi.install(lock_dir, target, spec_python=spec.options.get("python"))  # type: ignore[arg-type]
        except BaseException:
            shutil.rmtree(target, ignore_errors=True)
            raise
        manifest = tree_manifest(target)
        tsha = manifest_digest(manifest)
        (target / ".deepfreeze.json").write_text(json.dumps({
            "lock_sha256": lsha, "tree_sha256": tsha, "installed_at": iso(utc_now()),
            "allow_scripts": scripts, "generator": f"mcp-deepfreeze {__version__}",
            "scripts": got, "files": manifest,
        }, indent=1) + "\n", encoding="utf-8")
        return target, tsha, got


def entry_command(kind: str, spec: LaunchSpec, target: Path, lock_files: Dict[str, bytes],
                  original_command: str) -> Tuple[str, List[str], str]:
    if kind == NPM:
        return npm.launch_command(spec, target, npm.root_packages(lock_files, spec), original_command)
    return pypi.launch_command(spec, target)


# ---------------------------------------------------------------- results --

@dataclass
class Outcome:
    name: str
    status: str  # locked, not-locked, unchanged, skipped, error, ok, problem, would-lock
    message: str = ""
    details: List[str] = field(default_factory=list)
    smoke: Optional[SmokeResult] = None

    def as_dict(self) -> dict:
        d = {"server": self.name, "status": self.status, "message": self.message, "details": self.details}
        if self.smoke:
            d["test"] = {"ok": self.smoke.ok, "server": self.smoke.server, "tools": self.smoke.tools,
                         "error": self.smoke.error}
        return d


@dataclass
class Options:
    mode: str = "direct"
    cooldown: Optional[str] = None
    allow_scripts: bool = False
    test: bool = True
    test_timeout: float = 60.0
    dry_run: bool = False
    portable: bool = False
    as_of: Optional[str] = None
    log: object = None


def matches_frozen(rec: dict, entry: ServerEntry) -> bool:
    """Does the config entry still start what the lock froze?"""
    if rec.get("kind") == DOCKER:
        return rec.get("image") in entry.args
    frozen = rec.get("frozen") or {}
    return entry.command == frozen.get("command") and entry.args[: len(frozen.get("prefix", []))] == frozen.get("prefix")


def parse_as_of(text: Optional[str]) -> Optional[str]:
    if not text:
        return None
    try:
        d = _dt.datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        raise FreezeError(f"Can't read the date '{text}'. Use a date like 2025-01-15.") from None
    if d.tzinfo is None:
        d = d.replace(tzinfo=_dt.timezone.utc)
    return iso(d)


def _before(cooldown: Optional[str], as_of: Optional[str] = None) -> Optional[str]:
    if as_of:
        return parse_as_of(as_of)
    delta = parse_cooldown(cooldown)
    if not delta:
        return None
    return iso(utc_now() - delta)


def _server_args_tail(spec: LaunchSpec, args: List[str]) -> List[str]:
    n = len(spec.args)
    return list(args[len(args) - n:]) if n else []


def _resolve(kind: str, spec: LaunchSpec, name: str, before: Optional[str]) -> Dict[str, bytes]:
    with tempfile.TemporaryDirectory(prefix="deepfreeze-") as tmp:
        if kind == NPM:
            return npm.resolve(spec, name, Path(tmp), before)
        return pypi.resolve(spec, Path(tmp), before)


def _write_lock_files(d: Path, files: Dict[str, bytes]) -> None:
    if d.exists():
        shutil.rmtree(d)
    d.mkdir(parents=True)
    for k, v in files.items():
        (d / k).write_bytes(v)


def _run_mode_command(index: LockIndex, name: str, portable: bool = False) -> Tuple[str, List[str]]:
    if portable:
        rel = os.path.relpath(index.path, index.config_path.parent).replace(os.sep, "/")
        return "mcp-deepfreeze", ["run", rel, name, "--"]
    return sys.executable, ["-m", "mcp_deepfreeze", "run", str(index.path), name, "--"]


# ------------------------------------------------------------------ lock --

def _with_platform(pinned: Optional[dict], got: dict) -> dict:
    out = dict(pinned or {})
    out[got["platform"]] = {"sha256": got["sha256"], "files": got["files"]}
    return dict(sorted(out.items()))


def _script_notes(got: dict) -> List[str]:
    n = len(got["files"])
    if not n:
        return [f"install scripts ran and changed no files in the installed copy ({got['platform']})"]
    return [f"install scripts wrote {n} file{'s' if n != 1 else ''}; their hashes are now in the lock "
            f"for {got['platform']}",
            "files a script or the server saves outside the installed copy (a browser in your home "
            "folder, say) are not covered"]


def original_entry(rec: dict, entry: ServerEntry) -> ServerEntry:
    """The npx/uvx entry the lock replaced, with the server arguments as they are now."""
    ocmd, oargs = rec["original"]["command"], list(rec["original"]["args"])
    spec = parse(ocmd, oargs)
    tail = entry.args[len(rec["frozen"]["prefix"]):]
    return ServerEntry(entry.name, ocmd, rewrite_original_args(ocmd, oargs, spec, list(tail)), entry.env, entry.raw)


def _lock_frozen(cfg: ClientConfig, index: LockIndex, entry: ServerEntry, old: dict, opts: Options) -> Outcome:
    """`lock` on a server that is already frozen.

    Usually nothing to do. Three cases install from the existing lock files,
    without resolving anything new: --allow-scripts was asked for and the
    lock has scripts off; the direct-mode copy is missing from this machine;
    or the scripts' output isn't pinned yet for this machine's platform
    (a teammate's first `lock` after cloning a project that commits its lock).
    """
    name = entry.name
    unchanged = Outcome(name, "unchanged", "already frozen; use `update` to move it forward")
    kind = old.get("kind")
    if kind not in (NPM, PYTHON):
        return unchanged
    turn_on = opts.allow_scripts and not old.get("allow_scripts") and kind == NPM
    missing = old.get("mode", "direct") == "direct" and read_marker(rec_store_path(old)) is None
    if turn_on or missing:
        if opts.dry_run:
            return Outcome(name, "would-lock", "would install it again from the lock"
                           + (" with install scripts" if turn_on else ""))
        sdir = index.server_dir(name)
        files = read_lock_files(sdir, old["lock_files"])
        if lock_digest(files) != old["lock_sha256"]:
            raise FreezeError(f"the lock files in {sdir} were changed after locking")
        lopts = Options(**{**opts.__dict__, "mode": old.get("mode", "direct"),
                           "portable": old.get("portable", False),
                           "allow_scripts": bool(turn_on or old.get("allow_scripts")),
                           "cooldown": old.get("cooldown"), "as_of": old.get("as_of")})
        out = lock_server(cfg, index, original_entry(old, entry), lopts, files=files)
        out.message = ("install scripts turned on; " if turn_on else "installed again from the lock; ") + out.message
        return out
    if not old.get("allow_scripts") or kind != NPM or opts.dry_run:
        return unchanged
    plat = npm.script_platform()
    if plat in (old.get("script_outputs") or {}):
        return unchanged
    sdir = index.server_dir(name)
    files = read_lock_files(sdir, old["lock_files"])
    lsha = lock_digest(files)
    if lsha != old["lock_sha256"]:
        raise FreezeError(f"the lock files in {sdir} were changed after locking")
    spec = parse(old["original"]["command"], old["original"]["args"])
    _, _, got = ensure_installed(NPM, sdir, lsha, spec, True, opts.log, old.get("script_outputs"))
    if got is None:
        return unchanged
    old["script_outputs"] = _with_platform(old.get("script_outputs"), got)
    return Outcome(name, "pinned", f"pinned what its install scripts wrote on {plat}", _script_notes(got)[:1])


def _client_fills_in(entry: ServerEntry) -> str:
    """What in this entry only the MCP client can supply, or "" if the config has it all.

    VS Code, Cursor and Claude Code expand ${input:key}, ${workspaceFolder} or
    ${VAR} themselves, and some read keys from an envFile. The start test sees
    none of that, so it can't tell whether such a server really fails.
    """
    for text in [*entry.args, *(entry.env or {}).values()]:
        m = re.search(r"\$\{[^}]+\}", str(text))
        if m:
            return m.group(0)
    return "envFile" if (entry.raw or {}).get("envFile") else ""


def _start_hints(name: str, skipped_scripts: List[str]) -> List[str]:
    hints = []
    if skipped_scripts:
        hints.append("- if it needs the install scripts that were skipped (" + ", ".join(skipped_scripts)
                     + "), add --allow-scripts")
    hints.append("- if a newer dependency broke it, add --as-of with a date when it worked")
    hints.append(f"- if it needs a key or folder that isn't in this config, add -s {name} --no-test "
                 "to lock it unchecked")
    return hints


def lock_server(cfg: ClientConfig, index: LockIndex, entry: ServerEntry, opts: Options,
                files: Optional[Dict[str, bytes]] = None) -> Outcome:
    spec = parse(entry.command, entry.args, entry.raw)
    old = index.servers.get(entry.name)
    if files is None and old and matches_frozen(old, entry):
        return _lock_frozen(cfg, index, entry, old, opts)
    if spec.kind == FROZEN:
        return Outcome(entry.name, "unchanged", "already frozen; use `update` to move it forward")
    if spec.kind == "docker" and spec.pinned:
        return Outcome(entry.name, "unchanged", "the image is already pinned to a digest")
    if spec.kind == FLOATING:
        return Outcome(entry.name, "not-locked", spec.note)
    if not spec.lockable:
        return Outcome(entry.name, "skipped", spec.note or "nothing to lock")
    if spec.options.get("_lost_profile"):
        return Outcome(entry.name, "skipped", "it needs a login shell that sits inside another shell; "
                       "start the login shell directly to lock it")
    kind = spec.kind
    before = _before(opts.cooldown, opts.as_of)
    log = opts.log or (lambda m: None)
    rec: dict = {
        "kind": kind, "runner": spec.runner, "mode": opts.mode if kind != DOCKER else "direct",
        "original": {"command": entry.command, "args": list(entry.args)},
        "requested": list(spec.packages), "cooldown": opts.cooldown or None,
        "as_of": parse_as_of(opts.as_of),
        "locked_at": iso(utc_now()),
    }
    if kind == DOCKER:
        raw_idx = spec.options.get("image_index")
        if raw_idx is None:
            return Outcome(entry.name, "skipped", "image is started through a shell; pin the digest by hand")
        image = spec.packages[0]
        pinned, digest = docker.resolve(image)
        idx = int(raw_idx)  # type: ignore[arg-type]
        new_args = list(entry.args)
        new_args[idx] = pinned
        rec.update({"image": pinned, "digest": digest})
        if opts.dry_run:
            return Outcome(entry.name, "would-lock", f"{image} -> {digest[:19]}...")
        index.servers[entry.name] = rec
        cfg.set_launch(entry.name, entry.command, new_args)
        return Outcome(entry.name, "locked", f"image pinned to {digest[:19]}...")

    if files is None:
        log(f"{entry.name}: resolving {' '.join(spec.packages)}")
        files = _resolve(kind, spec, entry.name, before)
    pkgs = package_map(kind, files)
    if kind == NPM:
        root = (npm.root_packages(files, spec)[:1] or [""])[0]
        version = npm.root_version(files, root)
    else:
        root, version = pypi.root_info(files, spec)
    lsha = lock_digest(files)
    summary = f"{root}@{version or '?'} with {len(pkgs)} packages locked"
    if opts.dry_run:
        return Outcome(entry.name, "would-lock", summary)
    sdir = index.server_dir(entry.name)
    # what the scripts wrote is pinned per lock: keep earlier platforms only for the same lock
    pinned = (old or {}).get("script_outputs") if (old or {}).get("lock_sha256") == lsha else None
    # install from a temporary copy of the lock: the real lock and the config
    # only change once the new copy is installed and has started
    with tempfile.TemporaryDirectory(prefix="deepfreeze-") as tmp:
        staged = Path(tmp) / "lock"
        _write_lock_files(staged, files)
        target, tsha, got = ensure_installed(kind, staged, lsha, spec, opts.allow_scripts, log, pinned)
    command, prefix, prog = entry_command(kind, spec, target, files, entry.command)
    server_args = list(spec.args)
    # A login shell sets the PATH and keys the server may need when an app
    # starts it, so it stays around the frozen command.
    keep = spec.options.get("_keep")

    def in_shell(cmd: str, args: List[str]) -> Tuple[str, List[str]]:
        return (entry.command, [*keep, cmd, *args]) if keep else (cmd, args)  # type: ignore[misc]

    move_env: Dict[str, str] = spec.options.get("_move_env") or {}  # type: ignore[assignment]
    details = []
    scripts = npm.install_scripts(files) if kind == NPM else []
    merged_env = dict(entry.env)
    relock = files is not None and old is not None
    if move_env:
        if relock:
            for k, v in move_env.items():
                merged_env.setdefault(k, v)
        else:
            merged_env.update(move_env)
    smoke = None
    if opts.test:
        log(f"{entry.name}: starting it once to check that it works")
        smoke = smoke_test(*in_shell(command, prefix + server_args), merged_env, opts.test_timeout)
        if not smoke.ok:
            outside = _client_fills_in(entry)
            if smoke.timed_out:
                details.append("locked, but not confirmed: it was still running without an answer. It may be "
                               "waiting for a sign-in; --timeout gives it longer")
            elif outside:
                details.append(f"locked, but not confirmed: it uses {outside}, which only your MCP client "
                               "fills in, so check it there")
            else:
                return Outcome(entry.name, "not-locked", "the locked copy doesn't start, so the config and "
                               "lock were left as they were", _start_hints(
                                   entry.name, [] if opts.allow_scripts else scripts), smoke)
    _write_lock_files(sdir, files)
    if scripts and not opts.allow_scripts:
        details.append("install scripts were skipped for: " + ", ".join(scripts) + ". If the server needs "
                       "them (a native module or a downloaded binary), lock again with --allow-scripts"
                       + ("" if opts.test else "; without --no-test, lock checks whether it starts without them"))
    rec.update({
        "package": root, "version": version, "program": prog,
        "lock_files": sorted(files), "lock_sha256": lsha, "packages": len(pkgs),
        "allow_scripts": uses_scripts(kind, opts.allow_scripts), "install_scripts": scripts,
        "launch": {"command": command, "prefix": prefix},
    })
    rec.pop("script_outputs", None)
    if got is not None:
        rec["script_outputs"] = _with_platform(pinned, got)
        details.extend(_script_notes(got))
    if opts.mode == "run":
        rcmd, rargs = _run_mode_command(index, entry.name, opts.portable)
        new_command, new_args = in_shell(rcmd, rargs + server_args)
        rec["portable"] = opts.portable
        if ephemeral_python(sys.executable) and not opts.portable:
            details.append("this copy of mcp-deepfreeze runs from a temporary cache; install it for good "
                           "(uv tool install / pipx install) before using --mode run")
    else:
        rec.update({"store": str(target), "tree_sha256": tsha})
        new_command, new_args = in_shell(command, prefix + server_args)
    if relock and "env_before" in (old.get("original") or {}):
        rec["original"]["env_before"] = old["original"]["env_before"]
    elif move_env:
        raw_env = entry.raw.get("env") if isinstance(entry.raw, dict) and isinstance(entry.raw.get("env"), dict) else None
        rec["original"]["env_before"] = {
            "present": raw_env is not None,
            "replaced": {k: raw_env[k] for k in move_env if raw_env is not None and k in raw_env},
            "added": [k for k in move_env if raw_env is None or k not in raw_env],
        }
    rec["frozen"] = {"command": new_command, "prefix": new_args[: len(new_args) - len(server_args)]}
    index.servers[entry.name] = rec
    cfg.set_launch(entry.name, new_command, new_args)
    if move_env:
        cfg.set_env(entry.name, merged_env)
    return Outcome(entry.name, "locked", summary, details, smoke)


# ---------------------------------------------------------------- verify --

def verify_server(cfg: ClientConfig, index: LockIndex, name: str, deep: bool = True) -> Outcome:
    rec = index.servers.get(name)
    entry = cfg.get(name)
    if entry is None:
        return Outcome(name, "problem", "the lock has this server but the config no longer does")
    if rec is None:
        spec = parse(entry.command, entry.args, entry.raw)
        if spec.lockable:
            pin = "version pinned, dependency tree floats" if spec.pinned else "nothing pinned"
            if spec.kind == DOCKER:
                pin = "tag can move" if not spec.pinned else "digest pinned by hand"
            return Outcome(name, "problem" if not (spec.kind == DOCKER and spec.pinned) else "ok",
                           f"not frozen ({spec.runner}, {pin})")
        if spec.kind == FLOATING:
            return Outcome(name, "problem", spec.note)
        if spec.kind == FROZEN:
            return Outcome(name, "problem", "runs a frozen copy but this lock has no record of it")
        return Outcome(name, "ok", f"not lockable: {spec.note}")
    problems: List[str] = []
    kind = rec["kind"]
    if kind == DOCKER:
        if rec["image"] not in entry.args:
            problems.append(f"the config no longer runs the pinned image {rec['image']}")
        return Outcome(name, "problem" if problems else "ok",
                       problems[0] if problems else f"image pinned to {rec['digest'][:19]}...", problems[1:])
    frozen = rec["frozen"]
    if entry.command != frozen["command"] or entry.args[: len(frozen["prefix"])] != frozen["prefix"]:
        problems.append("the config no longer starts the frozen copy (was it edited or reset by the app?)")
    sdir = index.server_dir(name)
    try:
        files = read_lock_files(sdir, rec["lock_files"])
        if lock_digest(files) != rec["lock_sha256"]:
            problems.append(f"the lock files in {sdir} were changed after locking")
    except FreezeError as e:
        problems.append(str(e))
    target = rec_store_path(rec)
    marker = read_marker(target)
    notes: List[str] = []
    if marker is not None and marker.get("scripts"):
        got = marker["scripts"]
        problems.extend(script_mismatch(rec.get("script_outputs"), got))
        if got["platform"] not in (rec.get("script_outputs") or {}):
            notes.append(f"what its install scripts wrote on {got['platform']} isn't pinned in the lock yet; "
                         "run `mcp-deepfreeze lock` to pin it")
    if rec.get("mode") == "run":
        if marker is None:
            return Outcome(name, "problem" if problems else "ok",
                           problems[0] if problems else "locked; installs on first start on this machine",
                           problems[1:])
        expected = marker.get("tree_sha256")
    else:
        expected = rec.get("tree_sha256")
        if marker is None:
            problems.append(f"the installed copy is missing from {target}; run `mcp-deepfreeze lock` again")
    if marker is not None and marker.get("lock_sha256") != rec["lock_sha256"]:
        problems.append(f"the installed copy in {target} doesn't match the lock")
    elif marker is not None and deep:
        now = tree_manifest(target)
        if manifest_digest(now) != expected:
            problems.append(f"files in the installed copy at {target} were changed after install")
            if marker.get("tree_sha256") == expected and isinstance(marker.get("files"), dict):
                problems.extend(manifest_changes(marker["files"], now))
    if problems:
        return Outcome(name, "problem", problems[0], problems[1:] + notes)
    return Outcome(name, "ok", f"{rec.get('package')}@{rec.get('version')}, {rec.get('packages')} packages, unchanged",
                   notes)


# ---------------------------------------------------------------- update --

def diff_packages(old: Dict[str, str], new: Dict[str, str]) -> Tuple[List[str], List[str], List[str]]:
    """Return (changed, added, removed) lines."""
    def by_name(m: Dict[str, str]) -> Dict[str, List[str]]:
        out: Dict[str, List[str]] = {}
        for k, v in m.items():
            n = k.rsplit("node_modules/", 1)[-1]
            out.setdefault(n, []).append(v)
        return {k: sorted(set(v)) for k, v in out.items()}
    o, n = by_name(old), by_name(new)
    changed, added, removed = [], [], []
    for name in sorted(set(o) | set(n)):
        a, b = o.get(name), n.get(name)
        if a is None:
            added.append(f"{name} {', '.join(b)}")
        elif b is None:
            removed.append(f"{name} {', '.join(a)}")
        elif a != b:
            changed.append(f"{name} {', '.join(a)} -> {', '.join(b)}")
    return changed, added, removed


def update_server(cfg: ClientConfig, index: LockIndex, name: str, opts: Options, apply: bool) -> Outcome:
    rec = index.servers.get(name)
    entry = cfg.get(name)
    if rec is None or entry is None:
        return Outcome(name, "skipped", "not frozen yet; use `lock` first")
    spec = parse(rec["original"]["command"], list(rec["original"]["args"]))
    if opts.cooldown is None:
        opts = Options(**{**opts.__dict__, "cooldown": rec.get("cooldown")})
    if rec["kind"] == DOCKER:
        pinned, digest = docker.resolve(spec.packages[0])
        if digest == rec["digest"]:
            return Outcome(name, "unchanged", "the tag still points at the pinned image")
        if not apply:
            return Outcome(name, "would-update", f"tag now points at {digest[:19]}... (was {rec['digest'][:19]}...)")
        args = [pinned if a == rec["image"] else a for a in entry.args]
        rec.update({"image": pinned, "digest": digest, "locked_at": iso(utc_now())})
        cfg.set_launch(name, entry.command, args)
        return Outcome(name, "locked", f"image now pinned to {digest[:19]}...")
    old_files = read_lock_files(index.server_dir(name), rec["lock_files"])
    new_files = _resolve(rec["kind"], spec, name, _before(opts.cooldown, opts.as_of))
    if lock_digest(new_files) == rec["lock_sha256"]:
        return Outcome(name, "unchanged", "nothing newer to lock")
    changed, added, removed = diff_packages(package_map(rec["kind"], old_files), package_map(rec["kind"], new_files))
    details = [f"~ {c}" for c in changed] + [f"+ {a}" for a in added] + [f"- {r}" for r in removed]
    msg = f"{len(changed)} changed, {len(added)} added, {len(removed)} removed"
    if not apply:
        return Outcome(name, "would-update", msg, details)
    # keep the server arguments the person may have edited since locking
    relock_entry = original_entry(rec, entry)
    lopts = Options(**{**opts.__dict__, "mode": rec.get("mode", "direct"),
                       "allow_scripts": rec.get("allow_scripts", False),
                       "portable": rec.get("portable", False)})
    out = lock_server(cfg, index, relock_entry, lopts, files=new_files)
    out.message = msg + "; " + out.message
    out.details = details + out.details
    return out


# --------------------------------------------------------------- restore --

def restore_server(cfg: ClientConfig, index: LockIndex, name: str) -> Outcome:
    rec = index.servers.get(name)
    entry = cfg.get(name)
    if rec is None or entry is None:
        return Outcome(name, "skipped", "not frozen")
    if rec["kind"] == DOCKER:
        args = [docker.unpin(a) if a == rec["image"] else a for a in entry.args]
        cfg.set_launch(name, entry.command, args)
    else:
        ocmd, oargs = rec["original"]["command"], rec["original"]["args"]
        spec = parse(ocmd, oargs)
        tail = entry.args[len(rec["frozen"]["prefix"]):] if entry.command == rec["frozen"]["command"] else spec.args
        cfg.set_launch(name, ocmd, rewrite_original_args(ocmd, oargs, spec, list(tail)))
        env_before = rec["original"].get("env_before")
        if env_before is not None:
            cur = dict(entry.env)
            for k in env_before.get("added", []):
                cur.pop(k, None)
            for k, v in (env_before.get("replaced") or {}).items():
                cur[k] = v
            cfg.set_env(name, cur if (cur or env_before.get("present")) else None)
    del index.servers[name]
    sdir = index.server_dir(name)
    if sdir.exists():
        shutil.rmtree(sdir)
    return Outcome(name, "restored", f"back to {rec['original']['command']} {' '.join(rec['original']['args'][:3])}")


# ------------------------------------------------------------------- run --

def run_locked(index_path: Path, name: str, server_args: List[str], check: bool = True) -> Tuple[str, List[str]]:
    """Make sure the locked copy is installed and untouched; return the command to exec."""
    index_path = Path(index_path)
    if not index_path.is_absolute() and not index_path.is_file():
        root = os.environ.get("MCP_DEEPFREEZE_ROOT")
        if root and (Path(root) / index_path).is_file():
            index_path = Path(root) / index_path
    if not index_path.is_file():
        raise FreezeError(f"Lock not found: {index_path} (the client may start servers in another folder; "
                          "set MCP_DEEPFREEZE_ROOT to the project folder)")
    index_path = index_path.resolve()
    data = json.loads(index_path.read_text(encoding="utf-8"))
    rec = data.get("servers", {}).get(name)
    if not rec:
        raise FreezeError(f"{index_path} has no server called '{name}'")
    stem = index_path.name[: -len(".lock.json")]
    sdir = index_path.parent / stem / slug(name)
    files = read_lock_files(sdir, rec["lock_files"])
    lsha = lock_digest(files)
    if lsha != rec["lock_sha256"]:
        raise FreezeError(f"the lock files in {sdir} don't match {index_path.name}; refusing to start")
    spec = parse(rec["original"]["command"], rec["original"]["args"])
    log = lambda m: print(f"mcp-deepfreeze: {m}", file=sys.stderr)  # noqa: E731
    target, tsha, got = ensure_installed(rec["kind"], sdir, lsha, spec, rec.get("allow_scripts", False), log,
                                         rec.get("script_outputs"))
    if got is not None and got["platform"] not in (rec.get("script_outputs") or {}):
        log(f"what the install scripts wrote on {got['platform']} isn't pinned in {index_path.name} yet; "
            "run `mcp-deepfreeze lock` to pin it")
    if check and tree_digest(target) != tsha:
        raise FreezeError(f"files in {target} changed after install; refusing to start. "
                          f"Delete that folder to reinstall it from the lock.")
    command, prefix, _ = entry_command(rec["kind"], spec, target, files, rec["original"]["command"])
    return command, prefix + list(server_args)


# ---------------------------------------------------------------- status --

def status_rows(cfg: ClientConfig, index: LockIndex) -> List[Tuple[str, str, str]]:
    rows = []
    for e in cfg.servers():
        spec = parse(e.command, e.args, e.raw)
        rec = index.servers.get(e.name)
        if rec:
            v = verify_server(cfg, index, e.name, deep=False)
            state = "frozen" if v.status == "ok" else "drifted"
            what = (f"{rec.get('package')}@{rec.get('version')} ({rec.get('packages')} packages)"
                    if rec["kind"] != DOCKER else rec["image"])
            rows.append((e.name, state, what if state == "frozen" else v.message))
        elif spec.lockable:
            if spec.kind == DOCKER:
                rows.append((e.name, "pinned" if spec.pinned else "floating",
                             spec.packages[0] + ("" if spec.pinned else " (tag can move)")))
            else:
                rows.append((e.name, "floating", f"{spec.runner} {' '.join(spec.packages)} "
                             + ("(version pinned, dependencies float)" if spec.pinned else "(nothing pinned)")))
        elif spec.kind == FROZEN:
            rows.append((e.name, "drifted", "runs a frozen copy this lock doesn't know"))
        else:
            rows.append((e.name, spec.kind, spec.note))
    return rows


def gc(indexes: List[LockIndex], apply: bool) -> List[Path]:
    keep = set()
    for ix in indexes:
        for rec in ix.servers.values():
            if rec.get("lock_sha256"):
                keep.add(rec_store_path(rec).name)
    root = data_home() / "store"
    unused = [p for p in sorted(root.iterdir()) if p.is_dir() and p.name not in keep] if root.is_dir() else []
    if apply:
        for p in unused:
            shutil.rmtree(p, ignore_errors=True)
    return unused
