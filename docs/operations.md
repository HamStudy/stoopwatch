# Operate Stoopwatch

Run operator commands in the backend image with the same deployment configuration
and infrastructure credentials. They do not require Docker, an executor or a
new pod. `inspect` and `export` use the supplied Sentry user's current access.
Administrative commands require direct access to Stoopwatch's database credentials;
they never impersonate a different Sentry user to deliver a callback.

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

History deletion protects queued/running work, pending callbacks and unresolved
dead letters. It removes Stoopwatch run/command data and unreferenced snapshots.
Sentry-owned run mirrors remain in Sentry; opening an expired run reports missing
service state. No Sentry database rows are rewritten by retention.

## Callback settlement

Transient network, timeout, rate-limit and upstream service failures retry with
durable backoff. Permanent rejections become `dead_letter`. The safe reason and
scope appear in STDOUT logs, monitoring and Hunch state. A deleted or failed
native mirror is a permanent rejection, not an infinite readiness wait.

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

Set `STOOPWATCH_ERROR_DSN`, `STOOPWATCH_ENVIRONMENT` and `STOOPWATCH_RELEASE` for
Sentry monitoring in the backend and operator CLI. Unexpected failures are
reported; argument errors and expected authorization/conflict responses are
console-only. See [configuration](configuration.md) for model setup and
[the installation guide](../deploy/sentry/README.md) for deployment checks.
