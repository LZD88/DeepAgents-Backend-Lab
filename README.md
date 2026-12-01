# DeepAgents Backend Lab

> A focused engineering lab for exploring persistent virtual filesystems, isolated code execution, and pluggable backend protocols in DeepAgents.

![Python](https://img.shields.io/badge/Python-3.11+-3776AB?logo=python&logoColor=white)
![DeepAgents](https://img.shields.io/badge/DeepAgents-0.7.18-111827)
![SQLite](https://img.shields.io/badge/SQLite-Persistence-003B57?logo=sqlite&logoColor=white)
![OpenSandbox](https://img.shields.io/badge/OpenSandbox-Isolated_Execution-7C3AED)

## Why this repository exists

Agent systems need more than an LLM loop. They need a controlled place to read and write files, execute commands, preserve state, and move artifacts across trust boundaries. This repository isolates those infrastructure concerns into small, inspectable backend experiments.

It complements the production-oriented `ChipChain-Procurement-Agent` project: ideas are validated here first, then integrated into a larger multi-agent application with lifecycle management, observability, persistence, and guardrails.

## Implementations

| Module | Purpose | Persistence | Execution isolation |
| --- | --- | --- | --- |
| `statebackend.py` | Minimal DeepAgents chat using the built-in `StateBackend` | LangGraph in-memory checkpoint | No |
| `sqlitebackend.py` | Backend protocol implementation backed by SQLite virtual files | SQLite file or memory DB | No |
| `opensandboxbackend.py` | DeepAgents `BaseSandbox` adapter for OpenSandbox | Sandbox lifecycle | Yes |
| `opensandbox_test.py` | End-to-end sandbox, command, file and interpreter smoke test | Ephemeral sandbox | Yes |

## Architecture

```mermaid
flowchart LR
    A[Deep Agent] --> P[Backend Protocol]
    P --> S[StateBackend]
    P --> Q[SQLiteBackend]
    P --> O[OpenSandboxBackend]
    Q --> DB[(SQLite Virtual Files)]
    O --> X[Isolated Sandbox]
    X --> C[Commands]
    X --> F[Files]
    X --> I[Code Interpreter]
```

## Engineering focus

- Protocol-oriented backend design instead of coupling agents to a concrete filesystem.
- Thread-safe SQLite access for read-modify-write operations used by LangGraph worker pools.
- Command execution and file transfer primitives compatible with DeepAgents sandbox helpers.
- Explicit network policy and sandbox lifecycle management.
- Small runnable examples that make backend trade-offs easy to compare.

## Quick start

```bash
python -m venv .venv
# Windows: .venv\Scripts\activate
# macOS/Linux: source .venv/bin/activate
python -m pip install -r requirements.txt
```

Copy `.env.example` to `.env` and provide only the credentials required by the example you want to run.

```bash
python statebackend.py
python opensandbox_test.py
python opensandboxbackend.py
```

`SQLiteBackend` is designed to be imported by tests or another DeepAgents application:

```python
from sqlitebackend import SQLiteBackend

backend = SQLiteBackend("agent-files.sqlite")
backend.write("/notes/plan.md", "# Execution plan")
```

## Security note

Do not commit `.env` files or API keys. OpenSandbox examples use `SANDBOX_DOMAIN` (default `http://127.0.0.1:18080`) and require `SANDBOX_API_KEY`; there is no embedded credential. In this workspace the existing VirtualBox/OpenSandbox VM is managed by the sibling Agent project's `start_web.py`. Start that first; this lab does not install/start Docker Desktop or a sandbox server.

## Confined host file exchange

`upload_file_from_local` reads only from `LAB_IMPORT_ROOT`; `download_file_to_local` writes only to `LAB_EXPORT_ROOT`. Defaults are `agent_workspace/imports` and `agent_workspace/exports` inside this repository. Paths passed to the tools are relative to their respective directory, or absolute paths already inside it. For example, place a manually selected CSV into `imports/input.csv`, ask to upload `input.csv` to `/tmp/input.csv`, and save a generated result using `report/result.csv` under exports.

The host enforces the boundary independently of model instructions:

- Parent traversal, outside paths, Windows drive-relative paths, alternate streams, reserved devices, symlinks and reparse points are rejected. Existing hardlinked files are rejected too.
- Credential locations and names such as `.env*`, `.ssh`, `.aws`, `.netrc`, `.npmrc`, private key formats and credential JSON files cannot be transferred. This is a name-based protection, not a guarantee that an arbitrary business file contains no sensitive content; the operator selects files for imports.
- Each file is limited to 5 MiB by default (`LAB_TRANSFER_MAX_BYTES`); uploads use bounded reads and downloads stop the remote byte stream when the limit is crossed.
- Existing exports cannot be overwritten by default. Only an operator's `LAB_ALLOW_OVERWRITE=true` enables replacement; the model cannot change this setting. New exports use exclusive creation; explicit replacements use a sibling temporary file and atomic replace.

Use private directories writable only by the user running the lab. Do not select a home directory or repository root as a transfer root. Link checks reject existing escapes, but do not provide an OS sandbox against a hostile local process concurrently replacing parent directories. Untrusted local users require separate OS accounts and directory permissions. The main procurement project's file transfer path is independent of this experiment.

## Resource lifetime and execution

`opensandboxbackend.py` and the real smoke script kill only their self-created sandbox in cleanup and then close local HTTP resources. Model construction failure, exceptions, Ctrl+C and normal chat exit use the same cleanup. A remote cleanup failure is reported; the server-side TTL is a fallback, and cleanup cannot be guaranteed after forced process termination.

`SANDBOX_TIMEOUT_SECONDS` defaults to 600, `SANDBOX_COMMAND_TIMEOUT_SECONDS` to 120. Commands must have a finite 1–1800 second timeout. `SANDBOX_OUTPUT_MAX_BYTES` defaults to 64 KiB; returned output is truncated with `truncated=True`, and unknown completion codes return a nonzero status. The SDK receives the remote execution object before this adapter truncates its logs, so this cap bounds the adapter return rather than promising a remote process cannot generate more logs.

File protocol operations use the checked-in `sandbox_file_helper.py` through a separate complete JSON envelope. User paths, text and locally compiled include-glob expressions are base64-encoded data; they never become shell/Python source. The helper uses only the remote Python standard library. Its serialized UTF-8 envelope shares the configured 64 KiB default response budget, but is bounded before transmission. A malformed or transport-truncated envelope returns an explicit protocol error. Plain `execute()` retains its existing bounded log and timeout behavior.

| Operation | Bound and continuation |
| --- | --- |
| `read(path, offset=0, limit=2000)` | Returns whole source lines that fit the response, with `start_line`, `end_line`, `total_lines`, and `next_offset`. Continue using `next_offset` until it is `None`; a budget-limited page can contain fewer than `limit` lines. Offsets are zero based. |
| Very long line / binary read | A line that cannot fit, non-UTF-8 text, or a file over the file byte limit returns an explicit bounded error. There is no partial-line success. A scan may reject an oversized line beyond the requested window while determining the total line count. |
| `grep` | Literal text search. `max_count` and serialized response bytes both bound results. An additional matching line establishes `truncated=True`; an exact count with no omitted matches is complete. If one matching line cannot fit, an explicit error replaces partial success. Binary files are skipped; oversized text files/lines fail explicitly. |
| `ls` / `glob` | These SDK result types have no truncation/continuation field. A result set or entry that cannot fit returns a bounded error instructing the caller to narrow the directory/pattern. No silently partial listing is returned. |
| `write` / `edit` | Written content and resulting edited files are bounded by the file byte limit (5 MiB default). Inline helper request data (path, search pattern, replacement strings) has a 32 KiB cap to keep shell invocation bounded; larger replacements need smaller edits. Acknowledgements are checked before mutation; failed transport after a mutation says to inspect the file before retrying. No automatic write/edit retry occurs. |

Remote recursion is limited to 128 levels and does not descend through symlinks. Ordinary command timeouts still bound long traversals. This file helper does not change the separate host import/export roots, link refusal, file size or overwrite policy.

Async methods use the same helper and finite timeouts. Python cannot forcibly stop an already-running synchronous SDK call in a worker thread; a timed-out mutation therefore reports an unknown outcome and must be inspected before retrying. The remote command still receives the configured finite server timeout.

## SQLite search and contract checks

SQLite lists and globs fetch metadata only. Exact files use a primary-key lookup; directory descendants use the binary half-open range `[directory + '/', directory + '0')`, so `/notes` never includes `/notes2`, including with Unicode directory names. Metadata is traversed in path-keyset pages of 256 by default (`metadata_batch_size`, 1–4096). Grep first filters the requested directory and glob, then reads matching bodies one at a time and stops once an additional match establishes truncation. Glob retains only matching metadata for its modification-time sort; returned matches/listings still require memory proportional to the output. A root-wide or broad query still traverses its selected metadata and text; this is not a full-text index.

Searches release the connection lock between metadata pages and body reads. They retain best-effort per-file reads under concurrent creates/edits rather than promising a cross-file snapshot; newly inserted paths before the keyset cursor may be absent from the current search. `BEGIN IMMEDIATE` protects read-modify-write operations across independent SQLite connections, with WAL and a 5 second busy timeout. Call `close()` or use `with SQLiteBackend(path) as backend:`. Files remain shared within the chosen database; select separate databases for isolation. The query plan and isolated 100,000-path measurements are recorded in [docs/backend-integrity-validation.md](docs/backend-integrity-validation.md).

The three backends share read, paginated read, edit ambiguity, replacement count, listing, glob and grep contracts. Their write lifetime differs: State and OpenSandbox support overwrite, while this SQLite implementation retains create-only `write` and uses `edit` for changes. State is tested inside a real LangGraph graph; the OpenSandbox adapter uses a fake transport that runs the actual trusted Python file helper payloads directly against a temporary tree. This exercises adapter/protocol behavior; it does not validate the remote network, POSIX shell execution or actual VM integration.

Run the offline checks from the repository root:

```powershell
python -m unittest discover -s tests -p "test_*.py" -v
python -m compileall -q file_transfer.py sandbox_config.py sandbox_file_helper.py opensandboxbackend.py opensandbox_test.py sqlitebackend.py statebackend.py
```

GitHub Actions runs those checks on pushes and pull requests, on Linux/Windows with Python 3.11/3.12. It needs no model, sandbox or repository secrets and does not run `opensandbox_test.py`; that real smoke is an explicit manual command against the configured VM. The OS symlink test is skipped if the Windows runner account lacks symlink privileges; a deterministic reparse-point test and a separate real hardlink test still cover those refusal paths.

Migration is configuration-only plus SQLite WAL files: no stored file rows are rewritten. Keep SQLite database, `-wal` and `-shm` together while it is open; close all connections before copying a backup. Rollback can use the same database schema; do not replace the hardened transfer tools with unrestricted tools in a deployed application.
