"""Read an MCP server's launch command and work out what it downloads.

A launch is a command plus its arguments, as written in a client config.
This module never runs anything. It only classifies the launch:

* npm runners: npx, npm exec / npm x, pnpm dlx / pnpx, yarn dlx, bunx
* Python runners: uvx, uv tool run, pipx run
* containers: docker run / podman run
* unsupported downloading runners: deno run npm:, go run module@version, uv run --with
* everything else: a local program (nothing to lock) or unknown
"""

from __future__ import annotations

import os
import re
import shlex
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

NPM, PYTHON, DOCKER = "npm", "python", "docker"
FROZEN, LOCAL, REMOTE, UNKNOWN = "frozen", "local", "remote", "unknown"
FLOATING = "floating"
LOCKABLE = (NPM, PYTHON, DOCKER)


@dataclass
class LaunchSpec:
    kind: str
    runner: str = ""
    packages: List[str] = field(default_factory=list)  # npm specs or Python requirements
    command: Optional[str] = None  # the program to start, when it isn't the package's default
    args: List[str] = field(default_factory=list)  # arguments passed on to the server
    options: Dict[str, object] = field(default_factory=dict)
    pinned: bool = False  # the top-level version is exact (the tree may still float)
    note: str = ""
    env: Dict[str, str] = field(default_factory=dict)  # variables set by an env/shell wrapper

    @property
    def lockable(self) -> bool:
        return self.kind in LOCKABLE


def _base(cmd: str) -> str:
    name = os.path.basename(cmd.replace("\\", "/")).lower()
    for ext in (".cmd", ".exe", ".bat", ".ps1"):
        if name.endswith(ext):
            name = name[: -len(ext)]
    return name


_POSIX_SHELLS = {"sh", "bash", "zsh", "dash", "ash", "ksh"}
_SHELL_VALUE_OPTS = {"-o", "+o", "-O", "+O", "--rcfile", "--init-file"}
_ENV_ASSIGN = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)=(.*)\Z", re.DOTALL)
_RAW_ENV_PREFIX = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_ENV_COMPLEX_FLAGS = {
    "-i", "--ignore-environment", "-u", "--unset", "-C", "--chdir",
    "-S", "--split-string", "-P", "--default-path", "-a", "--argv0",
}
_SHELL_OPERATORS = {"|", "&", ";", "<", ">", "(", ")", "`", "$", "{", "}"}
_MAX_UNWRAP_DEPTH = 8
# `bash -lc 'exec "$0" "$@"' node server.js --flag` runs the words after the
# script as they are, so a login shell can stay around a frozen command.
_RUN_ARGV = '"$0" "$@"'


