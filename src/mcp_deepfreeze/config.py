"""Read and write MCP client config files.

Supported shapes:

* ``{"mcpServers": {name: {command, args, env}}}`` - Claude Desktop, Claude Code
  (.mcp.json and ~/.claude.json), Cursor, Windsurf, Gemini CLI, Cline and others
* ``{"servers": {...}}`` - VS Code mcp.json
* ``{"mcp": {"servers": {...}}}`` - VS Code settings.json
* ``{"context_servers": {name: {"command": {"path", "args"}}}}`` - Zed (both shapes)
* ``[mcp_servers.<name>]`` tables in TOML - OpenAI Codex config.toml

JSON files are rewritten with the same indentation. Files with comments
(JSONC) are read but never rewritten, because that would drop the comments;
the tool prints the new entries instead.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Iterator, List, Optional, Tuple, Union

from .util import FreezeError, IS_WINDOWS


@dataclass
class ServerEntry:
    name: str
    command: str
    args: List[str]
    env: Dict[str, str]
    raw: dict


def strip_jsonc(text: str) -> str:
    """Remove // and /* */ comments and trailing commas, leaving strings alone."""
    out = []
    i, n = 0, len(text)
    in_str = False
    while i < n:
        c = text[i]
        if in_str:
            out.append(c)
            if c == "\\" and i + 1 < n:
                out.append(text[i + 1])
                i += 2
                continue
            if c == '"':
                in_str = False
            i += 1
            continue
        if c == '"':
            in_str = True
            out.append(c)
            i += 1
        elif text.startswith("//", i):
            j = text.find("\n", i)
            i = n if j < 0 else j
        elif text.startswith("/*", i):
            j = text.find("*/", i + 2)
            i = n if j < 0 else j + 2
        else:
            out.append(c)
            i += 1
    cleaned = "".join(out)
    return re.sub(r",(\s*[}\]])", r"\1", cleaned)


