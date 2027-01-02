import json
import shutil
import sys
from pathlib import Path

import pytest

from conftest import needs_npm, write_config
from mcp_deepfreeze import docker as docker_mod
from mcp_deepfreeze.cli import main
from mcp_deepfreeze.config import ClientConfig
from mcp_deepfreeze.engine import LockIndex
from mcp_deepfreeze.launch import (DOCKER, FROZEN, LOCAL, NPM, PYTHON, REMOTE, UNKNOWN, npm_spec_pinned, parse,
                                   python_requirement, python_requirement_pinned, requirement_name, split_image,
                                   split_npm_spec)
from mcp_deepfreeze.smoke import smoke_test


@pytest.mark.parametrize("command,args,packages,cmd,rest,pinned", [
    ("npx", ["-y", "@modelcontextprotocol/server-memory"], ["@modelcontextprotocol/server-memory"], None, [], False),
    ("npx", ["-y", "@modelcontextprotocol/server-filesystem@1.2.3", "/tmp", "/home"],
     ["@modelcontextprotocol/server-filesystem@1.2.3"], None, ["/tmp", "/home"], True),
    ("npx", ["--yes", "--", "pkg@latest", "--flag"], ["pkg@latest"], None, ["--flag"], False),
    ("npx", ["-y", "-p", "a@1.0.0", "-p", "b@2.0.0", "b-cli", "x"], ["a@1.0.0", "b@2.0.0"], "b-cli", ["x"], True),
    ("npx", ["--package=@scope/tool@3.1.0", "tool"], ["@scope/tool@3.1.0"], "tool", [], True),
    ("/usr/local/bin/npx", ["-y", "server@^1.0.0"], ["server@^1.0.0"], None, [], False),
    ("npx.cmd", ["-y", "server@1.0.0"], ["server@1.0.0"], None, [], True),
    ("cmd", ["/c", "npx", "-y", "server@1.0.0", "arg"], ["server@1.0.0"], None, ["arg"], True),
])
def test_npx_forms(command, args, packages, cmd, rest, pinned):
    s = parse(command, args)
    assert s.kind == NPM
    assert s.packages == packages
    assert s.command == cmd
    assert s.args == rest
    assert s.pinned is pinned


def test_other_npm_runners():
    assert parse("npm", ["exec", "-y", "pkg@1.0.0", "--", "a"]).packages == ["pkg@1.0.0"]
    assert parse("npm", ["exec", "-y", "pkg@1.0.0", "--", "a"]).args == ["a"]
    assert parse("pnpm", ["dlx", "pkg"]).runner == "pnpm dlx"
    assert parse("pnpx", ["pkg"]).kind == NPM
    assert parse("yarn", ["dlx", "-p", "pkg", "bin"]).command == "bin"
    b = parse("bunx", ["--bun", "pkg"])
    assert b.kind == NPM and b.options.get("bun") is True


def test_npx_registry_option_and_call():
    s = parse("npx", ["--registry", "https://r.example/", "pkg"])
    assert s.options["registry"] == "https://r.example/"
    assert parse("npx", ["-c", "echo hi"]).kind == UNKNOWN


@pytest.mark.parametrize("spec", ["./server", "/abs/server.tgz", "file:../x", "~/x", "C:\\x\\y"])
def test_npx_local_specs(spec):
    assert parse("npx", ["-y", spec]).kind == LOCAL


@pytest.mark.parametrize("command,args,reqs,cmd,rest,pinned", [
    ("uvx", ["mcp-server-time", "--local-timezone=UTC"], ["mcp-server-time"], "mcp-server-time",
     ["--local-timezone=UTC"], False),
    ("uvx", ["mcp-server-git@2025.1.14"], ["mcp-server-git==2025.1.14"], "mcp-server-git", [], True),
    ("uvx", ["mcp-server-fetch@latest"], ["mcp-server-fetch"], "mcp-server-fetch", [], False),
    ("uvx", ["--from", "awslabs.core-mcp-server==1.0.2", "awslabs.core-mcp-server"],
     ["awslabs.core-mcp-server==1.0.2"], "awslabs.core-mcp-server", [], True),
    ("uvx", ["--python", "3.12", "--with", "rich,httpx", "tool[extra]@2.0", "-v"],
     ["tool[extra]==2.0", "rich", "httpx"], "tool", ["-v"], True),
    ("uv", ["tool", "run", "--from", "git+https://github.com/o/r@" + "a" * 40, "srv"],
     ["git+https://github.com/o/r@" + "a" * 40], "srv", [], True),
    ("pipx", ["run", "--spec", "pkg==1.0", "pkg-cli", "x"], ["pkg==1.0"], "pkg-cli", ["x"], True),
    ("pipx", ["run", "pkg"], ["pkg"], "pkg", [], False),
])
def test_python_forms(command, args, reqs, cmd, rest, pinned):
    s = parse(command, args)
    assert s.kind == PYTHON
    assert s.packages == reqs
    assert s.command == cmd
    assert s.args == rest
    assert s.pinned is pinned