def _split_simple_shell_raw(text: str) -> Tuple[Optional[List[str]], Optional[List[str]], str]:
    """Split a simple POSIX shell command into (decoded_tokens, raw_tokens, reason)."""
    s = text.strip()
    if not s:
        return [], [], ""
    tokens: List[str] = []
    raw_tokens: List[str] = []
    cur: List[str] = []
    raw_start: Optional[int] = None
    in_single = False
    in_double = False
    in_token = False
    i, n = 0, len(s)
    while i < n:
        ch = s[i]
        if in_single:
            if ch == "'":
                in_single = False
            else:
                cur.append(ch)
            i += 1
            continue
        if in_double:
            if ch == '"':
                in_double = False
                i += 1
                continue
            if ch == "\\":
                if i + 1 >= n:
                    return None, None, "trailing backslash"
                nxt = s[i + 1]
                if nxt == "\n":
                    i += 2
                    continue
                if nxt in ('"', "\\", "$", "`"):
                    cur.append(nxt)
                else:
                    cur.append("\\")
                    cur.append(nxt)
                i += 2
                continue
            if ch in ("$", "`"):
                return None, None, "uses shell expansion"
            cur.append(ch)
            i += 1
            continue
        if ch == "'":
            if not in_token:
                raw_start = i
            in_single = True
            in_token = True
        elif ch == '"':
            if not in_token:
                raw_start = i
            in_double = True
            in_token = True
        elif ch == "\\":
            if i + 1 >= n:
                return None, None, "trailing backslash"
            if s[i + 1] == "\n":
                i += 2
                continue
            if not in_token:
                raw_start = i
            cur.append(s[i + 1])
            in_token = True
            i += 2
            continue
        elif ch in (" ", "\t"):
            if in_token:
                tokens.append("".join(cur))
                raw_tokens.append(s[raw_start:i])
                cur = []
                raw_start = None
                in_token = False
        elif ch in ("\n", "\r"):
            return None, None, "multiple commands"
        elif ch in _SHELL_OPERATORS:
            op = s[i : i + 2] if s[i : i + 2] in ("&&", "||") else ch
            return None, None, f"uses shell syntax: {op}"
        elif ch == "#" and not in_token:
            return None, None, "uses shell comments"
        elif ch == "~" and (
            not in_token
            or (cur and cur[-1] in ("=", ":") and _RAW_ENV_PREFIX.match(s[raw_start:i]) is not None)
        ):
            return None, None, "uses tilde expansion"
        else:
            if not in_token:
                raw_start = i
            cur.append(ch)
            in_token = True
        i += 1
    if in_single or in_double:
        return None, None, "unclosed quote"
    if in_token:
        tokens.append("".join(cur))
        raw_tokens.append(s[raw_start:n])
    return tokens, raw_tokens, ""


def _split_simple_shell(text: str) -> Tuple[Optional[List[str]], str]:
    """Split a single simple POSIX shell command, or report why it is too complex."""
    tokens, _, reason = _split_simple_shell_raw(text)
    return tokens, reason


def _shell_flag_has_c(flag: str) -> Tuple[bool, bool]:
    """Return (has_c, takes_value) for a short POSIX shell option cluster like '-lc' or '+eo'."""
    has_c = False
    for idx, ch in enumerate(flag[1:]):
        if ch in ("o", "O"):
            return has_c, idx == len(flag[1:]) - 1
        if ch == "c":
            has_c = True
    return has_c, False


def _loads_profile(shell: str, flags: List[str]) -> bool:
    """Does this shell read startup files that can set PATH or keys? Login and
    interactive shells do, and zsh always reads ~/.zshenv."""
    if shell == "zsh":
        return True
    for f in flags:
        if f == "--login" or (f.startswith("-") and not f.startswith("--")
                              and re.match(r"-[^oO]*[li]", f)):
            return True
    return False


def _argv_script(text: str) -> Optional[Dict[str, str]]:
    """The variables a `FOO=1 "$0" "$@"` script sets, or None for any other script."""
    if not text.endswith(_RUN_ARGV):
        return None
    head = text[: -len(_RUN_ARGV)]
    tokens, raw_tokens, _ = _split_simple_shell_raw(head)
    if tokens is None or raw_tokens is None or head.rstrip(" \t") == head != "":
        return None
    if tokens[-1:] == ["exec"]:
        tokens, raw_tokens = tokens[:-1], raw_tokens[:-1]
    if not all(_RAW_ENV_PREFIX.match(raw) for raw in raw_tokens):
        return None
    return dict(t.split("=", 1) for t in tokens)  # type: ignore[misc]


