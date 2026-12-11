# Upgrade, back up & roll back

DataQ's PostgreSQL database holds every connection, suite, check, run, result, incident and
audit event. This page covers keeping a copy of it, moving between releases on it, undoing a
release, and restoring the copy.
For what each failure costs and the recovery to plan for, see
[Disaster recovery](disaster-recovery.md).

## How releases work

- Releases are tagged `vX.Y.Z` ([Semantic Versioning](https://semver.org/)); the backend and
  frontend images carry the same tag. Pin a tag; never run `latest`.
- The [changelog](../reference/changelog.md) lists every change. Read every **Breaking** entry
  between the version you run and the target, and note any one-time step an entry names.
- Each release states one **Rollback** line:
  ```
  Rollback: previous images on this schema — yes · DB restore needed — no · downgrade target 49bd96efd9fc
  ```
  *Yes / no* is the default. A release that breaks either half says so with the other answer
  and a **Breaking** entry explaining what a downgrade loses.
- Migrations only add to the schema (a nullable column, a default, a table, an index). A column
  is removed in a later release than the code that stopped reading it. So **the previous
  release's images run correctly on the new schema**, which is what makes upgrades and
  rollbacks cheap.

## What to back up

| Deployment | Database | Stored credentials | Also |
|---|---|---|---|
| Prebuilt-image stack (`docker-compose.ghcr.yml`) | `pg_dump` of `dataq`, or the `postgres/` directory under `DATAQ_DATA_DIR` with the stack stopped | the `openbao/` directory under `DATAQ_DATA_DIR`: the vault's raft data and its seal key, together | the compose file and `.env`; the generated CA in the `ghcr_local_ca` and `ghcr_local_ca_key` volumes (without **both**, the stack mints a new CA and every client must trust it again — `scripts/local-ca.sh`) |
| Cloud, with Key Vault, Secrets Manager or a managed OpenBao/Vault | a Postgres snapshot or `pg_dump` | nothing to dump: the vault is the system of record with its own backup. Keep the vault and the database in step — every connection stores its `*_secret_name` | the OpenTofu state and the api, worker and beat environment |
| `SECRET_STORE=env` (evaluation only) | `pg_dump` | the environment itself | — |

A database restored without its secret store brings every connection back **without a
credential**; re-enter each one with **Re-authenticate**.

### The database: `pg_dump -Fc`

The custom format restores selectively and in parallel, and carries the schema version with
the data.

```bash
pg_dump --format=custom --no-owner --no-privileges \
  --dbname "postgresql://dataq@<host>:5432/dataq" \
  --file "dataq-$(date -u +%Y%m%dT%H%MZ).dump"

# prebuilt-image stack: inside the container, so the client matches the server
docker compose -f docker-compose.ghcr.yml exec -T postgres \
  pg_dump -U dataq --format=custom --no-owner --no-privileges dataq > dataq.dump
```

`--no-owner --no-privileges` lets the dump restore into a database owned by another role, which
is what a new environment or a managed Postgres gives you. The dump holds personal data
(members' emails, failed-row samples): keep it `0600` and encrypt it before it leaves the host.

Back up **before every upgrade**, and on a schedule that matches how much history you can
re-create (a nightly dump loses at most a day). On a managed Postgres, turn on point-in-time
recovery **and** keep a logical dump: PITR never leaves the cloud account; a dump does.

A dump is one consistent snapshot, including `alembic_version` and the audit chain's head. It
does not contain:

- **runs in flight** — restored as `running` with no worker; the stuck-run reaper fails them;
- **queued work** — the queue lives in Redis, which is not backed up. Schedules are rows and
  come back; the next due slot fires;
- **rate-limit and admission counters** (Redis) — they reset, harmlessly;
- **stored credentials** — see the table.

### Scheduled backups of the prebuilt-image stack

The prebuilt-image stack has no managed database to take backups for it, so you are the backup
system. `scripts/backup-local.sh` is an example to schedule. Take it, and `restore-local.sh`,
from the same release as the compose file:

```bash
curl -O https://raw.githubusercontent.com/TheurgicDuke771/DataQ/vX.Y.Z/scripts/backup-local.sh
curl -O https://raw.githubusercontent.com/TheurgicDuke771/DataQ/vX.Y.Z/scripts/restore-local.sh
chmod +x backup-local.sh restore-local.sh
```

Run it beside `docker-compose.ghcr.yml`, with the stack up and the environment it starts with.
Each run writes one set, `dataq-backups/<UTC time>/`, and keeps the newest seven
(`--keep N`, `--dest DIR`, or `DATAQ_BACKUP_KEEP` and `DATAQ_BACKUP_DIR`):

| File | What |
|---|---|
| `dataq.dump` | `pg_dump --format=custom` of the database, read through to the end before the set counts |
| `openbao.tgz` | the vault directory: its raft data and seal key together. OpenBao is stopped while it is copied, so the two are consistent, and the script waits until the vault is unsealed again: seconds for a small vault, longer as it grows. A run that needs a stored credential in that window fails and can be re-run |
| `ca.tgz` | the generated CA and its key, both volumes |

A set counts only when both archives hold what a restore needs (the seal key, the vault's
root file and raft data; the CA certificate and key). The script exits non-zero with a
message when the stack is down, `docker compose` fails, or any step fails, and leaves no
partial set behind. If the vault is not healthy to begin with, that night's run fails rather
than leave it worse.

`--verify` restores the new dump into a scratch database (`dataq_restore_check`, or
`--scratch-db NAME`; the live and system databases are refused), reads its schema revision
and row counts, and drops it, all before any older set is removed. A backup of a workspace
with no suites passes but rotates nothing away, so a stack started by mistake on an empty data
directory cannot replace the real backups with empty ones. `--verify-only` checks the newest
set without taking a new one.

Schedule it with cron or a systemd timer, for example nightly at 02:30:

```cron
MAILTO=you@example.com
30 2 * * * cd /srv/dataq && ./backup-local.sh --verify
```

- **Give the job the stack's environment.** `docker compose` reads every variable the compose
  file requires, `OPENBAO_TOKEN` and `DATAQ_SIGNIN_EMAIL` included, on every command; cron
  starts with none of them. Keep them in the `.env` beside the compose file, which compose
  reads, or export them in the job.
- **Make a failure reach you.** cron mails a job's output when `MAILTO` is set; if you
  redirect the output to a log instead, alert on the exit status (systemd `OnFailure=`, or a
  check-in service).
- **Do not hard-kill the job.** A run killed while the vault is stopped leaves OpenBao
  stopped until someone starts it; give a timer a generous timeout or none.
- **Copy each set off the host.** A backup on the same disk as the stack is lost with it.
- **Encrypt it first.** Every file is `0600` because the set holds members' emails, failed-row
  samples, every stored credential and the key that unseals them.
- **Test a restore** now and then, on another machine.

To rebuild a lost host, put the compose file and its `.env` back, set the same `DATAQ_DATA_DIR`,
image tags and environment, and run `./restore-local.sh dataq-backups/<set>`. Before writing
anything it refuses a running stack, and a database directory, vault directory or CA that is
not empty, so it cannot overwrite a stack. It restores the CA and the vault, then the database
into a fresh Postgres, and starts the stack. The `migrate` service brings the schema up to the
images' release; sign-in sessions from before the backup still work, and connections keep
their stored credentials. If a step fails part-way, the script says how to clear the
half-restored stack and retry.

## Upgrade

1. **Back up.** It is also the rollback of last resort.
2. **Read the changelog** for every release between yours and the target, including any you
   skip. You can skip versions: the migration step applies every migration in order. A
   **Breaking** entry can name a read-only audit to run from the new image before you roll,
   such as v1.4.0's `python -m backend.scripts.audit_cron_croniter7` for cron schedules.
3. **Pull the target's images, pinned to its tag**, and run the migration before rolling
   anything:
   - **Prebuilt-image stack** — the compose file and images change together, so take both
     from the target release:
     ```bash
     curl -O https://raw.githubusercontent.com/TheurgicDuke771/DataQ/vX.Y.Z/docker-compose.ghcr.yml
     export DATAQ_BACKEND_TAG=vX.Y.Z DATAQ_FRONTEND_TAG=vX.Y.Z
     docker compose -f docker-compose.ghcr.yml pull
     docker compose -f docker-compose.ghcr.yml up -d
     ```
     The `migrate` service upgrades the schema first; the api and worker do not start if it
     fails. Everything in the data directory is kept.
   - **Cloud** — run the Deploy workflow on the tag ([Deployment](deployment.md)). It runs
     the migration, waits for success, then rolls api, worker, beat and frontend. If the
     changelog says the OpenTofu stack changed, `tofu plan` and `tofu apply` it first.
   - **Kubernetes** — `helm upgrade`; migrations run as a pre-upgrade hook
     ([Install on Kubernetes](kubernetes.md)).
4. **Run any one-time step** the changelog names (backfill scripts under `backend/scripts/`).
5. **Verify:** `/healthz` returns `200`, you can sign in, and one suite run completes.
   Hard-refresh an open browser tab: it keeps the bundle it already loaded.

The upgrade path is tested on every change: CI builds a database at the previous release's
schema, fills it with that release's demo data, upgrades it, adds what the new release
writes, downgrades and upgrades again. To run the same check against your own Postgres server:

```bash
UPGRADE_PATH_DATABASE_URL="postgresql+psycopg2://<role with CREATEDB>:<password>@<host>:5432/dataq_upgrade_check" \
  python -m backend.scripts.upgrade_path --tag <your current release>
```

It creates and drops the named scratch database, so the role needs `CREATEDB` and access to
the `postgres` database. The name must contain `upgrade` and differ from the one in
`DATABASE_URL`; anything else is refused before any statement runs.

## Roll back

Read the release's **Rollback** line first.

### Image rollback — the normal case

*Previous images on this schema — yes · DB restore needed — no.* Nothing written since the
upgrade is lost.

1. **Downgrade the schema** to the previous head, using the **new** release's tree (it knows
   both revisions):
   ```bash
   cd backend && alembic downgrade <previous head>   # the revision the Rollback line names
   # prebuilt-image stack:
   docker compose -f docker-compose.ghcr.yml run --rm migrate sh -c "cd backend && alembic downgrade <previous head>"
   ```
2. **Re-pin the previous tag** (its images and compose file) and start.
3. **Verify:** `/healthz`, sign-in, one suite run.

Step 1 is not optional once a migration has run: the older release's migrate step finds a
revision it has never heard of, fails with *Can't locate revision*, and the api and worker
never start. The downgrade drops only what the newer migrations added. If the release added no
migration, re-pinning alone is enough.

### Restore rollback

*DB restore needed — yes.* The release changed data in a way a downgrade cannot undo; its notes
say why. [Restore](#restore) the backup from before the upgrade and start the previous release
on it. Everything since the upgrade is lost, so decide quickly. Without that backup, do not
downgrade: keep the new release and fix forward.

## Restore

1. **Stop writers:** api, worker and beat (`docker compose stop api worker beat`, or scale them
   to zero).
2. **Restore into an empty database**, and keep the broken one until the new one is verified:
   ```bash
   createdb --owner dataq dataq_restored
   pg_restore --no-owner --no-privileges --dbname dataq_restored dataq-<stamp>.dump
   # prebuilt-image stack:
   docker compose -f docker-compose.ghcr.yml exec -T postgres pg_restore -U dataq --no-owner --no-privileges -d dataq_restored < dataq.dump
   ```
3. **Point DataQ at it** (`DATABASE_URL`, or rename the databases) beside the secret store the
   dump was taken with.
4. **Verify before starting the worker:**
   - `cd backend && alembic current` prints one revision. If it is behind `alembic heads`, run
     `alembic upgrade head` (the migrate job does). *Can't locate revision* means the dump is
     from a newer release than the images.
   - `GET /healthz` returns `200`; sign-in works; connections, suites and history look right.
   - As an admin, `GET /api/v1/admin/audit-events/verify` returns `status: ok` (`empty` is
     fine for a workspace with no chained events; `broken` is the failure).
5. **Start the worker and beat and run one suite.** That proves the credentials, the
   datasource and the results path together.

### What a restore loses

Everything after the snapshot: runs, results, incident changes, check edits, members, audit
events. If you publish the audit chain's head to an external anchor (`TAMPER_ANCHOR=webhook`
or `object_lock`), the anchor holds heads the restored database never reaches. With the
object-lock anchor, **Verify now** on the admin Compliance page reports each as *missing*.
Record the restore (when, from which backup) beside the anchor, so a later audit can tell a
restore from tampering.

### Which backup to restore

- **A bad release:** the backup from just before the upgrade, unless an image rollback applies.
- **Deleted or corrupted data:** the latest backup from before the change. Restore it into a
  separate database and copy the rows you need across, so everything since is kept.
- **A lost host:** the latest backup, on a new host, with the secret store restored or
  reconnected beside it.