def test_uvx_options():
    s = parse("uvx", ["-p", "3.11", "--index-url", "https://pi.example/simple", "--no-index", "pkg"])
    assert s.options["python"] == "3.11"
    assert s.options["index"] == [("--index-url", "https://pi.example/simple")]
    assert s.options["no_index"] is True


@pytest.mark.parametrize("args", [["--from", "./local", "x"], ["--directory", "/srv", "x"], ["./dist/x.whl"]])
def test_uvx_local(args):
    assert parse("uvx", args).kind == LOCAL


def test_uv_run_is_local():
    assert parse("uv", ["run", "--directory", "/x", "server.py"]).kind == LOCAL


def test_docker():
    s = parse("docker", ["run", "-i", "--rm", "-e", "TOKEN", "--env=A=B", "-v", "/a:/b", "mcp/fetch", "--x"])
    assert s.kind == DOCKER
    assert s.packages == ["mcp/fetch"]
    assert s.options["image_index"] == 8
    assert s.args == ["--x"]
    assert not s.pinned
    assert parse("podman", ["run", "-i", "img@sha256:" + "0" * 64]).pinned
    assert parse("docker", ["container", "run", "-i", "img"]).packages == ["img"]
    assert parse("docker", ["compose", "up"]).kind == UNKNOWN


def test_remote_local_frozen():
    assert parse("", [], {"url": "https://x/mcp"}).kind == REMOTE
    assert parse("", [], {"type": "http", "url": "https://x"}).kind == REMOTE
    assert parse("node", ["/srv/index.js"]).kind == LOCAL
    assert parse("python", ["server.py"]).kind == LOCAL
    assert parse("mcp-deepfreeze", ["run", "a.lock.json", "x", "--"]).kind == FROZEN
    assert parse("/usr/bin/python3", ["-m", "mcp_deepfreeze", "run"]).kind == FROZEN


def test_store_paths_count_as_frozen(store_home):
    p = str(store_home / "store" / "npm-abc" / "node_modules" / "x" / "index.js")
    assert parse("node", [p]).kind == FROZEN


def test_split_npm_spec():
    assert split_npm_spec("@scope/name@1.2.3") == ("@scope/name", "1.2.3")
    assert split_npm_spec("@scope/name") == ("@scope/name", "")
    assert split_npm_spec("name@^2") == ("name", "^2")
    assert split_npm_spec("github:o/r#abc") == ("github:o/r#abc", "")
    assert npm_spec_pinned("a@1.0.0-beta.1")
    assert not npm_spec_pinned("a@~1.0.0")
    assert not npm_spec_pinned("a@latest")
    assert npm_spec_pinned("github:o/r#" + "f" * 40)


def test_python_requirements():
    assert python_requirement("pkg@1.0") == "pkg==1.0"
    assert python_requirement("pkg[a,b]@1.0") == "pkg[a,b]==1.0"
    assert python_requirement("pkg>=1") == "pkg>=1"
    assert requirement_name("pkg[a]==1.0") == "pkg"
    assert requirement_name("name @ git+https://x/y") == "name"
    assert requirement_name("git+https://github.com/o/repo.git@main") == "repo"
    assert python_requirement_pinned("x==1.0")
    assert not python_requirement_pinned("x==1.*")
    assert not python_requirement_pinned("x>=1.0")
    assert not python_requirement_pinned("git+https://x/y@main")


def test_split_image():
    assert split_image("mcp/fetch") == ("docker.io", "mcp/fetch", "latest", "")
    assert split_image("alpine:3") == ("docker.io", "library/alpine", "3", "")
    assert split_image("ghcr.io/github/github-mcp-server:v1") == ("ghcr.io", "github/github-mcp-server", "v1", "")
    assert split_image("localhost:5000/x") == ("localhost:5000", "x", "latest", "")
    d = "sha256:" + "a" * 64
    assert split_image(f"x:1@{d}") == ("docker.io", "library/x", "1", d)


# ----------------------------------------------- shells and env wrappers --