def _unwrap(command: str, args: List[str]) -> Tuple[str, List[str], Dict[str, str], Dict[str, object], str]:
    """Look through `cmd /c`, `env VAR=VAL`, and simple POSIX shell `-c` wrappers."""
    env: Dict[str, str] = {}
    arg_offset = 0
    in_shell = False
    shell_nested = False
    shell_index: Optional[int] = None
    top = list(args)
    keep: Optional[List[str]] = None  # the leading args of a shell that loads a profile
    keep_script = False               # its script still has to be written
    script_env: Dict[str, str] = {}   # variables set inside that shell
    move_env: Dict[str, str] = {}     # variables the config's `env` has to carry
    lost_profile = False

    def assign(key: str, value: str) -> None:
        env[key] = value
        (script_env if keep_script else move_env)[key] = value

    for _ in range(_MAX_UNWRAP_DEPTH):
        base = _base(command)
        if base == "cmd" and args and args[0].lower() in ("/c", "/k") and len(args) > 1:
            if not in_shell:
                arg_offset += 2
            command, args = args[1], list(args[2:])
            continue
        if base == "env":
            i, n = 0, len(args)
            while i < n:
                a = args[i]
                if a == "--":
                    i += 1
                    break
                if a == "-":
                    return command, args, env, {}, "started through env with -; lock or check it by hand"
                if a.startswith("-") and len(a) > 1:
                    flag = a.split("=", 1)[0]
                    short_complex = (not a.startswith("--")
                                     and any(f"-{ch}" in _ENV_COMPLEX_FLAGS for ch in a[1:]))
                    if flag in _ENV_COMPLEX_FLAGS or short_complex:
                        return command, args, env, {}, f"started through env with {flag}; lock or check it by hand"
                    return command, args, env, {}, f"started through env with {a}; lock or check it by hand"
                break
            while i < n:
                m = _ENV_ASSIGN.match(args[i])
                if not m:
                    break
                assign(m.group(1), m.group(2))
                i += 1
            if i >= n:
                return command, args, env, {}, "env has no command to run"
            if not in_shell:
                arg_offset += i + 1
            command, args = args[i], list(args[i + 1 :])
            continue
        if base in _POSIX_SHELLS:
            has_c = False
            i, n = 0, len(args)
            while i < n:
                a = args[i]
                if a == "--":
                    i += 1
                    break
                if a in _SHELL_VALUE_OPTS:
                    i += 2
                    continue
                if a.startswith("--"):
                    i += 1
                    continue
                if a.startswith(("-", "+")) and len(a) > 1:
                    found_c, takes_value = _shell_flag_has_c(a)
                    if found_c:
                        has_c = True
                    i += 2 if takes_value else 1
                    continue
                break
            if not has_c:
                break
            if i >= n:
                return command, args, env, {}, f"{base} -c has no command"
            profile = _loads_profile(base, args[:i])
            given = _argv_script(args[i]) if i + 1 < n and not in_shell else None
            if given is not None:
                if profile:
                    keep, move_env = top[: arg_offset + i + 1], {}
                    env.update(given)
                else:
                    for key, value in given.items():
                        assign(key, value)
                arg_offset += i + 2
                command, args = args[i + 1], list(args[i + 2 :])
                continue
            if i + 1 < n:
                return command, args, env, {}, f"started through {base} with extra arguments; check it by hand"
            tokens, raw_tokens, reason = _split_simple_shell_raw(args[i])
            if tokens is None or raw_tokens is None:
                return command, args, env, {}, f"started through {base}; command is too complex to read ({reason})"
            if not tokens:
                return command, args, env, {}, f"{base} -c has no command"
            if profile and not in_shell:
                keep, keep_script, move_env = top[: arg_offset + i], True, {}
            elif profile and not keep_script:
                lost_profile = True
            j = 0
            while j < len(tokens):
                if not _RAW_ENV_PREFIX.match(raw_tokens[j]):
                    break
                m = _ENV_ASSIGN.match(tokens[j])
                if not m:
                    break
                assign(m.group(1), m.group(2))
                j += 1
            if j < len(tokens) and tokens[j] == "exec":
                j += 1
                if j < len(tokens) and tokens[j] == "--":
                    j += 1
                if j < len(tokens) and tokens[j].startswith("-"):
                    return command, args, env, {}, f"started through {base}; exec options are too complex to read"
            if j >= len(tokens):
                return command, args, env, {}, f"{base} -c has no command"
            if tokens[j] == "eval":
                return command, args, env, {}, f"started through {base}; command uses eval and is too complex to read"
            if in_shell:
                shell_nested = True
            else:
                shell_index = arg_offset + i
                in_shell = True
            command, args = tokens[j], tokens[j + 1 :]
            continue
        break
    else:
        return command, args, env, {}, "nested shell/env wrappers are too deep to read"
    meta: Dict[str, object] = {
        "arg_offset": arg_offset,
        "in_shell": in_shell,
        "shell_nested": shell_nested,
        "shell_index": shell_index,
        "move_env": move_env,
        "lost_profile": lost_profile,
    }
    if keep is not None:
        if keep_script:
            assigns = [f"{k}={shlex.quote(v)}" for k, v in script_env.items()]
            keep = keep + [" ".join([*(assigns or ["exec"]), _RUN_ARGV])]
        meta["keep"] = keep
    return command, list(args), env, meta, ""


