# Session consistency evaluation (experimental)

The existing JSON transcript store is unchanged. This experiment uses only
synthetic metadata and temporary SQLite databases, with no new dependencies.

## What the prototype evaluates

- Independent SQLite connections coordinate via atomic conditional updates.
- Workspace + session ID isolates records. Revisions and random owner tokens
  fence stale writers, resumes, and deletions; tombstones prevent ID reuse.
- A pending effect is committed before external work. Its result and new
  checkpoint must be committed together after independent verification.
- An abandoned owner remains fenced until the trusted caller establishes
  that its execution lease is gone and reconciles any pending effect.
- Process exit tests distinguish committed intent from an uncommitted
  transaction. Journal mode DELETE avoids persistent WAL sidecars in this
  experiment; this is not a performance recommendation.

## Reproduce

```sh
python -m unittest discover -s tests -p test_experimental_session_index.py -v
```

The regular CI matrix also discovers these tests.

## Production gates (all remain open)

1. Reuse secure Windows handle I/O; verify confidentiality (not only foreign
   write access) of the database, directory and every SQLite sidecar before
   enabling real transcripts. Reject unsupported filesystems or ACLs.
2. Bind ownership to the existing OS workspace execution lease. Recovery
   must require verified lease ownership, not timestamps or a model claim.
   Integrate the same fencing into resume, deletion, host sync and all GC
   paths. Revalidate authorization and revision under the write transaction.
3. Design versioned migration of JSON/gzip records with checksums, rollback
   and existing ownership semantics; test database corruption, disk full,
   concurrent migration and upgrade/downgrade. Evaluate contention and
   storage growth before choosing journal mode.
4. Define safe agent-loop boundaries, persisted budget counters, provider
   history validation, mutation-journal reconciliation and durable operation
   IDs. Never automatically replay Bash or ambiguous external effects.
5. Test real Windows ACLs and process termination, multiple competing
   processes, failpoints around writes, and compatibility with current MCP
   behavior. Retain the existing store until these gates pass.

The prototype does not verify external effects itself, authorize users,
protect transcript data, or provide exactly-once execution. It does not
automatically expire owners, migrate real data, or enable Windows sessions.

## Production implementation in this PR

The production path intentionally keeps the existing JSON/gzip format rather than opening SQLite databases containing secrets before sidecar confidentiality is proven. Per-session native leases are held across recorded execution; maintenance tries the same lease without waiting. Revisions plus the exact metadata and sanitized transcript are rechecked after claim. The metadata digest is the publication point: a previous snapshot remains until the new metadata is durably written. Checkpoints occur at tool boundaries (bounded snapshots, not an append-only delta log).

A pending side effect stores a transaction ID selected before child launch. The recovery MCP operation acquires the workspace and session leases, checks ownership and expected revision, matches the exact journal record and appends a recovery result without replay. Unknown or conflicting journal results remain blocked; missing evidence requires explicit independent host attestation. Ordinary delegation cleanup refuses to clear journal records matching a recoverable pending session. Automatic session deletion and host deletion sync preserve such pending sessions. Explicit deletion or acknowledgement remains an operator decision. Contract-bound sessions remain non-resumable. Resume starts a new bounded delegation, not an automatic continuation of an interrupted process or its exact resource counters.

Windows uses explicit protected DACLs at creation and validates foreign read as well as write access before storing or reading transcript bytes. SYSTEM and administrators are trusted. Host deletion probes remain POSIX-only. The full OS/Python CI matrix and real Windows ACL/process tests are acceptance gates. The implementation passed these gates as recorded below.

## Acceptance matrix for maintainers

| Gate | Regression evidence required |
| --- | --- |
| Native lease / ownership | Real subprocess exclusion and abrupt exit, four-process 80-update contention, stale revision / same-timestamp deletion, scope retention during initialization |
| Windows confidentiality | Real Windows foreign-read ACE denial, safe reads/writes and lock release on Windows CI |
| Process crash | Actual tool subprocess and journal with injected provider responses; terminate before tool dispatch, after a real edit and before post-effect checkpoint, and after the durable tool response |
| No blind replay | Match the exact transaction ID and file digest; resume with a fresh provider response without re-running the completed tool; unknown or conflicting effects require independent review |
| Upgrade | Read legacy JSON and gzip, publish a revision and digest on next save, retain the previous committed snapshot on publication failure |
| Disk overhead | Skip duplicate transcript/intent checkpoints; ordinary hot snapshots reuse verified raw bytes; no wall-clock performance claim without measurement |
| Terminal failure | Persistence errors after mutation report the transaction ID and DO NOT RETRY, not a false success |

Tests are intended to execute in the existing OS/Python CI matrix; a queued or cancelled run is not acceptance evidence. Do not mark README TODOs complete until a full run against the final commit is green. Keep the PR unmerged if platform acceptance is unavailable. Mixed-version writers are not supported; stop older servers before upgrade and back up the private session store. The experimental SQLite index remains evaluation-only.

## Recorded acceptance and release notes

- Implementation: `ad78ad13fe6354f4b3f4d66409cf29ac5b448951`; merged by PR #41 in `a3ef7731caf06aca46e14aef226f24de2ce59cc2`.
- [CI run 48361645647, attempt 2](https://github.com/PsChina/deepseek-as-subagent/actions/runs/48361645647): all nine Linux, Windows and macOS jobs across Python 3.10–3.12 succeeded. The suite contains 702 discovered tests, with platform-specific skips. Initial failures were fixed; two cancelled macOS jobs were subsequently rerun.
- Added Windows confidential session persistence; per-session process exclusion and revision fencing; durable tool-boundary checkpoints and explicit reconciliation; retention protection and reduced duplicate checkpoint writes; legacy snapshot compatibility and real process crash regression coverage.
- Limits: no SQLite production migration, automatic replay of arbitrary side effects, mixed-version writers, or Windows host-conversation deletion probes. No measured throughput benchmark is claimed. A release tag or distribution publication requires separate verification.

## Windows host-deletion sync follow-up (CI verified)

The previous PR's POSIX-only host sync limitation is addressed by enabling native registry locks on Windows, validating local host directory/file handles and rejecting reparse-point traversal. Codex and Claude require an observed-positive witness tied to the same store's path and directory identities, followed by two successful negative scans at least 60 seconds apart. Antigravity uses its existing authenticated loopback RPC. This is conservative best-effort detection, not an authoritative local deletion event: missing or unreadable stores, incomplete scans and first-time missing conversations are kept. Windows host registry/witness state lives inside the confidential sessions root. Merged by PR #42 in `9be7ae2737b4b24f71219d61572323c9a17f652e`; all nine Linux, Windows, and macOS jobs across Python 3.10–3.12 passed in [CI run 48443980317](https://github.com/PsChina/deepseek-as-subagent/actions/runs/48443980317) (2026-12-10). Actual installed host applications still require field acceptance. No host content is deleted by this feature; only eligible DeepSeek sub-sessions are removed.