@pytest.mark.parametrize("command,args,kind,runner,packages,rest,pinned,env", [
    ("bash", ["-lc", "npx -y some-server"], NPM, "npx", ["some-server"], [], False, {}),
    ("sh", ["-c", "uvx mcp-server-time --local-timezone=UTC"], PYTHON, "uvx",
     ["mcp-server-time"], ["--local-timezone=UTC"], False, {}),
    ("/bin/zsh", ["-ic", "npx -y @scope/pkg@1.2.3 --flag"], NPM, "npx",
     ["@scope/pkg@1.2.3"], ["--flag"], True, {}),
    ("dash", ["-ec", "npx -y pkg"], NPM, "npx", ["pkg"], [], False, {}),
    ("bash", ["-l", "-c", "npx -y pkg"], NPM, "npx", ["pkg"], [], False, {}),
    ("bash", ["-o", "pipefail", "-c", "npx -y pkg"], NPM, "npx", ["pkg"], [], False, {}),
    ("bash", ["-lo", "pipefail", "-c", "npx -y pkg"], NPM, "npx", ["pkg"], [], False, {}),
    ("bash", ["-lc", "--", "npx -y pkg"], NPM, "npx", ["pkg"], [], False, {}),
    ("bash", ["--login", "-c", "npx -y pkg"], NPM, "npx", ["pkg"], [], False, {}),
    ("sh", ["-c", "exec npx -y pkg --arg 'hello world'"], NPM, "npx", ["pkg"], ["--arg", "hello world"], False, {}),
    ("sh", ["-c", "exec -- npx -y pkg"], NPM, "npx", ["pkg"], [], False, {}),
    ("sh", ["-c", "FOO=1 npx -y pkg"], NPM, "npx", ["pkg"], [], False, {"FOO": "1"}),
    ("sh", ["-c", "FOO='a|b' BAR=\"hello world\" npx -y pkg --x='$LIT'"], NPM, "npx",
     ["pkg"], ["--x=$LIT"], False, {"FOO": "a|b", "BAR": "hello world"}),
    ("sh", ["-c", "FOO=1 exec npx -y pkg"], NPM, "npx", ["pkg"], [], False, {"FOO": "1"}),
    ("sh", ["-c", "npx -y github:org/repo#" + "a" * 40], NPM, "npx",
     ["github:org/repo#" + "a" * 40], [], True, {}),
    ("sh", ["-c", 'npx -y pkg --cfg \'{"a":1}\''], NPM, "npx", ["pkg"], ["--cfg", '{"a":1}'], False, {}),
    ("sh", ["-c", "npx -y pkg \\\n--flag"], NPM, "npx", ["pkg"], ["--flag"], False, {}),
    ("sh", ["-c", "npx -y pkg\n"], NPM, "npx", ["pkg"], [], False, {}),
    ("sh", ["-c", 'npx -y pkg --x ""'], NPM, "npx", ["pkg"], ["--x", ""], False, {}),
    ("env", ["FOO=1", "npx", "-y", "some-server"], NPM, "npx", ["some-server"], [], False, {"FOO": "1"}),
    ("/usr/bin/env", ["FOO=1", "BAR=a=b", "EMPTY=", "uvx", "mcp-server-time"], PYTHON, "uvx",
     ["mcp-server-time"], [], False, {"FOO": "1", "BAR": "a=b", "EMPTY": ""}),
    ("env", ["--", "FOO=1", "npx", "-y", "pkg"], NPM, "npx", ["pkg"], [], False, {"FOO": "1"}),
    ("env", ["npx", "-y", "pkg", "FOO=2"], NPM, "npx", ["pkg"], ["FOO=2"], False, {}),
    ("env", ["FOO=1", "FOO=2", "npx", "-y", "pkg"], NPM, "npx", ["pkg"], [], False, {"FOO": "2"}),
    ("bash", ["-lc", "env FOO=1 npx -y pkg"], NPM, "npx", ["pkg"], [], False, {"FOO": "1"}),
    ("env", ["FOO=1", "BAR=1", "bash", "-lc", "BAR=2 npx -y pkg"], NPM, "npx",
     ["pkg"], [], False, {"FOO": "1", "BAR": "2"}),
    ("cmd", ["/c", "env", "FOO=1", "npx", "-y", "pkg", "--x"], NPM, "npx", ["pkg"], ["--x"], False, {"FOO": "1"}),
])
def test_shell_and_env_wrappers(command, args, kind, runner, packages, rest, pinned, env):
    s = parse(command, args)
    assert s.kind == kind
    assert s.runner == runner
    assert s.packages == packages
    assert s.args == rest
    assert s.pinned is pinned
    assert s.env == env


def test_wrapped_docker_image_index():
    s = parse("env", ["FOO=1", "docker", "run", "-i", "mcp/fetch", "--x"])
    assert s.kind == DOCKER and s.packages == ["mcp/fetch"] and s.options["image_index"] == 4 and s.env == {"FOO": "1"}
    s2 = parse("cmd", ["/c", "env", "FOO=1", "docker", "run", "-i", "mcp/fetch"])
    assert s2.kind == DOCKER and s2.options["image_index"] == 6
    s3 = parse("bash", ["-lc", "docker run -i mcp/fetch"])
    assert s3.kind == DOCKER and s3.packages == ["mcp/fetch"] and s3.options["image_index"] is None


@pytest.mark.parametrize("command,args", [
    ("bash", ["script.sh"]),
    ("sh", ["/srv/start.sh"]),
    ("bash", []),
    ("bash", ["-lc", "node /srv/index.js"]),
    ("env", ["FOO=1", "node", "/srv/index.js"]),
    ("sh", ["-c", "echo hi"]),
])
def test_non_floating_shell_and_env_stay_local(command, args):
    assert parse(command, args).kind == LOCAL


