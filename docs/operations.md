# Operate Stoopwatch

Run operator commands in the backend image with the same deployment configuration
and infrastructure credentials. They do not require Docker, an executor or a
new pod. `inspect` and `export` use the supplied Sentry user's current access.
Administrative commands require direct access to Stoopwatch's database credentials;
they never impersonate a different Sentry user to deliver a callback.

## Replicas and storage sizing

Multiple backend pods share PostgreSQL, compatible application versions, deployment
configuration, signing keys and the settings encryption key. UI settings live in
PostgreSQL. Fenced leases prevent concurrent ownership of a command. Total
concurrent commands are replicas multiplied by `worker_concurrency`; each pod's
database pool permits up to `max(4, worker_concurrency + 2)` connections, reserving
capacity for leases and control operations during large transfers.

Scratch holds source/Git data, compressed archive transfers, Git request spools,
agent homes and child-process `TMPDIR`. Size for a checkout plus archive transfer
per active command, multiplied by concurrency. The service account must be able
to write there. `STOOPWATCH_WORK_ROOT` overrides JSON `work_root`; the default is
`/tmp/stoopwatch`. A shared PVC must also support the replicas' placement.

PostgreSQL checkpoints contain private source, skills, evidence and model history
and can be large; provision persistent capacity, I/O and backups accordingly.
Archives stream between scratch and chunked database storage rather than one
database value or one in-memory buffer. Immutable source/skills/evidence are
archived once per stage; later checkpoints store changing agent state. State
polling reads references, not archive contents. Superseded or unattached snapshots
are removed when work advances or terminates; historical references keep theirs.

## Storage and cleanup configuration

| Pod environment variable | JSON field | Behavior |
| --- | --- | --- |
| `STOOPWATCH_WORK_ROOT` | `work_root` | Absolute writable scratch parent. Environment overrides JSON. Size for concurrent recursive clones and archive transfers; no repository-size cap is imposed. |
| `STOOPWATCH_HISTORY_RETENTION_DAYS` | `history_retention_days` | Positive retention age; unset retains the JSON setting, and an empty variable disables retention. Default is no automatic history deletion. |
| `STOOPWATCH_MAINTENANCE_INTERVAL_SECONDS` | `maintenance_interval_seconds` | Positive sweep interval, default 300 seconds. Controls cleanup cadence, not a maximum run duration. |

Scratch can use per-pod `emptyDir`; PostgreSQL must be persistent. A shared scratch
PVC must implement coherent POSIX advisory file locks. Maintenance deletes only
marked Stoopwatch command directories with no live filesystem owner and with a
database-fenced command. It never deletes unknown directories based on age or PID.
Unmarked directories and interrupted diagnostic model-probe scratch require
operator inspection or volume lifecycle cleanup.
Normal completion/cancellation removes per-stage scratch; later stages reconstruct
it from PostgreSQL. Forced kills or OOMs can leave directories for maintenance.
An `emptyDir` survives container restarts within the same pod; it needs no PVC.

History deletion protects queued/running work, pending callbacks and unresolved
dead letters. It removes Stoopwatch run/command data and unreferenced snapshots.
Sentry-owned run mirrors remain in Sentry. An unavailable latest run leaves native
**Start Analysis** and Hunch's **New investigation** available. Selecting an expired
historical run shows that exact run as unavailable, never a replacement report.
No Sentry database rows are rewritten by retention, and manual deletion is not
required to investigate again.

Schema-3 databases can be reused by matching 0.6.0a2 backend/shim packages. If an
older schema requires replacement, stop all backend replicas before replacing
the database or schema; active workers cannot operate against dropped tables.
Existing Sentry mirrors can remain. Fresh stores use a randomized JavaScript-safe
sequence origin, initialized once under a database lock; restarts do not reseed
it. Native UUID and scope checks prevent a reused numeric ID from selecting a
different run. Resetting the store discards its reports and UI-managed settings.

## Callback settlement

Transient network, timeout, rate-limit and upstream service failures retry with
durable backoff. Permanent rejections become `dead_letter`. The safe reason and
scope appear in STDOUT logs, monitoring and Hunch state. A deleted or failed
native mirror is a permanent rejection, not an infinite readiness wait.
Active delivery blocks same-run refinement; a settled dead letter does not.