def rewrite_original_args(command: str, args: List[str], spec: LaunchSpec, tail: List[str]) -> List[str]:
    """Put updated server arguments back into the original argv."""
    if tail == spec.args:
        return list(args)
    if spec.options.get("_shell_nested"):
        return list(args)
    shell_idx = spec.options.get("_shell_index")
    if isinstance(shell_idx, int) and 0 <= shell_idx < len(args):
        tokens, raw_tokens, _ = _split_simple_shell_raw(args[shell_idx])
        if tokens is not None and raw_tokens is not None:
            if spec.args and tokens[-len(spec.args) :] != spec.args:
                return list(args)
            head_len = len(tokens) - len(spec.args) if spec.args else len(tokens)
            out = list(args)
            parts = raw_tokens[:head_len] + [shlex.quote(t) for t in tail]
            out[shell_idx] = " ".join(parts)
            return out
    head = args[: len(args) - len(spec.args)] if spec.args else list(args)
    return head + list(tail)


# ---------------------------------------------------------------- npm ----

_EXACT_SEMVER = re.compile(r"^v?\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?$")
_NPM_NON_REGISTRY = re.compile(r"^(?:git\+|git:|github:|gitlab:|bitbucket:|gist:|https?:|file:|\.|/|~)")


def split_npm_spec(spec: str) -> Tuple[str, str]:
    """'@scope/name@1.2.3' -> ('@scope/name', '1.2.3'); no version -> (name, '')."""
    if _NPM_NON_REGISTRY.match(spec) or (spec.count("/") == 1 and not spec.startswith("@") and "#" in spec):
        return spec, ""
    at = spec.rfind("@")
    if at > 0:
        return spec[:at], spec[at + 1 :]
    return spec, ""


def npm_spec_pinned(spec: str) -> bool:
    name, rng = split_npm_spec(spec)
    if rng:
        return bool(_EXACT_SEMVER.match(rng))
    return bool(re.search(r"#[0-9a-f]{40}$", spec))


_NPX_BOOL = {"-y", "--yes", "--no", "--no-install", "-q", "--quiet", "--silent", "--ignore-existing", "--bun", "-s"}


def _parse_npm_runner(runner: str, args: List[str]) -> LaunchSpec:
    packages: List[str] = []
    options: Dict[str, object] = {}
    i, n = 0, len(args)
    while i < n:
        a = args[i]
        if a == "--":
            i += 1
            break
        if a in ("-c", "--call", "--shell") or a.startswith("--call="):
            return LaunchSpec(UNKNOWN, runner, note=f"{runner} --call runs a shell command; lock it by hand")
        if a in ("-p", "--package"):
            if i + 1 < n:
                packages.append(args[i + 1])
            i += 2
            continue
        if a.startswith("--package="):
            packages.append(a.split("=", 1)[1])
            i += 1
            continue
        if a == "--registry" and i + 1 < n:
            options["registry"] = args[i + 1]
            i += 2
            continue
        if a.startswith("--registry="):
            options["registry"] = a.split("=", 1)[1]
            i += 1
            continue
        if a == "--bun":
            options["bun"] = True
        if a.startswith("-"):
            i += 1
            continue
        break
    if i >= n:
        if packages:  # `npx -p pkg` with no command: the package's own bin
            return LaunchSpec(NPM, runner, packages, None, [], options, all(npm_spec_pinned(p) for p in packages))
        return LaunchSpec(UNKNOWN, runner, note=f"{runner} has no package to run")
    positional, rest = args[i], list(args[i + 1 :])
    if rest[:1] == ["--"]:
        rest = rest[1:]
    if packages:
        command: Optional[str] = positional
    else:
        packages = [positional]
        command = None
    if any(_npm_local(p) for p in packages):
        return LaunchSpec(LOCAL, runner, note="runs a package from a local folder or file; nothing to lock from a registry")
    pinned = all(npm_spec_pinned(p) for p in packages)
    return LaunchSpec(NPM, runner, packages, command, rest, options, pinned)


