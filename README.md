# Braid

[简体中文](./README.zh-CN.md)

Braid is an Agent Harness written in Python, with its architecture based on [pi](https://github.com/earendil-works/pi).

Braid provides the core pieces for running an agent: model calls, tool execution, session management, and terminal interaction. The runtime is available through the Python API, command line, JSON event stream, stdin/stdout RPC, and HTTP service.

## Features

- **Model access**: OpenAI-compatible endpoints and Anthropic adapters, including streaming responses and tool calls.
- **Agent runtime**: model interaction, tool execution, turn state, and task cancellation.
- **Session management**: session trees, persistence, and context compaction.
- **Tools and extensions**: built-in tools, MCP servers, and lifecycle hooks.
- **Interfaces**: CLI, terminal UI, Python API, JSON events, stdin/stdout RPC, and HTTP service.
- **Execution controls**: tool permissions and sandboxed execution.

## Installation

### macOS / Linux

Install the latest version:

```
curl -fsSL https://github.com/kleeper914/braid/releases/latest/download/install.sh | bash
```

Install a specific version:

```
curl -fsSL https://github.com/kleeper914/braid/releases/latest/download/install.sh | BRAID_VERSION=0.1.0 bash
```

### Windows

Install with PowerShell:

```
irm https://github.com/kleeper914/braid/releases/latest/download/install.ps1 | iex
```

Install a specific version:

```
$env:BRAID_VERSION = "0.1.0"
irm https://github.com/kleeper914/braid/releases/latest/download/install.ps1 | iex
```

The native sandbox currently supports macOS and Linux. Windows can install and use the command line, while sandboxed tool execution requires WSL 2.

### Initialization and authentication

Create the global configuration directory:

```
braid setup
```

Configure model credentials and check the installation:

```
braid auth login deepseek
braid doctor
```

Start the interactive terminal:

```
braid
```

`braid auth login` can save credentials in the system keychain. You can also provide keys through environment variables such as `DEEPSEEK_API_KEY` and `OPENAI_API_KEY`.

`braid doctor` checks the local installation and credential configuration, reports the credential source, and does not make network requests.

### Uninstall

Remove the command installed by `uv tool` and the global data directory:

```
braid uninstall
```

The command prints the tool and data paths, then asks for confirmation. It removes the `uv tool` installation first and `~/.braid/` second. If the tool removal fails, the data directory is left untouched.

Use `--keep-data` to remove only the command and keep `~/.braid/`. Use `--yes` in scripts. `BRAID_AGENT_DIR` replaces the default data directory, and the command shows and removes that path.

`braid uninstall` does not remove credentials from the system keychain. Run `braid auth logout <provider>` first if the credentials should be deleted too. When run from a source checkout, the command keeps the checkout in place and removes only the data directory.

## Usage

Braid supports interactive and non-interactive use.

### Command line

```
# Start the interactive terminal
braid

# Send a task directly
braid "Explain the session persistence design"

# Non-interactive mode
braid -p "Summarize the failing tests"

# JSON event output
braid --mode json "List the available tools"

# Start the HTTP service
braid serve --port 4096 --token local-dev
```

`local-dev` is only an example for local development. Production deployments should use a secure access token and configure network access for their environment.

### Debugging with the faux provider

Braid includes a faux provider for testing the agent execution flow without connecting to a real model service. Run the following command from the repository root:

```
uv run braid -p --model faux/faux-1 \
  --script fixtures/scripts/hello.json \
  --no-session "Hello"
```

## Configuration

Braid uses JSON for global and project-level configuration.

| File                          | Purpose                        |
| ----------------------------- | ------------------------------ |
| `~/.braid/settings.json`      | Global configuration           |
| `<project>/.braid/settings.json` | Project-level configuration |
| `mcp.json`                    | MCP server definitions         |
| `~/.braid/permissions.json`   | Global permission rules        |
| `<project>/.braid/permissions.json` | Project permission rules |

Global configuration applies to every project. Project configuration overrides the values needed for the current project.

### Permission rules

Each `permissions.json` uses three arrays with Claude Code rule syntax:

```json
{
  "version": 1,
  "allow": ["Read", "Bash(git status *)"],
  "ask": ["Bash(git push *)", "WebFetch"],
  "deny": ["Read(./.env)", "Bash(rm -rf *)"]
}
```

`braid setup` writes default rules to the global file. Use `/permission-rules` in the REPL or TUI to list rules, add a rule, remove a rule, or move one between `allow`, `ask`, and `deny`. The fixed precedence is `deny > ask > allow`; a narrower `allow` rule cannot override a broader `deny` or `ask` rule.

`/permission-mode` switches between `default`, `auto`, and `full`. `default` keeps the workspace sandbox and asks the user before an operation crosses the boundary. `auto` keeps the same sandbox and sends approval requests to an independent reviewer. `full` removes the default sandbox and stops routine approval prompts; explicit `deny` rules still apply. Use `--project` or `--global` to persist the mode, or `braid --permission-mode <mode>` at startup.

### Custom provider

The following example adds an OpenAI-compatible provider and model:

```
{
  "providers": {
    "gateway": {
      "base_url": "https://gateway.example.com/v1",
      "env_key": "GATEWAY_API_KEY"
    }
  },
  "models": {
    "gateway/chat": {
      "context_window": 128000,
      "max_tokens": 16384
    }
  }
}
```

Write this content into the global or project-level `settings.json`, then set the matching environment variable:

```
export GATEWAY_API_KEY="your-api-key"
```

### Configuration loading rules

Configuration is merged in the following order, with later sources overriding earlier ones:

1. Built-in defaults
2. Global `~/.braid/settings.json`
3. Project-level `.braid/settings.json`
4. Additional JSON files passed through `--config`
5. Environment variables
6. Command-line arguments

When a JSON file is malformed or a value is invalid, Braid reports the file path and field path in the error message.

Older versions used `config.toml`, which is no longer supported. Move the existing configuration to `settings.json`. When the global directory contains a legacy file, `braid setup` stops and prints migration instructions.

### API keys and security

Credentials are resolved in the following order:

1. Request parameters
2. Environment variables
3. System keychain
4. Static API key in `settings.json`

Global `settings.json` can store a static `api_key` for a remote provider. Project configuration may be committed to a code repository, so its static API key is accepted only for `127.0.0.1`, `localhost`, and `::1`.

For remote services, use environment variables or the system keychain to store secrets. Do not commit real API keys to a repository.

Braid's product CLI does not provide an `--api-key` argument, which keeps keys out of process listings and shell history. Use `braid auth login <provider>` or an environment variable when you need to supply a key.

### Global directory

`braid setup` creates the following global directories and configuration files:

| Path                     | Purpose                                      |
| ------------------------ | -------------------------------------------- |
| `~/.braid/settings.json` | Global JSON configuration                    |
| `~/.braid/permissions.json` | Global permission rules                   |
| `~/.braid/agents/`       | Global subagent definitions                  |
| `~/.braid/sessions/`     | Session files, grouped by working directory  |
| `~/.braid/skills/`       | Global skills, one subdirectory per skill    |

`braid setup` can be run repeatedly. An existing `settings.json` is left intact, and existing directories are not moved or cleared.

Set `BRAID_AGENT_DIR` to use a different global directory.

### Project rule files

Braid loads rule files from the following locations:

- `~/.braid/AGENTS.md`
- `AGENTS.md` or `CLAUDE.md` in each directory from the current working directory up to the filesystem root
- Additional instruction files listed in the `instructions` field of `settings.json`

When a directory contains multiple candidate files, Braid reads only the one with the highest priority.

Use `--no-context-files` to skip rule file loading during debugging. Use `--append-system-prompt` to add temporary instructions.

## Project structure

Braid uses a uv workspace to manage six Python packages:

| Package              | Python module        | Responsibility                                                    |
| -------------------- | -------------------- | ----------------------------------------------------------------- |
| `braid-ai`           | `braid_ai`           | Model interfaces, message types, streaming events, and provider adapters |
| `braid-agent`        | `braid_agent`        | Agent loop, turn state, tool execution, and task cancellation     |
| `braid-coding-agent` | `braid_coding_agent` | Command line, session management, coding tools, configuration, permissions, extensions, and service interfaces |
| `braid-durable`      | `braid_durable`      | Memory extraction, candidates, consolidation proposals, approval, and provenance tracking |
| `braid-mcp`          | `braid_mcp`          | MCP client with stdio, Streamable HTTP, HTTP+SSE, and WebSocket support |
| `braid-tui`          | `braid_tui`          | Differential terminal rendering, ANSI width calculation, and cursor positioning |

Package dependencies:

```mermaid
graph TD
    AI["braid-ai"]
    AGENT["braid-agent"]
    CODING["braid-coding-agent"]
    DURABLE["braid-durable"]
    MCP["braid-mcp"]
    TUI["braid-tui"]

    AGENT --> AI
    CODING --> AI
    CODING --> AGENT
    CODING --> MCP
    CODING --> TUI
    CODING -. optional .-> DURABLE
    MCP --> AI
```

`braid-durable` uses only the standard library; `braid-coding-agent` loads it through an optional extra.
`braid-mcp` depends only on `braid-ai` within the workspace; `braid-tui` has no other workspace dependencies.

## Development

### Environment setup

Source development uses Python 3.12 and [uv](https://docs.astral.sh/uv/).

After cloning the repository, run the following commands from the project root:

```
uv sync
uv run braid setup
uv run braid doctor
```

`uv sync` installs the six workspace packages in editable mode, along with development tools such as Ruff, Pyright, and pytest.

Put temporary files in `tmp/`. Put intermediate files generated during verification in `.scratch/`.

You can also run the current source through uv without installing the command-line tool separately:

```
uv run braid
uv run braid "Explain the session persistence design"
uv run braid -p "Summarize the failing tests"
uv run braid --mode json "List the available tools"
uv run braid serve --port 4096 --token local-dev
```

### Checks and tests

Run the full checks:

```
make verify
```

The pull request checks use separate Linux and macOS entry points:

```
make fast-check
make platform-check
```

`make fast-check` runs Ruff, the format check, Pyright, the unit and core logic tests, and the sandbox suite on Linux. `make platform-check` runs the Seatbelt suite on macOS.

The test suite is split by execution cost:

| Command                    | Scope                                                |
| -------------------------- | ---------------------------------------------------- |
| `make test-fast`           | Unit tests and core logic                            |
| `make test-integration`    | Multi-module flows, MCP lifecycle, and CLI integration |
| `make test-slow`           | Packaging, installer, and pseudo-terminal tests      |
| `make test-sandbox-linux`  | Sandbox tests on Linux                               |
| `make test-sandbox-macos`  | Seatbelt profile and enforcement                     |

All test targets use pytest-xdist with `--dist loadfile`. Set `PYTEST_WORKERS` to override the worker count.

You can also run each static command separately:

```
uv run ruff check .
uv run ruff format --check .
uv run pyright
uv run pytest -q
```

Tests marked `network` are excluded from the normal test run by default. To access real services, run them separately:

```
uv run --env-file .env pytest tests/test_mcp_live.py -m network -q -s
```

Real endpoint tests require credentials for the corresponding provider. Do not write API keys or personal data into test files.

Branch pushes and pull requests run `.github/workflows/ci.yml`. Ubuntu runs `make fast-check`; macOS runs `make platform-check`. `.github/workflows/full-tests.yml` runs `make verify` on Ubuntu and macOS every day at 18:00 UTC and on manual dispatch. A release tag waits for this full workflow before publishing.

### Build and release

Build and check the release artifacts:

```
make dist
make smoke
make release
make checksums
```

The commands serve the following purposes:

| Command                         | Purpose                                                      |
| ------------------------------- | ------------------------------------------------------------ |
| `make dist`                     | Build wheels and source archives for the six packages        |
| `make smoke`                    | Install the six wheels in a clean environment with locked runtime dependencies and test initialization and a single faux request |
| `make release`                  | Run the full verification, clean-environment installation check, version check, and generate checksum files |
| `make checksums`                | Generate SHA256 checksum files for release artifacts         |
| `make release-check TAG=v0.1.0` | Check that the Git tag matches the versions of all six packages |

Run `make install` from the repository root to build the six packages and install the local release artifacts into an isolated uv tool environment. The command also updates the Shell `PATH` when needed and runs `braid setup` at the end.

### GitHub Release

Pushing a Git tag that matches `v*`, or manually dispatching the `Release` workflow, runs `.github/workflows/release.yml`.

The release process publishes the six packages to PyPI and provides the following files in the GitHub Release:

- Wheels for the six Python packages
- Source archives for the six packages
- The macOS/Linux installer
- The Windows PowerShell installer
- The `SHA256SUMS` checksum file

The installers download the release files from the corresponding GitHub Release and verify their integrity.

Before the first release, create the `pypi` environment in GitHub Actions and add a PyPI Trusted Publisher for each of the six projects: `braid-ai`, `braid-agent`, `braid-coding-agent`, `braid-durable`, `braid-mcp`, `braid-tui`. PyPI matches the repository name and workflow filename exactly: use owner `kleeper914`, repository `Braid`, workflow `release.yml`, and environment `pypi`.

PyPI keeps one pending publisher per repository, workflow, and environment combination, so the six new projects are bootstrapped one at a time. Register the pending publisher for `braid-ai` and dispatch the workflow, then register the pending publisher for the next project and dispatch again. `uv publish` runs with `--check-url`, so files already on PyPI are skipped on later runs. The first successful upload converts the pending publisher into a normal trusted publisher for that project.