```sh
stoopwatch deliveries --organization 1
stoopwatch deliveries --organization 1 --status all
stoopwatch retry-delivery --organization 1 --command COMMAND_UUID
stoopwatch abandon-delivery --organization 1 --command COMMAND_UUID
```

Retry retains the original initiating principal and resumes the outstanding
result/hook phase. It cannot bypass revoked permissions, race a leased delivery,
or replay an older result over a newer command. Fix the underlying access or
configuration first. Abandonment explicitly records that delivery was not
completed; it does not manufacture a successful notification. Model execution is
not repeated by either command. At-least-once callbacks can repeat a native
notification if its acknowledgement was lost.

## Inspect, export and delete

```sh
stoopwatch inspect --organization 1 --project 2 --group 3 --run 4 --user 5
stoopwatch export --organization 1 --project 2 --group 3 --run 4 --user 5 --output hunch.md
stoopwatch delete-run --organization 1 --run 4 --revision CURRENT_REVISION
stoopwatch prune-history --days 30
stoopwatch cleanup-scratch
```

Export refuses to overwrite a file. Deletion requires the current revision and
settled terminal work; concurrent admission or delivery prevents deletion. The
explicit `prune-history --days` value is an operator choice, not the default.
Omitting it uses configured retention and does nothing destructive when retention
is disabled. Listing deliveries prints IDs/status/times and safe reasons, never
prompts, source, model messages or credentials.

Omit export's `--output` to write Markdown to STDOUT. Inspect/export recheck the
supplied user's current Sentry permissions. Interrupted model requests are not
automatically replayed; retry or refine explicitly from Hunch tools with a new
request. There is no model-execution retry CLI command; `retry-delivery` only
retries delivery of an existing result.
Only the initiating user can continue or cancel a run. State reads and exports
also reauthorize source access; saved artifacts do not bypass revoked permissions.

## Logs and Sentry monitoring

JSON lifecycle/error messages go to **STDOUT**: queued, started, completed, failed,
cancellation and lease expiry. Completion includes duration, model/tool calls and
token usage. Safe model failures retain HTTP status, finish reason and exception
classification. Logs omit prompts, source, event bodies and credentials; there
are no successful per-tool or per-token info messages.

Set `STOOPWATCH_ERROR_DSN`, `STOOPWATCH_ENVIRONMENT` and `STOOPWATCH_RELEASE` for
Sentry monitoring in the backend and operator CLI. Unexpected failures are
reported; argument errors and expected authorization/conflict responses are
console-only. Argument errors print usage.

```dotenv
STOOPWATCH_ERROR_DSN=https://YOUR_PUBLIC_KEY@YOUR_SENTRY_HOST/YOUR_PROJECT_ID
STOOPWATCH_ENVIRONMENT=production
STOOPWATCH_RELEASE=stoopwatch@0.6.0a2
```

The standard `SENTRY_DSN`, `SENTRY_ENVIRONMENT` and `SENTRY_RELEASE` names also
work. For each setting, `STOOPWATCH_*` takes precedence over `SENTRY_*`, then JSON.
An explicitly empty DSN disables reporting. Without overrides, reporting is off
unless JSON configures it, environment defaults to `production`, and release
detection remains with the SDK. Empty environment/release values remain empty
rather than falling back. Environment changes take effect at process startup.

The [Kubernetes example](../deploy/kubernetes.yaml) imports the `stoopwatch` Secret
with `envFrom`; adding `STOOPWATCH_ERROR_DSN` there enables reporting. Environment
and release can be ordinary pod variables or Secret entries. No monitoring JSON
is required, though an explicit JSON `error_dsn` secret reference is supported.

Use a separate error project. Reporting sends sanitized classifications, IDs and
application frame locations; automatic SDK request capture is disabled. The DSN
remains a secret reference and is not inherited by agent/MCP subprocesses.

See [configuration](configuration.md) for model setup and
[the installation guide](../deploy/sentry/README.md) for deployment checks.