def _deep_shell(depth):
    cmd = "npx -y pkg"
    for _ in range(depth):
        cmd = f"sh -c '{cmd}'" if "'" not in cmd else f'sh -c "{cmd}"'
    return cmd


@pytest.mark.parametrize("command,args", [
    ("bash", ["-lc", "npx -y pkg | cat"]),
    ("bash", ["-lc", "cd /srv && npx -y pkg"]),
    ("sh", ["-c", "npx -y pkg || echo fallback"]),
    ("sh", ["-c", "npx -y pkg &"]),
    ("sh", ["-c", "export FOO=1; npx -y pkg"]),
    ("sh", ["-c", "npx -y pkg > /dev/null"]),
    ("sh", ["-c", "npx -y pkg 2>&1"]),
    ("sh", ["-c", "npx -y pkg < /dev/null"]),
    ("sh", ["-c", "echo $(npx -y pkg)"]),
    ("sh", ["-c", "npx -y $SERVER"]),
    ("sh", ["-c", 'npx -y "$SERVER"']),
    ("sh", ["-c", "PATH=/opt:$PATH npx -y pkg"]),
    ("sh", ["-c", "npx -y `date`"]),
    ("sh", ["-c", "(npx -y pkg)"]),
    ("sh", ["-c", "{ npx -y pkg; }"]),
    ("sh", ["-c", "npx -y pkg\nnpx -y other"]),
    ("sh", ["-c", "npx -y pkg # trailing comment"]),
    ("sh", ["-c", "eval npx -y pkg"]),
    ("sh", ["-c", "exec -a custom npx -y pkg"]),
    ("sh", ["-c", 'npx -y "$1"', "_", "pkg"]),
    ("sh", ["-c"]),
    ("sh", ["-c", "   "]),
    ("sh", ["-c", "FOO=1"]),
    ("sh", ["-c", "npx -y 'unclosed"]),
    ("sh", ["-c", "npx -y pkg\\"]),
    ("sh", ["-c", "npx -y pkg && echo mcp-deepfreeze"]),
    ("sh", ["-c", _deep_shell(9)]),
    ("env", ["FOO=1"]),
    ("env", []),
    ("env", ["-i", "FOO=1", "npx", "-y", "pkg"]),
    ("env", ["-u", "DEBUG", "npx", "-y", "pkg"]),
    ("env", ["--unset=DEBUG", "npx", "-y", "pkg"]),
    ("env", ["-S", "FOO=1 npx -y pkg"]),
    ("env", ["-C", "/srv", "npx", "-y", "pkg"]),
    ("env", ["-z", "npx", "-y", "pkg"]),
])
def test_complex_shell_and_env_are_unknown_not_local(command, args):
    s = parse(command, args)
    assert s.kind == UNKNOWN
    assert "already on this computer" not in s.note
    assert s.note


def test_remote_still_wins_over_shell():
    assert parse("bash", ["-lc", "npx -y pkg"], {"url": "https://x/mcp"}).kind == REMOTE


def test_status_reports_wrapped_floating_and_complex(tmp_path, capsys):
    cfg = write_config(tmp_path / "mcp.json", {
        "bash_npx": {"command": "bash", "args": ["-lc", "npx -y some-server"]},
        "sh_uvx": {"command": "sh", "args": ["-c", "uvx mcp-server-time"]},
        "env_npx": {"command": "env", "args": ["FOO=1", "npx", "-y", "other-server"]},
        "pipe": {"command": "bash", "args": ["-lc", "cd /srv && npx -y some-server | cat"]},
        "script": {"command": "bash", "args": ["script.sh"]},
    })
    assert main(["status", str(cfg), "--strict"]) == 1
    out = capsys.readouterr().out
    assert "npx some-server" in out
    assert "uvx mcp-server-time" in out
    assert "npx other-server" in out
    assert "already on this computer" not in out.split("script")[0]
    assert main(["status", str(cfg), "--json"]) == 0
    rows = json.loads(capsys.readouterr().out)
    assert [r["state"] for r in rows] == ["floating", "floating", "floating", "unknown", "local"]
    assert "too complex" in rows[3]["detail"] or "check it by hand" in rows[3]["detail"]


