# Atlas

All-in-one AI Personal Assistant. Local-first, model-agnostic, fully extensible.

## Quick Start

For a Windows source checkout, install Git, Node.js 22.12 or newer and Python 3.11
or newer, then double-click `start-atlas.bat`. On first launch it prepares a project-local
Python environment and installs the desktop dependencies. Atlas's native runtime
and kernel are maintained in this repository; the Hermes CLI integration is a
separate External Agent option.

For end users, use the Windows installer; it includes the backend runtime and
does not require Python to be installed on the target machine.

Before sending a message, open **Settings** and enter an OpenAI-compatible API
base URL and API key. Atlas stores these settings locally under the app data
directory for installed builds, or in the local development data directory.
The key is never part of the release package.

```bash
# Alternative: run the development desktop workflow from a terminal
npm ci
py -3.11 -m venv core/.venv
core/.venv/Scripts/python.exe -m pip install -e core
npm run dev
```

Atlas's engine and kernel are maintained in this repository; the core runtime does
not require an external agent checkout. Optional External Agents are installed
separately and enabled in `[integrations.agents]`.

## Windows Desktop Build

The Windows installer is written to `frontend/windows-release/Atlas-<version>-Setup.exe`.
It creates a desktop/start-menu entry and includes the backend runtime. Build it
from Windows with Node.js 22.12 or newer and Python 3.11 or newer:

```powershell
npm ci
npm --prefix frontend run dist:win
```

The build command starts from clean packaging outputs, bundles the backend,
verifies and stages the pinned official Node 22.23.3 archive, and places the
installer plus `release-manifest.json` in `frontend/windows-release`. To use an
already downloaded archive as a cache input, set `ATLAS_NODE_ARCHIVE` to its
path before running the build; its SHA-256 must still match
`frontend/node-runtime.json`. Python is a build-time prerequisite only.

Atlas stores its installed-app configuration, settings, and database under Electron's per-user application data directory. Development runs continue to use the repository's `config/` and `data/` directories.

The example config binds the API to `127.0.0.1`. MCP tools are optional and may
need Node.js, network access, or provider credentials. The filesystem server
uses the current user's `Documents` folder by default and downloads its MCP
package on first launch. Keep `config/atlas.toml`, user settings, and real API
keys out of release artifacts and source control.

## Project Structure

```
Atlas/
├── core/                 # Python backend
│   ├── atlas/
│   │   ├── engine/       # Atlas native runtime, kernel, and compatibility adapters
│   │   ├── agent/        # Atlas run orchestration and External Agent delegation
│   │   ├── api/          # FastAPI routers (server.py only builds the app)
│   │   ├── models/       # Model catalog and the shared model router
│   │   ├── memory/       # SQLite memory and conversation metadata
│   │   ├── channels/     # Telegram / Slack / Feishu / DingTalk / WeCom / email / webhook
│   │   ├── tools/        # MCP client, computer/browser runtimes, web tools
│   │   └── cli.py        # `atlas run` (headless) and `atlas doctor`
│   ├── pyproject.toml    # Python dependencies and tool configuration
│   └── tests/
├── frontend/             # Electron + React desktop app
├── skills/               # Bundled skills
├── config/               # atlas.example.toml
├── docs/plan/            # active parity, data-ownership and execution guides
└── docs/research/archive/ # historical plans, audits, and migration notes
```