class ClientConfig:
    """One config file and the servers in it."""

    def __init__(self, path: Path):
        self.path = Path(path).expanduser()
        if not self.path.is_file():
            raise FreezeError(f"Config file not found: {self.path}")
        self.text = self.path.read_text(encoding="utf-8-sig")
        self.is_toml = self.path.suffix.lower() == ".toml"
        self.is_jsonc = False
        self.data: dict = {}
        if self.is_toml:
            self._load_toml()
        else:
            self._load_json()
        self._dirty = False

    # ------------------------------------------------------------ load --
    def _load_json(self) -> None:
        if not self.text.strip():
            self.data = {}
            return
        try:
            self.data = json.loads(self.text)
        except json.JSONDecodeError:
            try:
                self.data = json.loads(strip_jsonc(self.text))
                self.is_jsonc = True
            except json.JSONDecodeError as e:
                raise FreezeError(f"{self.path} is not valid JSON: {e}") from None
        if not isinstance(self.data, dict):
            raise FreezeError(f"{self.path} does not hold a JSON object")

    def _load_toml(self) -> None:
        try:
            import tomllib  # type: ignore[import-not-found]
        except ImportError:  # Python < 3.11
            raise FreezeError("Reading TOML configs (Codex) needs Python 3.11 or newer.") from None
        try:
            self.data = tomllib.loads(self.text)
        except Exception as e:  # tomllib.TOMLDecodeError
            raise FreezeError(f"{self.path} is not valid TOML: {e}") from None

    # --------------------------------------------------------- servers --
    def _table(self) -> Tuple[Optional[dict], str]:
        d = self.data
        if self.is_toml:
            return d.get("mcp_servers"), "mcp_servers"
        if isinstance(d.get("mcpServers"), dict):
            return d["mcpServers"], "mcpServers"
        if isinstance(d.get("servers"), dict):
            return d["servers"], "servers"
        if isinstance(d.get("mcp"), dict) and isinstance(d["mcp"].get("servers"), dict):
            return d["mcp"]["servers"], "mcp.servers"
        if isinstance(d.get("context_servers"), dict):
            return d["context_servers"], "context_servers"
        return None, ""

    @property
    def format(self) -> str:
        return self._table()[1] or "none"

    def servers(self) -> Iterator[ServerEntry]:
        table, _ = self._table()
        if not table:
            return
        for name, raw in table.items():
            if not isinstance(raw, dict):
                continue
            cmd = raw.get("command")
            args = raw.get("args") or []
            if isinstance(cmd, dict):  # Zed's older shape
                args = cmd.get("args") or []
                cmd = cmd.get("path")
            env = raw.get("env") or {}
            if isinstance(cmd, list):  # some clients allow ["npx", "-y", ...]
                cmd, args = (cmd[0] if cmd else ""), [*cmd[1:], *args]
            yield ServerEntry(str(name), str(cmd or ""), [str(a) for a in args],
                              {str(k): str(v) for k, v in env.items()} if isinstance(env, dict) else {}, raw)

    def get(self, name: str) -> Optional[ServerEntry]:
        for s in self.servers():
            if s.name == name:
                return s
        return None

    def set_launch(self, name: str, command: str, args: List[str]) -> None:
        table, _ = self._table()
        if table is None or name not in table:
            raise FreezeError(f"Server '{name}' is not in {self.path}")
        raw = table[name]
        if isinstance(raw.get("command"), dict):
            raw["command"]["path"] = command
            raw["command"]["args"] = list(args)
        else:
            raw["command"] = command
            raw["args"] = list(args)
        self._dirty = True
        if self.is_toml:
            self.text = toml_set_launch(self.text, name, command, args)

    def set_env(self, name: str, env: Optional[Dict[str, str]]) -> None:
        table, _ = self._table()
        if table is None or name not in table:
            raise FreezeError(f"Server '{name}' is not in {self.path}")
        raw = table[name]
        if env is None:
            raw.pop("env", None)
        else:
            raw["env"] = {str(k): str(v) for k, v in env.items()}
        self._dirty = True
        if self.is_toml:
            self.text = toml_set_env(self.text, name, env)

    # ------------------------------------------------------------ save --
    def can_write(self) -> bool:
        return not self.is_jsonc

    def render_entry(self, name: str) -> str:
        table, _ = self._table()
        return json.dumps({name: table[name]}, indent=2, ensure_ascii=False)

    def save(self, backup: bool = True) -> Optional[Path]:
        """Write changes back. Returns the backup path, if one was made."""
        if not self._dirty:
            return None
        if self.is_jsonc:
            raise FreezeError(
                f"{self.path} has comments, which rewriting would delete. "
                "Paste the new entries printed above into it by hand."
            )
        bak = None
        if backup:
            bak = self.path.with_name(self.path.name + ".before-deepfreeze")
            shutil.copy2(self.path, bak)
        if self.is_toml:
            new_text = self.text
            if sys.version_info >= (3, 11):
                import tomllib

                try:
                    tomllib.loads(new_text)
                except tomllib.TOMLDecodeError as exc:
                    raise FreezeError(f"Refusing to write invalid TOML to {self.path}: {exc}") from exc
        else:
            indent = _detect_indent(self.text)
            new_text = json.dumps(self.data, indent=indent, ensure_ascii=False)
            if self.text.endswith("\n") or not self.text:
                new_text += "\n"
        tmp = self.path.with_name(self.path.name + ".deepfreeze-tmp")
        tmp.write_text(new_text, encoding="utf-8")
        os.replace(tmp, self.path)
        self.text = new_text
        self._dirty = False
        return bak


def _detect_indent(text: str) -> Union[int, str]:
    for line in text.splitlines()[1:]:
        if line.startswith("\t") and line.strip():
            return "\t"
        stripped = line.lstrip(" ")
        if stripped and len(stripped) != len(line):
            return len(line) - len(stripped)
    return 2


# ------------------------------------------------------------ TOML edit --