def test_rewrite_original_args_shell_and_nested():
    from mcp_deepfreeze.launch import rewrite_original_args

    args = ["-lc", "FOO=1 npx -y pkg --root /a"]
    s = parse("bash", args)
    assert rewrite_original_args("bash", args, s, ["--root", "/a"]) == args
    rewritten = rewrite_original_args("bash", args, s, ["--root", "/b"])
    assert rewritten == ["-lc", "FOO=1 npx -y pkg --root /b"]
    assert parse("bash", rewritten).args == ["--root", "/b"]
    assert parse("bash", rewritten).env == {"FOO": "1"}

    nested = ["-lc", "sh -c 'npx -y pkg --a'"]
    ns = parse("bash", nested)
    assert rewrite_original_args("bash", nested, ns, ["--a"]) == nested
    assert rewrite_original_args("bash", nested, ns, ["--b"]) == nested

    nested_no_args = ["-lc", "sh -c 'npx -y pkg'"]
    ns2 = parse("bash", nested_no_args)
    assert rewrite_original_args("bash", nested_no_args, ns2, ["--b"]) == nested_no_args


ENV_SERVER_JS = r"""#!/usr/bin/env node
const dep = require("fake-dep");
if (!process.env.FOO) {
  console.error("FOO is missing");
  process.exit(1);
}
const rl = require("readline").createInterface({ input: process.stdin });
rl.on("line", (l) => {
  const m = JSON.parse(l);
  if (m.method === "initialize")
    console.log(JSON.stringify({ jsonrpc: "2.0", id: m.id, result: { protocolVersion: "2025-06-18",
      capabilities: { tools: {} }, serverInfo: { name: "env-srv", version: process.env.FOO + "-" + dep.version } } }));
  else if (m.method === "tools/list")
    console.log(JSON.stringify({ jsonrpc: "2.0", id: m.id, result: { tools: [{ name: "ping",
      inputSchema: { type: "object" } }] } }));
});
"""


@needs_npm
def test_lock_keeps_env_vars_and_restores_cleanly(registry, tmp_path, capsys):
    registry.publish("env-mcp-server", "1.0.0",
                     {"bin": {"env-mcp-server": "server.js"}, "dependencies": {"fake-dep": "^1.0.0"}},
                     {"server.js": (ENV_SERVER_JS, 0o755)})
    orig = {
        "plain_env": {"command": "env", "args": ["FOO=1", "npx", "-y", "env-mcp-server", "--root", "/a"]},
        "override_env": {"command": "env", "args": ["FOO=1", "npx", "-y", "env-mcp-server"],
                         "env": {"BAR": "2", "FOO": "0"}},
        "shell_env": {"command": "bash", "args": ["-c", "FOO=1 npx -y env-mcp-server --root /a"]},
    }
    cfg = write_config(tmp_path / "mcp.json", orig)
    assert main(["lock", str(cfg), "--test"]) == 0
    out = capsys.readouterr().out
    assert out.count("started env-srv 1-1.0.0") == 3
    data = json.loads(cfg.read_text())["mcpServers"]
    assert data["plain_env"]["command"] == "node" and data["plain_env"]["env"] == {"FOO": "1"}
    assert data["override_env"]["command"] == "node" and data["override_env"]["env"] == {"BAR": "2", "FOO": "1"}
    assert data["shell_env"]["command"] == "node" and data["shell_env"]["env"] == {"FOO": "1"}
    assert smoke_test(data["plain_env"]["command"], data["plain_env"]["args"], data["plain_env"]["env"]).ok
    assert main(["verify", str(cfg)]) == 0
    assert main(["status", str(cfg), "--strict"]) == 0

    # User edits FOO and --root while locked; update --apply preserves both.
    registry.publish("fake-dep", "1.0.1", {"main": "index.js"},
                     {"index.js": ("module.exports = { version: '1.0.1' };\n", 0o644)})
    raw = json.loads(cfg.read_text())
    raw["mcpServers"]["plain_env"]["env"]["FOO"] = "2"
    raw["mcpServers"]["shell_env"]["args"] = raw["mcpServers"]["shell_env"]["args"][:1] + ["--root", "/b"]
    cfg.write_text(json.dumps(raw))
    assert main(["update", str(cfg), "--apply"]) == 0
    updated = json.loads(cfg.read_text())["mcpServers"]
    assert updated["plain_env"]["env"] == {"FOO": "2"}
    assert smoke_test(updated["plain_env"]["command"], updated["plain_env"]["args"],
                      updated["plain_env"]["env"]).server == "env-srv 2-1.0.1"
    assert updated["shell_env"]["args"][1:] == ["--root", "/b"]

    assert main(["restore", str(cfg)]) == 0
    restored = json.loads(cfg.read_text())["mcpServers"]
    assert restored["plain_env"] == orig["plain_env"]
    assert "env" not in restored["plain_env"]
    assert restored["override_env"] == orig["override_env"]
    assert restored["shell_env"] == {"command": "bash", "args": ["-c", "FOO=1 npx -y env-mcp-server --root /b"]}
    assert "env" not in restored["shell_env"]
    assert not LockIndex(cfg).servers