def _npm_local(spec: str) -> bool:
    return (spec.startswith((".", "/", "~", "\\", "file:"))
            or bool(re.match(r"^[A-Za-z]:[\\/]", spec))
            or (spec.endswith((".tgz", ".tar.gz")) and not spec.startswith(("http:", "https:"))))


# ------------------------------------------------------------- Python ----

_UV_VALUE = {
    "--from", "--with", "-w", "--with-editable", "--with-requirements", "--python", "-p",
    "--index", "--index-url", "-i", "--default-index", "--extra-index-url", "--find-links", "-f",
    "--prerelease", "--resolution", "--directory", "--project", "--config-file", "--cache-dir",
    "--exclude-newer", "--constraints", "--constraint", "-c", "--overrides", "--python-preference",
    "--env-file", "--color", "--keyring-provider", "--index-strategy", "--link-mode",
    "--refresh-package", "--reinstall-package", "--upgrade-package", "-P", "--no-binary-package",
    "--only-binary-package", "--no-build-package", "--allow-insecure-host", "--build-constraints",
    "--torch-backend",
}
_UV_INDEX_FLAGS = {"--index", "--index-url", "-i", "--default-index", "--extra-index-url", "--find-links", "-f"}
_PIPX_VALUE = {"--spec", "--python", "--index-url", "-i", "--pip-args", "--fetch-python"}
_PEP508_NAME = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*)(\[[^\]]*\])?")


def looks_like_path(value: str) -> bool:
    return (
        value.startswith((".", "/", "~", "\\"))
        or bool(re.match(r"^[A-Za-z]:[\\/]", value))
        or value.startswith("file:")
        or value.endswith((".whl", ".tar.gz", ".zip")) and not value.startswith(("http:", "https:"))
    )


def python_requirement(spec: str) -> str:
    """uvx style 'pkg@1.2' / 'pkg[x]@latest' -> pip style 'pkg==1.2' / 'pkg[x]'."""
    s = spec.strip()
    if "://" in s or s.startswith("git+") or " @ " in s:
        return s
    m = _PEP508_NAME.match(s)
    if m and s[m.end() : m.end() + 1] == "@":
        ver = s[m.end() + 1 :]
        base = s[: m.end()]
        return base if ver in ("", "latest") else f"{base}=={ver}"
    return s


def requirement_name(req: str) -> str:
    """The distribution name from a requirement, or '' for direct URLs without one."""
    s = req.strip()
    if " @ " in s:
        return s.split(" @ ", 1)[0].split("[", 1)[0].strip()
    if "://" in s or s.startswith("git+"):
        m = re.search(r"#egg=([A-Za-z0-9._-]+)", s)
        if m:
            return m.group(1)
        tail = s.rstrip("/").split("/")[-1].split("@")[0]
        return re.sub(r"\.git$", "", tail)
    m = _PEP508_NAME.match(s)
    return m.group(1) if m else s


def python_requirement_pinned(req: str) -> bool:
    if "://" in req or req.startswith("git+"):
        return bool(re.search(r"@[0-9a-f]{40}", req))
    return bool(re.search(r"===?\s*[0-9][^,;*]*$", req.split(";")[0].strip()))