def _toml_str(s: str) -> str:
    return json.dumps(s, ensure_ascii=False)  # a JSON string is a valid TOML basic string


def _toml_header_names(name: str) -> List[str]:
    bare = re.fullmatch(r"[A-Za-z0-9_-]+", name) is not None
    forms = [f'mcp_servers.{_toml_str(name)}', f"mcp_servers.'{name}'"]
    if bare:
        forms.insert(0, f"mcp_servers.{name}")
    return forms


def _toml_key(key: str) -> str:
    return key if re.fullmatch(r"[A-Za-z0-9_-]+", key) else _toml_str(key)


def _toml_table_range(lines: List[str], headers: set) -> Optional[Tuple[int, int]]:
    normalized = {re.sub(r"\s+", "", h) for h in headers}
    start = None
    for i, line in enumerate(lines):
        if re.sub(r"\s+", "", line.split("#", 1)[0]) in normalized:
            start = i
            break
    if start is None:
        return None
    end = len(lines)
    for j in range(start + 1, len(lines)):
        if lines[j].lstrip().startswith("["):
            end = j
            break
    return start, end


def toml_set_launch(text: str, name: str, command: str, args: List[str]) -> str:
    """Replace `command` and `args` inside the [mcp_servers.<name>] table, keeping everything else."""
    lines = text.splitlines(keepends=True)
    headers = {f"[{h}]" for h in _toml_header_names(name)}
    span = _toml_table_range(lines, headers)
    if span is None:
        raise FreezeError(f"Couldn't find [mcp_servers.{name}] in the TOML file to rewrite it.")
    start, end = span
    body = lines[start + 1 : end]
    new_body: List[str] = []
    k = 0
    wrote_cmd = wrote_args = False
    args_line = "args = [" + ", ".join(_toml_str(a) for a in args) + "]\n"
    while k < len(body):
        line = body[k]
        key = line.split("=", 1)[0].strip() if "=" in line else ""
        if key == "command":
            new_body.append(f"command = {_toml_str(command)}\n")
            wrote_cmd = True
            k += 1
            continue
        if key == "args":
            # skip a possibly multi-line array
            depth = line.count("[") - line.count("]")
            k += 1
            while depth > 0 and k < len(body):
                depth += body[k].count("[") - body[k].count("]")
                k += 1
            new_body.append(args_line)
            wrote_args = True
            continue
        new_body.append(line)
        k += 1
    if not wrote_cmd:
        new_body.insert(0, f"command = {_toml_str(command)}\n")
    if not wrote_args:
        new_body.insert(1, args_line)
    if lines[start].endswith("\n") is False:
        lines[start] += "\n"
    return "".join(lines[: start + 1] + new_body + lines[end:])


def toml_set_env(text: str, name: str, env: Optional[Dict[str, str]]) -> str:
    """Set or remove `env` for [mcp_servers.<name>], supporting inline tables and .env subtables."""
    lines = text.splitlines(keepends=True)
    sub_headers = {f"[{h}.env]" for h in _toml_header_names(name)}
    sub_span = _toml_table_range(lines, sub_headers)
    if sub_span is not None:
        sub_start, sub_end = sub_span
        if env is None:
            return "".join(lines[:sub_start] + lines[sub_end:])
        if not lines[sub_start].endswith("\n"):
            lines[sub_start] += "\n"
        trailing = []
        if sub_end > sub_start + 1 and lines[sub_end - 1].strip() == "":
            trailing = [lines[sub_end - 1]]
        new_sub = [f"{_toml_key(k)} = {_toml_str(str(v))}\n" for k, v in env.items()]
        return "".join(lines[: sub_start + 1] + new_sub + trailing + lines[sub_end:])
    headers = {f"[{h}]" for h in _toml_header_names(name)}
    span = _toml_table_range(lines, headers)
    if span is None:
        raise FreezeError(f"Couldn't find [mcp_servers.{name}] in the TOML file to rewrite it.")
    start, end = span
    body = lines[start + 1 : end]
    env_line = None if env is None else (
        "env = { " + ", ".join(f"{_toml_key(k)} = {_toml_str(str(v))}" for k, v in env.items()) + " }\n"
    )
    new_body: List[str] = []
    wrote = False
    env_key_re = re.compile(r'^(?:env|"env"|\'env\')(?:\s*\..+)?$')
    for line in body:
        key = line.split("=", 1)[0].strip() if "=" in line else ""
        if env_key_re.match(key):
            if not wrote and env_line is not None:
                new_body.append(env_line)
            wrote = True
            continue
        new_body.append(line)
    if not wrote and env_line is not None:
        insert_at = len(new_body)
        while insert_at > 0 and new_body[insert_at - 1].strip() == "":
            insert_at -= 1
        if insert_at > 0 and not new_body[insert_at - 1].endswith("\n"):
            new_body[insert_at - 1] += "\n"
        new_body.insert(insert_at, env_line)
    if not lines[start].endswith("\n"):
        lines[start] += "\n"
    return "".join(lines[: start + 1] + new_body + lines[end:])


