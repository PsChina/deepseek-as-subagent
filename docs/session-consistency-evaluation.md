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