def _parse_uvx(runner: str, args: List[str]) -> LaunchSpec:
    options: Dict[str, object] = {"index": []}
    from_req: Optional[str] = None
    withs: List[str] = []
    i, n = 0, len(args)
    while i < n:
        a = args[i]
        if a == "--":
            i += 1
            break
        flag, eq, val = a.partition("=")
        if flag in _UV_VALUE:
            if not eq:
                if i + 1 >= n:
                    break
                val = args[i + 1]
                i += 2
            else:
                i += 1
            if flag == "--from":
                from_req = val
            elif flag in ("--with", "-w"):
                withs.extend(v.strip() for v in val.split(",") if v.strip())
            elif flag in ("--python", "-p"):
                options["python"] = val
            elif flag in _UV_INDEX_FLAGS:
                options["index"].append((flag if flag not in ("-i", "-f") else {"-i": "--index-url", "-f": "--find-links"}[flag], val))
            elif flag in ("--with-requirements", "--with-editable", "--directory", "--project"):
                return LaunchSpec(LOCAL, runner, note=f"uses local files ({flag}); nothing to lock from a registry")
            elif flag == "--prerelease":
                options["prerelease"] = val
            continue
        if a == "--no-index":
            options["no_index"] = True
        if a.startswith("-"):
            i += 1
            continue
        break
    if i >= n:
        return LaunchSpec(UNKNOWN, runner, note="no program to run")
    positional, rest = args[i], list(args[i + 1 :])
    if from_req is not None:
        main = from_req
        command = positional
    else:
        main = positional
        command = None
    if looks_like_path(main):
        return LaunchSpec(LOCAL, runner, note="runs a local folder or file; nothing to lock from a registry")
    req = python_requirement(main)
    if command is None:
        command = requirement_name(req)
    reqs = [req] + [python_requirement(w) for w in withs]
    return LaunchSpec(PYTHON, runner, reqs, command, rest, options, python_requirement_pinned(req))


def _parse_pipx(args: List[str]) -> LaunchSpec:
    options: Dict[str, object] = {"index": []}
    spec: Optional[str] = None
    i, n = 0, len(args)
    while i < n:
        a = args[i]
        if a == "--":
            i += 1
            break
        flag, eq, val = a.partition("=")
        if flag in _PIPX_VALUE:
            if not eq:
                if i + 1 >= n:
                    break
                val = args[i + 1]
                i += 2
            else:
                i += 1
            if flag == "--spec":
                spec = val
            elif flag == "--python":
                options["python"] = val
            elif flag in ("--index-url", "-i"):
                options["index"].append(("--index-url", val))
            continue
        if a.startswith("-"):
            i += 1
            continue
        break
    if i >= n:
        return LaunchSpec(UNKNOWN, "pipx run", note="no program to run")
    positional, rest = args[i], list(args[i + 1 :])
    main = spec if spec is not None else positional
    if looks_like_path(main):
        return LaunchSpec(LOCAL, "pipx run", note="runs a local folder or file; nothing to lock from a registry")
    req = python_requirement(main)
    command = positional if spec is not None else requirement_name(req)
    return LaunchSpec(PYTHON, "pipx run", [req], command, rest, options, python_requirement_pinned(req))


# ------------------------------------------------------------- Docker ----

_DOCKER_VALUE = {
    "-e", "--env", "--env-file", "-v", "--volume", "--mount", "-p", "--publish", "--name", "--network",
    "--net", "-w", "--workdir", "-u", "--user", "--entrypoint", "--platform", "-l", "--label",
    "--label-file", "--add-host", "--cap-add", "--cap-drop", "--cpus", "-m", "--memory", "--pull",
    "--restart", "--security-opt", "--tmpfs", "--ulimit", "--device", "--dns", "--dns-search",
    "--dns-option", "--hostname", "-h", "--ipc", "--pid", "--runtime", "--shm-size", "--stop-signal",
    "--stop-timeout", "--gpus", "--log-driver", "--log-opt", "--group-add", "--health-cmd",
    "--health-interval", "--health-retries", "--health-timeout", "--health-start-period", "--cidfile",
    "--link", "--expose", "--annotation", "--userns", "--uts", "--volumes-from", "--mac-address",
    "--ip", "--ip6", "--memory-swap", "--memory-reservation", "--cpu-shares", "-c", "--cpuset-cpus",
    "--cpuset-mems", "--cgroupns", "--cgroup-parent", "--isolation", "--kernel-memory",
    "--oom-score-adj", "--pids-limit", "--storage-opt", "--sysctl", "--attach", "-a",
    "--blkio-weight", "--device-read-bps", "--device-write-bps", "--network-alias",
    "--detach-keys", "--domainname", "--init-path",
}