@needs_npm
def test_lock_portable_run_mode_keeps_env_vars(registry, tmp_path):
    registry.publish("env-mcp-server", "1.0.0",
                     {"bin": {"env-mcp-server": "server.js"}, "dependencies": {"fake-dep": "^1.0.0"}},
                     {"server.js": (ENV_SERVER_JS, 0o755)})
    cfg = write_config(tmp_path / ".mcp.json", {
        "srv": {"command": "env", "args": ["FOO=1", "npx", "-y", "env-mcp-server"]},
    })
    assert main(["lock", str(cfg), "--portable", "-q"]) == 0
    entry = json.loads(cfg.read_text())["mcpServers"]["srv"]
    assert entry["command"] == "mcp-deepfreeze" and entry["env"] == {"FOO": "1"}


def test_docker_wrapped_lock_and_skip(tmp_path, monkeypatch):
    monkeypatch.setattr(docker_mod, "_http_digest", lambda reg, repo, tag: "sha256:" + "1" * 64)
    cfg = write_config(tmp_path / "mcp.json", {
        "env_d": {"command": "env", "args": ["FOO=1", "docker", "run", "-i", "mcp/fetch"]},
        "sh_d": {"command": "bash", "args": ["-lc", "docker run -i mcp/fetch"]},
    })
    assert main(["lock", str(cfg), "-q"]) == 0
    data = json.loads(cfg.read_text())["mcpServers"]
    assert data["env_d"]["args"] == ["FOO=1", "docker", "run", "-i", "mcp/fetch@sha256:" + "1" * 64]
    assert "env" not in data["env_d"]
    assert data["sh_d"] == {"command": "bash", "args": ["-lc", "docker run -i mcp/fetch"]}


@pytest.mark.skipif(sys.version_info < (3, 11), reason="tomllib needs Python 3.11")
def test_toml_set_env_inline_missing_and_subtable(tmp_path):
    import tomllib

    p = tmp_path / "config.toml"
    p.write_text(
        '[mcp_servers.a]\ncommand = "node"\nargs = ["/a.js"]\n\n'
        '[mcp_servers.b]\ncommand = "node"\nargs = ["/b.js"]\nenv = { OLD = "1" }\n\n'
        '[mcp_servers.c]\ncommand = "node"\nargs = ["/c.js"]\n\n'
        '[mcp_servers.c.env]\nOLD = "1"\n'
    )
    cfg = ClientConfig(p)
    cfg.set_env("a", {"FOO": "1"})
    cfg.set_env("b", {"OLD": "1", "FOO": "2"})
    cfg.set_env("c", {"OLD": "1", "FOO": "3"})
    cfg.save(backup=False)
    data = tomllib.loads(p.read_text())
    assert data["mcp_servers"]["a"]["env"] == {"FOO": "1"}
    assert data["mcp_servers"]["b"]["env"] == {"OLD": "1", "FOO": "2"}
    assert data["mcp_servers"]["c"]["env"] == {"OLD": "1", "FOO": "3"}

    cfg2 = ClientConfig(p)
    cfg2.set_env("a", None)
    cfg2.set_env("c", None)
    cfg2.save(backup=False)
    data2 = tomllib.loads(p.read_text())
    assert "env" not in data2["mcp_servers"]["a"]
    assert "env" not in data2["mcp_servers"]["c"]


def test_review_regressions_env_dash_quotes_plus_flags_tilde_and_newlines():
    from mcp_deepfreeze.launch import rewrite_original_args

    # 1. `env -` clears environment like `-i`, must report unknown (not local).
    for cmd, args in [
        ("env", ["-", "npx", "-y", "some-server"]),
        ("env", ["-", "FOO=1", "npx", "-y", "some-server"]),
        ("bash", ["-lc", "env - npx -y some-server"]),
    ]:
        s = parse(cmd, args)
        assert s.kind == UNKNOWN, (cmd, args, s)

    # 2. rewrite_original_args preserves quoted env assignments verbatim,
    #    and quoted `FOO=1` is NOT treated as an env assignment.
    args = ["-lc", "FOO='a b' BAR=\"hello world\" npx -y pkg --root /a"]
    s = parse("bash", args)
    assert s.kind == NPM and s.env == {"FOO": "a b", "BAR": "hello world"}
    rewritten = rewrite_original_args("bash", args, s, ["--root", "/b"])
    assert rewritten == ["-lc", "FOO='a b' BAR=\"hello world\" npx -y pkg --root /b"]

    for qcmd in ["'FOO=1' npx -y pkg", '"FOO=1" npx -y pkg', r"FOO\=1 npx -y pkg"]:
        qs = parse("sh", ["-c", qcmd])
        assert qs.kind == LOCAL and qs.env == {}, (qcmd, qs)

    # 4. Combined `+` flags ending in o/O consume option argument, and `-oc` is not `-c`.
    assert parse("bash", ["+eo", "pipefail", "-c", "npx -y some-server"]).kind == NPM
    assert parse("bash", ["+eO", "extglob", "-c", "npx -y some-server"]).kind == NPM
    assert parse("bash", ["-oc", "pipefail", "script.sh"]).kind == LOCAL

    # 5. Unquoted tilde expansion reports unknown instead of breaking lock.
    for tcmd in [
        "npx -y @modelcontextprotocol/server-filesystem ~/Documents",
        "FOO=~/.config/srv npx -y some-server",
    ]:
        ts = parse("bash", ["-lc", tcmd])
        assert ts.kind == UNKNOWN, (tcmd, ts)
        assert "tilde" in ts.note

    # 6. Trailing newlines in env values are preserved.
    assert parse("env", ["FOO=bar\n", "npx", "-y", "pkg"]).env == {"FOO": "bar\n"}
    assert parse("sh", ["-c", "FOO='line1\n' npx -y pkg"]).env == {"FOO": "line1\n"}


