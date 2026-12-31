# mcp-deepfreeze

Lock every dependency your local MCP servers run, so `npx`, `uvx` and `docker`
can't quietly pull new code each time a server starts.

```
$ mcp-deepfreeze lock claude_desktop_config.json
[locked]           memory: @modelcontextprotocol/server-memory@1.0.0 with 96 packages locked
                     test: started memory-server 1.0.0 in 0.3s, 9 tools (create_entities, ...)
[locked]           time: mcp-server-time@2026.12.25 with 33 packages locked
                     test: started mcp-time 2026.12.25 in 2.4s, 3 tools (get_current_time, ...)
[locked]           github: image pinned to sha256:ee8e77d5aef6...
[skipped]          remote: remote server; it runs elsewhere
```

## The problem

Most MCP setup guides tell you to start servers like this:

```json
"memory": { "command": "npx", "args": ["-y", "@modelcontextprotocol/server-memory"] }
"git":    { "command": "uvx", "args": ["mcp-server-git@2025.1.14"] }
```

`npx` and `uvx` resolve the server's whole dependency tree again whenever
their cache is rebuilt. Even when you pin the server's own version, the
dozens of packages under it float. Those packages run on your machine with
whatever access the server has.

- In November 2026 Corelight and the Cloud Security Alliance followed one
  commit-pinned server for five weeks. It ran with **15 different dependency
  sets**, and 23 of its 69 packages changed version, including its
  cryptography and JWT libraries. 23 of the 35 servers they reviewed installed
  this way. ([Help Net Security](https://www.helpnetsecurity.com/2026/11/13/corelight-mcp-server-supply-chain/),
  [CSA research note](https://labs.cloudsecurityalliance.org/wp-content/uploads/2026/11/CSA_research_note_mcp_server_dependency_drift_20261115-csa-styled.pdf))
- It also breaks things. `uvx mcp-server-git@2025.1.14` and
  `uvx mcp-server-sqlite` (both official reference servers) crash at start:
  MCP SDK 2.0.0, released on 28 July 2026, removed functions they use, and the
  floating tree picks it up even though the server's own version is pinned.
  Locking the tree as it was before that date (`--as-of`) makes both start
  again.
- `uvx` also trusts its own cache. While testing, a file edited inside one
  uv-installed environment showed up in the next fresh `uvx` install of the
  same package, because uv hard-links installs to its cache and doesn't check
  unpacked files again.

Other tools pin less than the whole tree. `mcp-lock`, `mcp-audit lock` and
`mcp-pin` record the server package's own version and tarball hash, and say
themselves that the dependencies underneath still float. `mcpseal` and
`mcppin` lock tool descriptions, not code. See [Compared with](#compared-with)
below.

## What it does

For every server in a client config, mcp-deepfreeze:

1. **Resolves the whole tree once** and writes a lock with a hash for every
   package: a full `package-lock.json` (sha512 per package) for npm servers,
   and a `requirements.txt` with sha256 hashes for every file, from
   `uv pip compile --universal --generate-hashes`, for Python servers.
   Container images are pinned to the digest their tag points at.
2. **Installs that exact tree** into its own folder: `npm ci` for npm, which
   refuses any tarball whose hash differs, and a private virtual environment
   with `uv pip install --require-hashes` for Python, without uv's cache.
   npm install scripts are off unless you allow them, and when you do, the
   files they write (a downloaded native binary, say) are hashed into the
   lock too.
3. **Starts that copy once** and lists its tools before it touches your
   config. A lock can freeze a broken tree just as firmly as a working one, so
   a server that crashes is not locked: its config entry and any earlier lock
   stay as they were, and you see the error. See [The start test](#the-start-test).
4. **Points the config at the installed copy**, so the client starts it
   directly: no resolving, no downloading, and a faster start (the memory
   server above starts in 0.3s against about 1.5s through a warm `npx`).
5. **Checks later that nothing moved**: `verify` re-hashes the lock files and
   every installed file, and notices when the app or a person put `npx` back.
6. **Moves forward only when you say so**: `update` shows exactly which
   packages a fresh resolve would change, and `--apply` takes it, unless the
   new copy doesn't start.

It works with npx, `npm exec`, `pnpm dlx`, `yarn dlx`, bunx, uvx,
`uv tool run`, `pipx run`, and `docker run` / `podman run`. It has no
dependencies of its own; it drives the `npm` and `uv` you already use for
these servers.

## Install

```sh
uv tool install mcp-deepfreeze      # or: pipx install mcp-deepfreeze
```

Until it is on PyPI, install it straight from GitHub:

```sh
uv tool install git+https://github.com/mahabub407/mcp-deepfreeze
```

Python 3.9 or newer. Locking npm servers needs Node.js and npm; locking
Python servers needs [uv](https://docs.astral.sh/uv/).

## Quick start

```sh
mcp-deepfreeze scan                     # find MCP configs on this computer and what floats in them
mcp-deepfreeze lock path/to/config.json
mcp-deepfreeze verify path/to/config.json
```

Then restart the MCP client. With no path, commands use the project config
in the current folder (`.mcp.json`, `.cursor/mcp.json`, `.vscode/mcp.json`)
or the only config found.

| Command | What it does |
|---|---|
| `scan` | Lists the MCP configs on this computer and each server's state. |
| `status [config]` | Shows each server as frozen, floating, drifted, pinned, local or remote. `--strict` exits 1 if any server floats or drifted. |
| `lock [config]` | Resolves, hash-locks and installs each server, checks that it starts, and rewrites the config to start the installed copy. Exits 1 if a server wasn't locked. `-s NAME` limits it to some servers. |
| `verify [config]` | Exits 1 if a lock file, an installed file or the config changed since locking, and names the changed files. |
| `update [config]` | Shows what a fresh resolve would change. `--apply` moves the lock and the install forward, and keeps the old ones if the new copy doesn't start. |
| `restore [config]` | Puts the original `npx`/`uvx`/`docker` commands back, keeping server arguments you edited since. |
| `test [config]` | Starts each server once, runs the MCP handshake and lists its tools. |
| `gc` | Lists installed copies that no config uses any more; `--apply` deletes them. |

The config is backed up to `<name>.before-deepfreeze` before each change.

### Useful options for `lock`

- `--no-test` locks without starting anything. See [The start test](#the-start-test).
- `--timeout 120` waits longer than 60 seconds for a server's first answer.
- `--cooldown 7d` ignores package versions published in the last 7 days
  (`npm --before`, `uv --exclude-newer`). Many malicious releases are found
  and pulled within days.
- `--as-of 2025-01-20` locks the tree as it was on that date. Use it to revive
  an old pin that newer dependencies broke, as with `mcp-server-git` above.
- `--allow-scripts` lets npm install scripts run and pins what they write.
  They're off by default; `lock` names the packages that wanted one, in case
  a server needs it. See [Install scripts and downloaded binaries](#install-scripts-and-downloaded-binaries).
- `--dry-run` resolves and reports without installing or changing anything.

### The start test

`lock` and `update --apply` start each new copy once, run the MCP handshake
and list its tools. Nothing is asked of the server beyond that, and it's the
same start your client would do.

| What happens | Result |
|---|---|
| It answers | Locked. |
| It exits or returns an error | **Not locked.** The config and any earlier lock stay as they were, and the exit code is 1. |
| It's still running but hasn't answered in time (waiting for a sign-in, say) | Locked, marked "not confirmed". |
| It fails, but uses `${input:key}`, `${workspaceFolder}` or an `envFile` that only the client fills in | Locked, marked "not confirmed". |

If a server isn't locked, the message says what to try: `--as-of` when a newer
dependency broke it, `--allow-scripts` when it needs an install script, or
`-s NAME --no-test` when it needs something that isn't in the config, such as a
key you set elsewhere. Keys in the entry's `env` are passed to the test, and so
is your shell's environment. Some servers open a browser to sign in when they
start; use `--no-test` if you don't want that while locking.

A server started through a login shell (`bash -lc "npx ..."`) keeps that shell
around the frozen copy, because an app may need the PATH or keys it loads.

## Where things go

```
your-config-folder/
  claude_desktop_config.json            <- now starts the installed copies
  mcp-deepfreeze/
    claude_desktop_config.lock.json     <- what was locked, from what, and the hashes
    claude_desktop_config/
      memory/package.json, package-lock.json
      time/requirements.txt, .python-version
```

The installed copies live in one store, named by the hash of their lock, so
two configs that lock the same tree share one copy:

- Linux: `~/.local/share/mcp-deepfreeze/store` (or `$XDG_DATA_HOME`)
- macOS: `~/Library/Application Support/mcp-deepfreeze/store`
- Windows: `%LOCALAPPDATA%\mcp-deepfreeze\store`

Set `MCP_DEEPFREEZE_HOME` to use another folder. It isn't a cache: clients
start servers from it.

## Two ways to start a frozen server

**Direct (default).** The config starts the installed copy itself, for
example `node /…/store/npm-74aaf2…/node_modules/@modelcontextprotocol/server-memory/dist/index.js`.
Nothing extra runs at start. `verify` checks the copy whenever you run it.

**Run mode** (`--mode run`). The config starts
`python -m mcp_deepfreeze run <lock> <server>`, which re-hashes the installed
copy at every start and refuses to start it if anything changed. If the copy
is missing, it installs it from the lock first. Install mcp-deepfreeze for
good (`uv tool install`) before using it, not through `uvx`.

**Portable run mode** (`--portable`) is for a project config you commit, such
as `.mcp.json`. The config starts `mcp-deepfreeze run mcp-deepfreeze/mcp.lock.json <server>`
with a relative path, and the `mcp-deepfreeze/` folder is committed next to
it. Everyone on the team then runs the same tree, installed on their machine
the first time the server starts. It needs `mcp-deepfreeze` on the PATH, and
a client that starts project servers in the project folder; otherwise set
`MCP_DEEPFREEZE_ROOT` to the project folder.

## Install scripts and downloaded binaries

Some packages run a script when they're installed, usually to fetch or build
a native binary. `package-lock.json` hashes every package tarball, but not
what those scripts produce, so a script that downloads a release asset can
bring a different file on the next install while the lock stays the same.

mcp-deepfreeze handles this in two steps:

- **Off by default.** The tree is installed with scripts off, and `lock`
  names the packages that have one. A server that needs it won't start; for
  example `mcp-server-sqlite-npx` needs `sqlite3`'s script to fetch
  `node_sqlite3.node`. The start test catches this, and `lock` leaves that
  server alone until you add `--allow-scripts`.
- **On, and pinned.** `lock --allow-scripts` installs the tree with scripts
  off first, so every file comes from a hashed tarball, then runs the
  scripts (`npm rebuild`) and hashes every file they add, change or delete.
  Those hashes go into the lock, under the platform they were made on
  (OS, CPU, Node's module ABI and, on Linux, glibc or musl), because a
  prebuilt binary is different on each:

  ```json
  "script_outputs": {
    "linux-x64-node-abi127": {
      "sha256": "f04f8170…",
      "files": { "node_modules/sqlite3/build/Release/node_sqlite3.node": "Fx:c9bd0419…" }
    }
  }
  ```

  Any later install of that lock on the same platform (a teammate in
  portable run mode, a wiped store, `lock` putting back a missing copy) must
  produce the same files, or it's refused and nothing is installed. `verify`
  reports a copy whose scripts wrote something else.

Running `lock --allow-scripts` on a server that's already frozen turns
scripts on and installs again from the same lock, without resolving anything
new. On a platform the lock has no entry for yet, the server still starts,
with a warning, and `verify` says so; running `lock` there adds that
platform's entry, which you then commit. `update --apply` pins the new
script output along with the new tree.

What this can't cover: files a script saves outside the installed copy
(puppeteer's script, for one, puts Chrome in `~/.cache/puppeteer`), and
anything the server itself downloads while it runs. Those are out of reach of
any lock file; if a server does that, point its cache at a folder you
control, or run it in a container pinned by digest.

## In CI

```yaml
- run: uv tool install mcp-deepfreeze
- run: mcp-deepfreeze status .mcp.json --strict   # fails if any server floats
- run: mcp-deepfreeze verify .mcp.json            # fails if the lock was edited by hand
```

`status --json` and `verify --json` give machine-readable output.

## Supported clients

| Client | Config | Notes |
|---|---|---|
| Claude Desktop | `claude_desktop_config.json` | |
| Claude Code | `.mcp.json`, `~/.claude.json` | top-level `mcpServers` in `~/.claude.json` |
| Cursor | `.cursor/mcp.json`, `~/.cursor/mcp.json` | |
| VS Code | `.vscode/mcp.json`, user `mcp.json`, `settings.json` (`mcp.servers`) | |
| Windsurf | `~/.codeium/windsurf/mcp_config.json` | |
| Gemini CLI | `.gemini/settings.json` | |
| Zed | `settings.json` (`context_servers`) | both command shapes |
| OpenAI Codex | `~/.codex/config.toml` | needs Python 3.11+; only `command` and `args` lines are rewritten |

Files with comments (JSONC, common in VS Code and Zed settings) are read but
not rewritten, because that would delete the comments. `lock` prints the new
entries to paste in by hand instead.

## Tested with real servers

Locked, installed and started on 26 December 2026, on Linux:

| Server | How it's started | Packages locked | Result |
|---|---|---|---|
| server-memory | `npx` | 96 | starts, 9 tools |
| server-filesystem | `npx` | 104 | starts, 14 tools |
| server-everything | `npx …@latest` | 83 | starts, 16 tools |
| server-sequential-thinking | `npx` | 113 | starts, 1 tool |
| @playwright/mcp | `npx …@latest` | 3 | starts, 25 tools |
| @upstash/context7-mcp | `npx` | 117 | starts, 2 tools |
| @notionhq/notion-mcp-server | `npx` | 176 | starts, 24 tools |
| mcp-server-time | `uvx` | 33 | starts, 3 tools |
| mcp-server-fetch | `uvx` | 48 | starts, 1 tool |
| markitdown-mcp | `uvx` | 81 | starts, 1 tool |
| serena (from git) | `uvx --from git+…` | 87 + 1 pinned commit | starts, 3 tools |
| mcp-server-git 2025.1.14 | `uvx …@2025.1.14` | 34 | crashes today, as through `uvx`, so `lock` refuses it; with `--as-of 2025-01-20`, 24 packages, starts, 11 tools |
| mcp-server-sqlite | `uvx` | 40 | crashes today, as through `uvx`, so `lock` refuses it; with `--as-of 2025-05-01`, 28 packages, starts, 6 tools |
| github-mcp-server | `docker run ghcr.io/…` | digest | pinned |
| mcp/fetch | `docker run` (Docker Hub) | digest | pinned |

The test suite runs offline against a small local npm registry and a folder
of hand-built wheels. It covers locking, the start test, updates, restoring, run mode, a
swapped package file with the same version (refused at install), and edited
installed files (caught by `verify`). It passes on Linux, macOS and Windows
with Python 3.9 and 3.13.

## Compared with

| Tool | Locks the whole dependency tree | Python servers | Rewrites the config | Checks installed files | Shows what an update changes |
|---|---|---|---|---|---|
| **mcp-deepfreeze** | yes, every package hashed | yes (uv) | yes | yes | yes, package by package |
| [mcp-lock](https://github.com/mcpguards/mcp-lock) | no, top-level tarball only | no | adds `@version` | top-level only | no |
| mcp-audit `lock` | no (planned) | version only | no | no | no |
| [mcp-pin](https://pypi.org/project/mcp-pin/) | no, "the dependency tree underneath still floats" | top-level only | no | no | tool definitions |
| mcpseal, mcppin | no, they lock tool descriptions | n/a | mcpseal adds a proxy | no | tool descriptions |
| [mcp2mcpb](https://pypi.org/project/mcp2mcpb/) | vendors a copy into a Claude Desktop bundle | yes | n/a | no | no |

Tool-description pinning (mcp-pin, mcpseal) and dependency locking catch
different things: a changed tool description is a prompt-injection risk, a
changed package is a code risk. They work well together.

## Limits

- **Trust on first lock.** The lock proves you keep running what you locked,
  not that it was safe when you locked it. `--cooldown` helps; reading the
  `update` diff helps more.
- **Locks are per Python version.** A Python server is locked for one Python
  minor version (the one `uvx` would use, or a newer installed one if the
  server can't run on it), recorded in `.python-version`.
- **Installed copies differ by platform.** An npm lock lists the optional
  packages for every platform, and npm installs the ones for the machine it
  runs on. So in run mode each machine records its own file hashes the first
  time it installs.
- **Run-mode checks trust their own store.** Someone who can rewrite the
  store can also rewrite the install record next to it. `verify` in direct
  mode compares against hashes kept with your config instead.
- Packages installed from git are pinned to a commit, not hashed.
- **Downloads outside the installed copy aren't locked.** That covers files
  an install script writes elsewhere and files a server fetches while it
  runs. See [Install scripts and downloaded binaries](#install-scripts-and-downloaded-binaries).
- **Builds from source may not repeat byte for byte.** An install script
  that compiles (`node-gyp`) instead of downloading a prebuilt binary can
  give a different file each time, which a pinned lock then refuses. If
  that's expected, `restore` and `lock --allow-scripts` pin the new files. Python packages that ship only a
  source archive are built on install too: the archive is hashed, the build
  isn't.
- Docker images from registries that need a login are pinned through the
  `docker` CLI, if it's installed.
- Remote (HTTP) servers and servers that run local code (`node server.js`,
  `uv run`) have nothing to lock and are left alone.

## Development

```sh
python -m pip install pytest
python -m pytest -q                                   # offline: needs node, npm and uv
MCP_DEEPFREEZE_NETWORK=1 python -m pytest -q tests/test_network.py   # real registries
```

The code is plain Python with no dependencies:

| File | Job |
|---|---|
| `launch.py` | reads a launch command (npx, uvx, docker, …) without running it |
| `config.py` | reads and rewrites client configs (JSON, JSONC, TOML) |
| `npm.py`, `pypi.py`, `docker.py` | lock and install for each kind |
| `engine.py` | lock, verify, update, restore, run |
| `smoke.py` | the MCP handshake used by `lock`, `update` and `test` |

## License

MIT