def split_image(image: str) -> Tuple[str, str, str, str]:
    """'ghcr.io/o/r:1@sha256:..' -> (registry, repository, tag, digest), with Docker Hub defaults."""
    digest = ""
    if "@" in image:
        image, digest = image.split("@", 1)
    first, _, rest = image.partition("/")
    if rest and ("." in first or ":" in first or first == "localhost"):
        registry, remainder = first, rest
    else:
        registry, remainder = "docker.io", image
    tag = ""
    slash = remainder.rfind("/")
    colon = remainder.rfind(":")
    if colon > slash:
        remainder, tag = remainder[:colon], remainder[colon + 1 :]
    if registry == "docker.io" and "/" not in remainder:
        remainder = "library/" + remainder
    return registry, remainder, tag or ("" if digest else "latest"), digest


def _parse_docker(runner: str, args: List[str], image_offset: int = 0, in_shell: bool = False) -> LaunchSpec:
    if not args or args[0] not in ("run", "container"):
        return LaunchSpec(UNKNOWN, runner, note=f"{runner} without 'run'")
    start = 1
    if args[0] == "container":
        if len(args) < 2 or args[1] != "run":
            return LaunchSpec(UNKNOWN, runner, note=f"{runner} without 'run'")
        start = 2
    i, n = start, len(args)
    while i < n:
        a = args[i]
        if a == "--":
            i += 1
            break
        flag, eq, _ = a.partition("=")
        if flag in _DOCKER_VALUE:
            i += 1 if eq else 2
            continue
        if a.startswith("-"):
            i += 1
            continue
        break
    if i >= n:
        return LaunchSpec(UNKNOWN, runner, note="no image found")
    image = args[i]
    image_index: Optional[int] = None if in_shell else image_offset + i
    return LaunchSpec(
        DOCKER, runner, [image], None, list(args[i + 1 :]),
        {"image_index": image_index}, pinned="@sha256:" in image,
    )


# --------------------------------------------------------------- entry ----

FROZEN_MARKERS = ("mcp-deepfreeze", "mcp_deepfreeze")


def _in_store(text: str) -> bool:
    from .util import data_home  # late import keeps this module free of side effects

    store = str(data_home() / "store").replace("\\", "/")
    return text.replace("\\", "/").startswith(store)


def _run_target(args: List[str], value_flags: set) -> str:
    """Return the first run operand; do not inspect script arguments."""
    i = 0
    while i < len(args):
        arg = args[i]
        if arg == "--":
            return args[i + 1] if i + 1 < len(args) else ""
        if not arg.startswith("-"):
            return arg
        flag, eq, _ = arg.partition("=")
        i += 2 if flag in value_flags and not eq else 1
    return ""


def _uv_run_downloads(args: List[str]) -> bool:
    i = 0
    while i < len(args):
        arg = args[i]
        if arg == "--" or not arg.startswith("-"):
            break
        flag, eq, _ = arg.partition("=")
        if flag in ("--with", "-w", "--with-editable", "--with-requirements"):
            return True
        i += 2 if flag in _UV_VALUE and not eq else 1
    return False


def _unsupported_runner(runner: str) -> LaunchSpec:
    return LaunchSpec(FLOATING, runner,
                      note=f"{runner} can download code; locking this runner is not supported yet")