@pytest.mark.skipif(sys.version_info < (3, 11), reason="tomllib needs Python 3.11")
def test_toml_set_env_dotted_and_quoted_keys(tmp_path):
    import tomllib

    p = tmp_path / "config.toml"
    p.write_text(
        '[mcp_servers.a]\ncommand = "env"\nargs = ["FOO=1", "npx", "-y", "pkg"]\nenv.OLD = "1"\nenv.TWO = "2"\n\n'
        '[mcp_servers.b]\ncommand = "node"\nargs = ["/b.js"]\n"env" = { OLD = "1" }\n\n'
        "[mcp_servers.c]\ncommand = \"node\"\nargs = [\"/c.js\"]\n'env' = { OLD = \"1\" }\n"
    )
    cfg = ClientConfig(p)
    cfg.set_env("a", {"OLD": "1", "TWO": "2", "FOO": "1"})
    cfg.set_env("b", {"OLD": "1", "BAR": "2"})
    cfg.set_env("c", None)
    cfg.save(backup=False)
    data = tomllib.loads(p.read_text())
    assert data["mcp_servers"]["a"]["env"] == {"OLD": "1", "TWO": "2", "FOO": "1"}
    assert data["mcp_servers"]["b"]["env"] == {"OLD": "1", "BAR": "2"}
    assert "env" not in data["mcp_servers"]["c"]


# ------------------------------------------- shells that load a profile --

RUN = 'exec "$0" "$@"'


@pytest.mark.parametrize("command,args,keep,moved", [
    ("bash", ["-lc", "npx -y pkg --x"], ["-lc", RUN], None),
    ("bash", ["-l", "-c", "npx -y pkg"], ["-l", "-c", RUN], None),
    ("bash", ["--login", "-c", "npx -y pkg"], ["--login", "-c", RUN], None),
    ("bash", ["-ic", "npx -y pkg"], ["-ic", RUN], None),
    ("zsh", ["-c", "npx -y pkg"], ["-c", RUN], None),
    ("bash", ["-lc", "FOO='a b' npx -y pkg"], ["-lc", "FOO='a b' \"$0\" \"$@\""], {}),
    ("bash", ["-lc", "env FOO=1 npx -y pkg"], ["-lc", 'FOO=1 "$0" "$@"'], {}),
    ("env", ["FOO=1", "bash", "-lc", "npx -y pkg"], ["FOO=1", "bash", "-lc", RUN], {}),
    ("bash", ["-lc", RUN, "npx", "-y", "pkg", "--x"], ["-lc", RUN], None),
    ("bash", ["-lc", RUN, "env", "FOO=1", "npx", "-y", "pkg"], ["-lc", RUN], {"FOO": "1"}),
    # nothing is loaded here, so there is nothing to keep
    ("sh", ["-c", "FOO=1 npx -y pkg"], None, {"FOO": "1"}),
    ("bash", ["-ec", "npx -y pkg"], None, None),
    ("bash", ["-o", "pipefail", "-c", "npx -y pkg"], None, None),
    ("npx", ["-y", "pkg"], None, None),
])
def test_profile_shell_is_kept(command, args, keep, moved):
    s = parse(command, args)
    assert s.kind == NPM and s.packages == ["pkg"]
    assert s.options.get("_keep") == keep
    assert s.options.get("_move_env") == moved


@pytest.mark.parametrize("script", ['npx "$0" "$@"', 'FOO="$0" "$@"', 'cd /srv && "$0" "$@"', 'echo hi; exec "$0" "$@"'])
def test_other_scripts_with_arguments_stay_unknown(script):
    assert parse("bash", ["-lc", script, "npx", "-y", "pkg"]).kind == UNKNOWN


