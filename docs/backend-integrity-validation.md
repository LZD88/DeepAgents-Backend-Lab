# Backend integrity validation

Validated on Windows native Python 3.12.14 with the existing repository `.venv` on 2026-12-01. No real sandbox, model, business database, Docker Desktop, or credentials were used. Existing transfer, execution and lifetime checks ran with the new regressions.

## Reproduce

From the repository root with dependencies installed:

```sh
python -m unittest discover -s tests -p "test_*.py" -v
python -m compileall -q file_transfer.py sandbox_config.py sandbox_file_helper.py opensandboxbackend.py opensandbox_test.py sqlitebackend.py statebackend.py
```

On this Windows workspace the executable is `.venv/Scripts/python.exe`. The same platform-independent tests are included by discovery in the existing GitHub Actions Linux/Windows and Python 3.11/3.12 matrix. A local Linux runtime was not executed during this run. The optional OS symlink test is skipped when the Windows account lacks link privileges; deterministic reparse and real hardlink refusal tests still pass.

## Structured file response evidence

`tests/test_file_responses.py` executes the actual checked-in helper through `FakeSandbox`, then verifies every raw helper envelope is valid JSON within its configured UTF-8 byte budget.

- The original 107,999-byte / 1,000-line fixture returns multiple pages. Rejoining pages reconstructs the original content, and every page has valid continuation metadata.
- A 1,000-match grep whose result exceeds 64 KiB returns valid partial matches with `truncated=True`, replacing the old silent 505-of-1,000 behavior.
- Chinese/emoji pages, a >64 KiB source line, exact serialized-byte boundaries, exact/extra/zero match counts, and large `ls`/`glob` results have explicit assertions.
- A transport cut in the middle of JSON becomes a protocol error. A cut after an applied edit reports unknown outcome and requires inspection; the test confirms the edit was applied only once.
- Quotes, shell metacharacters and Unicode stay data. A replacement whose projected result is oversized is refused before creating that result.
- All asynchronous file methods use the same bounded helper, including paginated read, search, edit, listing, glob and parent creation for writes.

The final local suite ran 29 tests successfully, with one expected OS symlink privilege skip. Python compilation and `git diff --check` passed.

The fake runs Python helper code against a temporary filesystem, so these checks cover helper/adaptor behavior and accidental transport truncation, rather than real VM or POSIX shell/network integration. Command timeouts/log limits, host root/link/size protections, overwrite policy and cleanup tests remain enabled.

## SQLite plan and measurements

`tests/test_sqlite_indexed_search.py` constructs an isolated in-memory database with 100,000 unrelated paths and 12 fixed `/notes` files. The test checks `EXPLAIN QUERY PLAN`, actual body-select count, metadata page SQL and traced Python peak allocation. No absolute time threshold is used.

| Item | Observed |
| --- | --- |
| Previous `path = ? OR substr(path,1,?) = ? ORDER BY path` | `SCAN files USING INDEX sqlite_autoindex_files_1` |
| New `path >= ? AND path < ? ORDER BY path LIMIT ?` | `SEARCH files USING INDEX sqlite_autoindex_files_1 (path>? AND path<?)` |
| Candidate metadata | One 256-capacity range page containing 12 rows, plus exact-file lookup |
| Body reads | 12; no unrelated body selects |
| Traced peak Python allocation | 11,058 bytes in the recorded run |
| Target grep elapsed | 0.000511 seconds in the recorded run; environment-specific evidence, not a latency guarantee |

A separate 4-row page fixture verifies multiple keyset pages and that max_count=2 stops after the third matching body establishes truncation. Exactly three matches with no fourth match stays complete after checking the remaining selected candidates. Root, Unicode, similar directory prefixes, exact files, invalid globs and the existing two-connection create/edit contract are covered.

Only selective directory positioning avoids unrelated indexed paths. Root/broad searches still scale with the selected metadata/text, and returned matches consume output-proportional memory. Searches use per-file best effort under concurrent edits rather than a frozen cross-file snapshot; WAL and `BEGIN IMMEDIATE` editing remain unchanged.

## Migration and rollback

There is no SQLite schema/data migration. Close database connections before copying the database and its WAL/SHM files. Deploy `sandbox_file_helper.py` with `opensandboxbackend.py`; the helper is transmitted by the adapter, so no package installation inside the VM is needed. The ordinary command and file-transfer configuration remain in effect. Keep the file response and host path safeguards when rolling back; returning to the old inherited helpers would reintroduce truncated structured success.