def parse(command: str, args: Optional[List[str]] = None, entry: Optional[dict] = None) -> LaunchSpec:
    """Classify one server's launch command."""
    args = [str(a) for a in (args or [])]
    if entry is not None and (entry.get("url") or entry.get("serverUrl") or entry.get("httpUrl")
                              or str(entry.get("type", "")).lower() in ("http", "sse", "streamable-http", "streamablehttp")):
        return LaunchSpec(REMOTE, note="remote server; it runs elsewhere")
    if not command:
        return LaunchSpec(UNKNOWN, note="no command")
    command, args, env, meta, err = _unwrap(command, args)
    if err:
        return LaunchSpec(UNKNOWN, _base(command), note=err)

    def _finish(spec: LaunchSpec) -> LaunchSpec:
        if env:
            spec.env = dict(env)
        if meta.get("in_shell") and meta.get("shell_index") is not None:
            spec.options["_shell_index"] = meta["shell_index"]
        if meta.get("shell_nested"):
            spec.options["_shell_nested"] = True
        if meta.get("keep") is not None:
            spec.options["_keep"] = meta["keep"]
        if meta.get("lost_profile"):
            spec.options["_lost_profile"] = True
        if env:
            spec.options["_move_env"] = meta["move_env"]
        return spec

    joined = " ".join([command, *args]).replace("\\", "/")
    if any(m in joined for m in FROZEN_MARKERS) or any(_in_store(x) for x in [command, *args[:1]]):
        return _finish(LaunchSpec(FROZEN, note="already runs a frozen copy"))
    base = _base(command)
    if base == "npx":
        return _finish(_parse_npm_runner("npx", args))
    if base == "bunx":
        return _finish(_parse_npm_runner("bunx", args))
    if base == "bun" and args[:1] == ["x"]:
        return _finish(_parse_npm_runner("bunx", args[1:]))
    if base == "pnpx":
        return _finish(_parse_npm_runner("pnpm dlx", args))
    if base == "npm" and args[:1] and args[0] in ("exec", "x"):
        return _finish(_parse_npm_runner("npm exec", args[1:]))
    if base == "pnpm" and args[:1] == ["dlx"]:
        return _finish(_parse_npm_runner("pnpm dlx", args[1:]))
    if base == "yarn" and args[:1] == ["dlx"]:
        return _finish(_parse_npm_runner("yarn dlx", args[1:]))
    if base == "uvx":
        return _finish(_parse_uvx("uvx", args))
    if base == "uv" and args[:2] == ["tool", "run"]:
        return _finish(_parse_uvx("uv tool run", args[2:]))
    if base == "uv" and args[:1] == ["run"]:
        if _uv_run_downloads(args[1:]):
            return _finish(_unsupported_runner("uv run --with"))
        return _finish(LaunchSpec(LOCAL, "uv run", note="uv run uses the local project's own lock file"))
    if base == "pipx" and args[:1] == ["run"]:
        return _finish(_parse_pipx(args[1:]))
    if base in ("docker", "podman"):
        return _finish(_parse_docker(base, args, int(meta["arg_offset"]), bool(meta["in_shell"])))
    if base == "deno" and args[:1] == ["run"]:
        target = _run_target(args[1:], {"--config", "-c", "--import-map", "--lock", "--location",
                                       "--cert", "--env-file", "--seed", "--v8-flags"})
        if target.startswith("npm:"):
            return _finish(_unsupported_runner("deno run npm:"))
    if base == "go" and args[:1] == ["run"]:
        target = _run_target(args[1:], {"-exec", "-tags", "-mod", "-modfile", "-overlay",
                                       "-gcflags", "-asmflags", "-ldflags", "-p", "-pkgdir"})
        if "@" in target and not target.startswith((".", "/", "\\")):
            return _finish(_unsupported_runner("go run module@version"))
    if base in ("node", "python", "python3", "deno", "bun", "java", "go"):
        return _finish(LaunchSpec(LOCAL, base, note="runs local code; nothing is downloaded at start"))
    return _finish(LaunchSpec(LOCAL, base, note="runs a program already on this computer"))
