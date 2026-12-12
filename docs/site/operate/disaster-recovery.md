# Disaster recovery

DataQ is self-hosted, so **you set its recovery point and recovery time**, not a vendor. This
page says what each failure costs, what DataQ does about it on its own, and how to configure
a deployment for the recovery you need.

- **Recovery point (RPO):** how much recent data a failure can lose.
- **Recovery time (RTO):** how long DataQ is unavailable before it works again.

The figures below are ranges with their assumptions, for planning. None is a guarantee: they
depend on your database size, your provider and whether someone is on hand to act.

## What fails, and what it costs

| Component | What DataQ does | What is lost | What you do |
|---|---|---|---|
| **PostgreSQL** (every connection, suite, check, run, result, incident and audit event) | `/readyz` returns 503 so a load balancer stops routing to the API; nothing can be read or written. A run in flight cannot record its result, stays `running`, and is failed by the stuck-run reaper once the database is back | Everything written since your last backup, if the database itself is lost | Restore from a backup or point in time ([Restore](backup-restore-upgrade.md#restore)) |
| **Redis** (the task broker) | Starting a run fails it at once with a dispatch reason. Beat's own publishes ride out a gap of about 35 seconds. Email sign-in codes cannot be sent; single sign-on and access tokens are unaffected. `/readyz` stays ready and reports `broker: unreachable`; the rate limiter and the memory budget fail open | Queued work: a run queued but not yet picked up is failed 30 to 40 minutes after it was queued when the broker holds no messages. Rate-limit counters reset | Restart Redis. Nothing to restore ([below](#redis-holds-nothing-to-restore)) |
| **Worker** | A worker child process killed mid-run (out of memory, most often) fails that run at once with a worker-lost reason. If the whole worker, its container or its node is lost, nothing is left to record the failure: the run stays `running` until the stuck-run reaper fails it, 60 to 70 minutes after it started. A task is acknowledged when a worker takes it, so neither run is handed to the next worker | The runs in flight; start them again | Restart or scale the worker |
| **Beat** (schedules and sweeps) | Nothing is scheduled while it is down. When it returns, each schedule that came due fires **once**, not once per missed slot, and the sweeps resume | Scheduled runs during the outage, collapsed to one per schedule | Restart beat. Run exactly one: a second fires every periodic task twice |
| **API** | Liveness (`/healthz`) restarts a dead process; readiness (`/readyz`) takes an instance that cannot read the database out of rotation | Requests in flight | Run two or more replicas behind the frontend |
| **Secret store** | A run that needs a stored credential fails with a reason naming the secret store (unreachable, sealed or on a standby node) | Nothing, while the store is intact | Restore or reconnect the store. It is the system of record for credentials: a database restored without it brings connections back without credentials ([What to back up](backup-restore-upgrade.md#what-to-back-up)) |
| **Datasource** | A check that cannot reach its datasource, or exceeds the per-query time limit, fails its run with a redacted reason; that run's partial results are discarded | That run's results | Fix the datasource and run again |
| **Alert channel** (Teams, Slack, email, webhook) | Each destination is delivered to independently; one failing never blocks another. A destination whose receiver provably did not take the alert (no connection, a webhook host that did not resolve, a 408, 429 or 503, or a temporary SMTP refusal) is tried once more in the same run, two seconds later at the earliest; the outcome is recorded, and a destination that still failed is retried the next time the same alert fires | That notification, until the alert repeats | Watch each channel's last delivery on the channels page and in admin health |
| **Orchestrator** (ADF, Airflow, dbt) | Missed events are recovered by polling every 10 minutes and a gap sweep every 30 minutes; triggers and gate answers are idempotent per pipeline run | Nothing; bound suites start late, never twice | Fix the event channel; polling covers the gap meanwhile |

The signals for each are on [Observability](observability.md#signals-worth-alerting-on); the
symptoms and fixes on [Troubleshooting](troubleshooting.md).

## Redis holds nothing to restore

Redis is the broker and a set of short-lived counters, never a store of record. No deployment
backs it up, and none needs to:

- **Queued work is lost on a restart.** A run is a database row first; its task in Redis only
  tells a worker to start. A run whose task is lost stays `queued` until the reaper fails it,
  after 30 minutes when the broker is empty, or after 60 minutes otherwise
  (`STUCK_QUEUED_RUN_THRESHOLD_MINUTES`, `STUCK_RUN_THRESHOLD_MINUTES`). The reaper runs every
  10 minutes from beat, so allow up to 10 minutes more, and longer if beat is down too. Start
  the run again; a schedule fires on its next slot.
- **Tasks are acknowledged early, on purpose.** A run that kills its worker (out of memory, say)
  would kill the next one too if it were redelivered, so it is failed instead.
- **Counters reset.** Rate limits and sign-in code quotas start again from zero.

## The secret store is the system of record

Connections keep their credentials in the secret store, not the database: the database holds
only each credential's name. Back the store up with its own tooling (Key Vault and Secrets
Manager do so themselves), and keep the database and the store in step, as
[What to back up](backup-restore-upgrade.md#what-to-back-up) describes.

## Reference tiers

Three ways to run DataQ, from cheapest to most available. Each states its configuration, what
recovery to expect, and why.

### 1. Single host

The prebuilt-image stack (`docker-compose.ghcr.yml`) on one machine, backed up nightly with
the [scheduled-backup script](backup-restore-upgrade.md#scheduled-backups-of-the-prebuilt-image-stack)
and each set copied off the host.

| | Range | Assumes |
|---|---|---|
| RPO | up to 24 hours | a nightly set, copied off the host as soon as it is written |
| RTO | 1 to 4 hours | a new host to provision and the set to fetch; the restore itself takes minutes for a database of a few gigabytes |

Nothing is redundant: a disk, host or Docker failure stops DataQ until it is restored.
Suitable for evaluation and teams that can wait a working day.

### 2. Managed PostgreSQL with point-in-time recovery

The Azure or AWS reference stack, or Kubernetes against a managed database, with the
provider's automated backups and point-in-time recovery turned on
([Azure Database for PostgreSQL](https://learn.microsoft.com/azure/postgresql/backup-restore/concepts-backup-restore),
[Amazon RDS](https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/USER_WorkingWithAutomatedBackups.html)),
**plus** a periodic `pg_dump` kept outside the cloud account. Point-in-time recovery never
leaves the account; a dump does.

| | Range | Assumes |
|---|---|---|
| RPO | minutes, within the retention window | the provider's continuous backup, as its documentation states |
| RTO | 1 to 2 hours | the provider restores to a new server, you point `DATABASE_URL` at it and redeploy; restore time grows with database size |

The reference stacks ship evaluation settings: Azure keeps 7 days of backups; AWS keeps 1 day,
skips the final snapshot and leaves deletion protection off. Raise the retention, take a final
snapshot and turn deletion protection on before production data depends on them.

### 3. High availability

Tier 2, plus:

- **PostgreSQL across zones:** RDS Multi-AZ or Azure zone-redundant high availability. The
  provider fails over to a synchronous standby; Azure documents 60 to 120 seconds with no data
  loss ([Amazon RDS Multi-AZ](https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/Concepts.MultiAZ.html),
  [Azure high availability](https://learn.microsoft.com/azure/postgresql/high-availability/concepts-high-availability)).
- **Redis with automatic failover behind one stable endpoint,** such as a managed primary with
  a replica, so a node loss does not fail new runs until it is replaced. DataQ connects to a
  single `REDIS_URL` and does no Sentinel discovery of its own.
- **Two or more API and frontend replicas.** The Helm chart renders a PodDisruptionBudget for
  each once it runs more than one.
- **Two or more workers,** so a lost worker costs only its runs in flight.
- **Exactly one beat,** restarted by the platform. Its outage misses scheduled ticks, never
  doubles them.

| | Range | Assumes |
|---|---|---|
| RPO | near zero for a zone failure | a synchronous standby; a deleted or corrupted row still needs tier 2's point-in-time restore |
| RTO | minutes for a zone failure | provider failover plus readiness probes moving traffic; a lost region falls back to tier 2's figures in another region |

The reference stacks run PostgreSQL without a standby, a single Redis node and each service from
one replica: reaching this tier means changing those settings, not only the replica counts.

## What DataQ does not offer

- **Multi-region failover.** No deployment runs in two regions at once. If you need to survive
  a region, copy backups to a second region (Azure's
  [geo-redundant backup](https://learn.microsoft.com/azure/postgresql/backup-restore/concepts-business-continuity),
  RDS [cross-Region automated backups](https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/USER_ReplicateBackups.html),
  or a `pg_dump` sent anywhere), keep the secret store's contents there
  too, and rehearse restoring into that region: its RTO is tier 2's.
- **A service-level agreement.** DataQ is software you run, so the availability you get is the
  availability of what you run it on and how you operate it. Your provider's SLAs cover the
  managed services underneath.

## Restore drill

Rehearse a restore on a schedule, into a scratch environment, so the first real one is not
the first one. Each step has to pass:

1. **Restore the newest backup** into a scratch database: on the prebuilt-image stack,
   `backup-local.sh --verify-only`; elsewhere, `pg_restore` into a new database.
2. **The schema revision reads:** `alembic current` prints one revision, no newer than the
   images you would restore with.
3. **The API answers:** start an API on it; `/healthz` returns 200 and `/readyz` returns 200.
4. **The audit chain verifies:** as an admin, `GET /api/v1/admin/audit-events/verify` returns
   `status: ok` (`empty` is fine for a workspace with no chained events; `broken` is the
   failure). If you anchor the chain, its `anchors` can report heads written after the backup
   as missing, as [What a restore loses](backup-restore-upgrade.md#what-a-restore-loses)
   describes.
5. **One suite runs:** with the secret store restored beside it, a suite run succeeds. That
   proves credentials, datasource access and the results path together.
6. **Record the time it took.** That is your measured RTO; compare it with the one you planned.
