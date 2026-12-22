# Private Neon checkpoint storage

Use a dedicated **Neon Free** project for this deployment. Keep the organization on Free; do not
upgrade, add a payment method for this project, or enable paid services. Fixed 0.25 CU with five-minute
auto-suspend is sufficient for these short jobs. Current Free limits include 1 GB/project storage,
100 CU-hours/project and 5 GB public transfer/project. See [current plans](https://neon.com/docs/introduction/plans).

## Owner setup, outside Actions

The signed-in operator creates the project in the Neon dashboard (Postgres 17, single production
branch/database, minimum compute). The official `neonctl` can create it instead, using an authenticated
Free organization. Capture CLI output privately: some commands include connection credentials.
Do not create the runtime role through the Console/API's elevated-role default.

Install `requirements.txt` in your local Python environment. Enter the dedicated project's owner
connection through a hidden prompt; it must use a Neon hostname. In Bash or zsh:

```bash
read -r -s NEON_ADMIN_URL
export NEON_ADMIN_URL
python -B deploy/neon/bootstrap.py --gh gh
unset NEON_ADMIN_URL
```

Paste the owner connection only into the hidden prompt, never into the command itself. Authenticate
`gh` first. The helper refuses provisioning unless the canonical repo's arming variable is `false`.
It installs `schema.sql`, generates a runtime password in memory, and sends the limited-role DSN
to `gh secret set NEON_DATABASE_URL` via stdin. It does not save either DSN to the checkout. Rerunning
rotates the role password and replaces the secret; do this only while unarmed and no jobs are running.
If secret installation fails after rotation, rerun while still unarmed before any activation.

Owner credentials stay in Neon/local operator custody, never GitHub. Runtime TLS always overrides
connection settings to `sslmode=verify-full` and `sslrootcert=certifi.where()`. The role cannot be an
owner, superuser, member of `neon_superuser`, or create objects in the runtime schema. Its permissions
are limited to the checkpoint functions and final-report view. Never grant table writes or DDL.
[TLS documentation](https://neon.com/docs/connect/connect-securely).

## Storage contract and recovery

Three separate streams exist: `trial`, `verification`, `storage-test`. Trial/verification ledgers
also bind authenticated account identity inside SQLite. Synthetic tests use no broker credentials.
Missing real streams require explicit initialization; missing/corrupt state is never silently reset.
Start dates are immutable. A new runner restores and validates the latest SQLite snapshot and
reconciles every unfinished client order ID before any further action.

SQLite's backup API captures committed data consistently, including WAL changes. Each checkpoint
contains the complete database, optional private report and heartbeat. The database function locks
the stream row, compares expected head version and start date, verifies the compressed checksum,
and inserts the next version in one transaction. Only a successful fresh read-back of exactly that
version and all bytes permits the pre-submission gate to return. A stale writer, failed connection,
ambiguous commit or mismatched read-back halts execution before broker submission.

Retention is the most recent 64 immutable snapshot versions per stream; the current SQLite contains
the full five-week ledger. Raw SQLite is bounded to 8 MiB and compressed payload to 1 MiB. Reports
are at most 256 KiB and heartbeat 64 KiB. The 192 retained rows are bounded to roughly 252 MiB of
payload/metadata before database overhead; transactional deletion allows space reuse. This is a
safety bound, not a guarantee about all project storage/WAL usage. Check Neon usage after initial
runs and weekly. Reaching a bound/quota halts submissions; never reset state to bypass it. At 160
scheduled jobs, a single 0.25 CU endpoint active at most about 11 minutes per job uses under 8 CUh
before manual jobs/other activity. Actual usage depends on suspension and connection activity.

There is no automatic historical rollback. Following an outage, restore only the latest acknowledged
head. If any state appears missing, contradictory or rolled back, leave arming false and review the
broker privately. A restored `submitting` order is queried by client ID; a missing broker lookup
cannot prove that an ambiguous POST was never accepted. Do not replay unknown orders manually.

## Private inspection

Run these queries only in Neon's authenticated SQL Editor, never public workflow logs:

```sql
-- Metadata only, no SQLite contents:
SELECT stream,head_version,start_day FROM paper_runtime.streams;
-- Final scored report, absent until generated:
SELECT report_markdown FROM paper_runtime.final_reports WHERE stream='trial';
```

The runtime role can retrieve the final report through `python -B -m tradingbot.neon_state report
--output data/reports/final-paper-pnl.md` with its DSN in the local `NEON_DATABASE_URL` environment.
The output directory is ignored by Git. Store any downloaded report securely. Do not share Neon
connection details in issues or public logs. GitHub Secrets do not offer plaintext retrieval; use
Neon's dashboard for private inspection rather than exposing a secret through Actions.