@needs_npm
@pytest.mark.skipif(sys.platform == "win32", reason="needs a login shell that reads HOME")
def test_locked_server_still_gets_what_the_login_shell_loads(registry, tmp_path, monkeypatch, capsys):
    """An app starts the server without the terminal's variables: only the profile has them."""
    registry.publish("env-mcp-server", "1.0.0",
                     {"bin": {"env-mcp-server": "server.js"}, "dependencies": {"fake-dep": "^1.0.0"}},
                     {"server.js": (ENV_SERVER_JS, 0o755)})
    home = tmp_path / "home"
    home.mkdir()
    node = Path(shutil.which("node")).parent
    (home / ".bash_profile").write_text(f'export FOO=profile\nexport PATH="{node}:$PATH"\n')
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("FOO", raising=False)
    # run mode starts `python -m mcp_deepfreeze`, which isn't installed in the test environment
    monkeypatch.setenv("PYTHONPATH", str(Path(__file__).resolve().parents[1] / "src"))
    orig = {
        "plain": {"command": "bash", "args": ["-lc", "npx -y env-mcp-server --root '/a b'"]},
        "assign": {"command": "bash", "args": ["-lc", "FOO='o k' npx -y env-mcp-server"]},
    }
    cfg = write_config(tmp_path / "mcp.json", orig)

    def servers():
        data = json.loads(cfg.read_text())["mcpServers"]
        return data, [smoke_test(d["command"], d["args"], d.get("env")).server for d in data.values()]

    for mode in ([], ["--mode", "run"]):
        assert main(["lock", str(cfg), "-q", *mode]) == 0
        data, started = servers()
        assert started == ["env-srv profile-1.0.0", "env-srv o k-1.0.0"]
        assert data["plain"]["command"] == "bash" and data["plain"]["args"][-2:] == ["--root", "/a b"]
        assert "env" not in data["assign"]
        assert main(["verify", str(cfg)]) == 0
        assert main(["status", str(cfg), "--strict"]) == 0
        assert parse(data["plain"]["command"], data["plain"]["args"]).kind == FROZEN
        assert main(["restore", str(cfg)]) == 0
        assert json.loads(cfg.read_text())["mcpServers"] == orig

    # an edited server argument and a newer dependency both survive `update`
    assert main(["lock", str(cfg), "-q"]) == 0
    registry.publish("fake-dep", "1.0.1", {"main": "index.js"},
                     {"index.js": ("module.exports = { version: '1.0.1' };\n", 0o644)})
    raw = json.loads(cfg.read_text())
    raw["mcpServers"]["plain"]["args"][-1] = "/c"
    cfg.write_text(json.dumps(raw))
    assert main(["update", str(cfg), "--apply"]) == 0
    data, started = servers()
    assert started == ["env-srv profile-1.0.1", "env-srv o k-1.0.1"]
    assert data["plain"]["args"][-2:] == ["--root", "/c"]
    assert main(["restore", str(cfg)]) == 0
    assert json.loads(cfg.read_text())["mcpServers"]["plain"]["args"] == ["-lc", "npx -y env-mcp-server --root /c"]


def test_login_shell_inside_another_shell_is_left_alone(tmp_path, capsys):
    orig = {"s": {"command": "sh", "args": ["-c", "bash -lc 'npx -y pkg'"]}}
    cfg = write_config(tmp_path / "mcp.json", orig)
    main(["lock", str(cfg)])
    assert "login shell" in capsys.readouterr().out
    assert json.loads(cfg.read_text())["mcpServers"] == orig


@pytest.mark.parametrize("command,args", [
    ("deno", ["run", "-A", "npm:some-server"]),
    ("deno", ["run", "--", "npm:some-server"]),
    ("go", ["run", "github.com/a/b@latest"]),
    ("uv", ["run", "--with", "some-server", "some-server"]),
    ("uv", ["run", "--python", "3.12", "--with=some-server", "some-server"]),
])
def test_unsupported_downloading_launches(command, args, tmp_path, capsys):
    spec = parse(command, args)
    assert spec.kind == "floating"
    assert not spec.lockable
    cfg = write_config(tmp_path / "mcp.json", {"server": {"command": command, "args": args}})
    assert main(["status", str(cfg), "--strict", "--json"]) == 1
    rows = json.loads(capsys.readouterr().out)
    assert rows[0]["state"] == "floating"
    assert main(["verify", str(cfg)]) == 1
    assert "PROBLEM" in capsys.readouterr().out
    assert main(["lock", str(cfg), "--dry-run"]) == 1
    assert "NOT LOCKED" in capsys.readouterr().out


@pytest.mark.parametrize("command,args", [
    ("deno", ["run", "server.ts", "npm:argument"]),
    ("bun", ["run", "start"]),
    ("go", ["run", "./cmd/server", "github.com/a/b@latest"]),
    ("uv", ["run", "server.py", "--with", "argument"]),
])
def test_local_runner_stays_local(command, args):
    assert parse(command, args).kind == LOCAL


def test_bun_x_uses_npm_runner():
    spec = parse("bun", ["x", "--bun", "some-server@1.2.3", "--flag"])
    assert spec.kind == NPM
    assert spec.packages == ["some-server@1.2.3"]
    assert spec.args == ["--flag"]
    assert spec.pinned
    assert spec.options["bun"]