# ---------------------------------------------------------- discovery --

def known_config_paths(cwd: Optional[Path] = None) -> List[Tuple[str, Path]]:
    """Places MCP clients keep their server lists, user-wide and in the current project."""
    home = Path.home()
    cwd = Path(cwd or os.getcwd())
    appdata = Path(os.environ.get("APPDATA", home / "AppData" / "Roaming"))
    if sys.platform == "darwin":
        claude_desktop = home / "Library/Application Support/Claude/claude_desktop_config.json"
        vscode_user = home / "Library/Application Support/Code/User"
        zed = home / ".config/zed/settings.json"
    elif IS_WINDOWS:
        claude_desktop = appdata / "Claude/claude_desktop_config.json"
        vscode_user = appdata / "Code/User"
        zed = appdata / "Zed/settings.json"
    else:
        claude_desktop = home / ".config/Claude/claude_desktop_config.json"
        vscode_user = home / ".config/Code/User"
        zed = home / ".config/zed/settings.json"
    paths = [
        ("Claude Desktop", claude_desktop),
        ("Claude Code (user)", home / ".claude.json"),
        ("Cursor (user)", home / ".cursor/mcp.json"),
        ("Windsurf", home / ".codeium/windsurf/mcp_config.json"),
        ("VS Code (user)", vscode_user / "mcp.json"),
        ("Gemini CLI (user)", home / ".gemini/settings.json"),
        ("Codex", home / ".codex/config.toml"),
        ("Zed", zed),
        ("Claude Code (project)", cwd / ".mcp.json"),
        ("Cursor (project)", cwd / ".cursor/mcp.json"),
        ("VS Code (project)", cwd / ".vscode/mcp.json"),
        ("Gemini CLI (project)", cwd / ".gemini/settings.json"),
    ]
    seen, out = set(), []
    for label, p in paths:
        key = str(p.resolve()) if p.exists() else str(p)
        if key not in seen:
            seen.add(key)
            out.append((label, p))
    return out


def find_configs(cwd: Optional[Path] = None) -> List[Tuple[str, Path]]:
    found = []
    for label, p in known_config_paths(cwd):
        if not p.is_file():
            continue
        try:
            cfg = ClientConfig(p)
        except FreezeError:
            continue
        if any(True for _ in cfg.servers()):
            found.append((label, p))
    return found


def default_config(cwd: Optional[Path] = None) -> Path:
    project = [p for label, p in find_configs(cwd) if "(project)" in label]
    if len(project) == 1:
        return project[0]
    found = find_configs(cwd)
    if len(found) == 1:
        return found[0][1]
    if not found:
        raise FreezeError("No MCP config found here. Pass the path of one, for example claude_desktop_config.json.")
    listing = "\n".join(f"  {label}: {p}" for label, p in found)
    raise FreezeError("Several MCP configs were found. Pass the one you mean:\n" + listing)
