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

Windows uses explicit protected DACLs at creation and validates foreign read as well as write access before storing or reading transcript bytes. SYSTEM and administrators are trusted. Host deletion probes remain POSIX-only. The full OS/Python CI matrix and real Windows ACL/process tests are acceptance gates; no passing result is asserted here.
