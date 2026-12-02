# Migrate Open WebUI v0.12.5 from SQLite to PostgreSQL

This is an **offline, full-instance migration**, not a merge or a chat JSON import.
Use [the importer](../scripts/import_sqlite_to_postgres.py) on a **trusted,
consistent tarball of the entire data volume**. It copies database rows without
calling signup APIs or generating IDs, and restores the data-volume files to a
new directory. Both instances must use the **exact same v0.12.5 image/build**,
including any local modifications. The version label alone is not sufficient.

The importer:

- Checks SQLite integrity, existing foreign-key violations, table/column sets,
  and matching Alembic revisions. It does not create or upgrade the target schema.
- Preserves all application tables: users, auth/password hashes, chats, messages,
  files, knowledge metadata, permissions, groups, configuration, tokens, etc.
  IDs, email addresses, timestamps and references are copied unchanged.
- Converts native SQLite JSON, booleans and dates for PostgreSQL, without
  double-encoding JSON or changing TEXT-backed JSON. SQL NULL and JSON null
  remain distinct.
- Copies in batches and verifies counts and order-independent SHA-256-based
  content fingerprints of **every column in every application table** before
  committing. This includes the complete user ID/email mapping.
- Uses one PostgreSQL transaction, locks the target application tables, validates
  foreign keys, restores their original deferrability, and restarts serial
  sequences transactionally. The migration role must own these tables/sequences.
- Rejects populated targets. `--replace-config` permits replacing **only**
  bootstrap configuration rows, never existing users or other application data.
- Restores uploads, local vector database files, caches, and other data-volume
  files. It retains the exported SQLite files as an inactive backup; PostgreSQL
  is used only when the target's `DATABASE_URL` is configured correctly.

`alembic_version` is checked and left unchanged. If old Peewee `migratehistory`
exists only in SQLite, it remains in the restored SQLite backup and is explicitly
reported rather than copied into PostgreSQL.

## 1. Inventory and rehearse before the maintenance window

Record these settings securely on the servers; **do not paste secrets into chat,
source control, terminal recordings, or an issue**:

1. Source image digest/build and version; source and target container-visible
   `DATA_DIR` and upload paths; volume mounts and runtime UID/GID.
2. Source `WEBUI_SECRET_KEY` and any separately configured
   `MFA_ENCRYPTION_KEY`, `OAUTH_CLIENT_INFO_ENCRYPTION_KEY`, and
   `OAUTH_SESSION_TOKEN_ENCRYPTION_KEY`. A startup-generated `.webui_secret_key`
   may be outside the data volume. Preserve the actual active keys, not just
   the tarball. Changing them can make encrypted MFA, valves, app credentials
   and OAuth data unreadable and invalidate sessions.
3. LDAP settings, especially mail attribute, username attribute, fallback email
   domain, search base/filter, TLS certificates and group mappings. Also record
   `ENABLE_PERSISTENT_CONFIG` and `ENABLE_OAUTH_PERSISTENT_CONFIG`; environment
   defaults and saved configuration can have different precedence.
4. `VECTOR_DB` and its settings, embedding model/version/dimensions,
   `STORAGE_PROVIDER`, object-storage locations, Redis, mounted certificates,
   custom code mounts, and any other external services.
5. Target PostgreSQL host, database, schema, owner, TLS requirements and available
   space. Use a **dedicated new database or schema**, not another application's
   schema. Arrange backup/restore access.

**LDAP identity rule:** LDAP login in this version finds an existing WebUI user
by the email resolved from LDAP (lowercased), not by an LDAP object GUID or by
username alone. Copying the original `user.id`, `auth.id` and email values
preserves identity **only if the directory and email-mapping configuration still
resolve the same account**. If an address has changed, stop and resolve the
mapping deliberately before allowing login; otherwise LDAP may create a new
account. Do not pre-create users on the new instance.

**Data outside SQL:** PostgreSQL stores the application database, not local
uploads or a Chroma index. Keep the same vector backend and container-visible
file paths for this migration. `file.path` and paths embedded in JSON are not
rewritten. For example, a source upload under `/app/backend/data/uploads` must
still be accessible there in the target container, even if the host directory
changes. If vectors/files are external, back up and restore/reconnect those
services separately. A data-volume tarball cannot contain external S3 objects,
external vector collections or Redis state. Do not change vector providers or
embedding models during this migration.

Rehearse with an earlier consistent backup and an isolated target first. Keep
users and background jobs out of the rehearsal; production configuration can
contain live endpoints and credentials.

## 2. Make a consistent final export

1. Schedule downtime and stop **all** source Open WebUI replicas/workers and
   other writers cleanly. Leave PostgreSQL/external services running as needed.
2. Back up the complete source data volume **while it is stopped**. Include
   hidden files, uploads, vector files, and `webui.db-wal` / `webui.db-shm` if
   present. Do not copy just `webui.db` from a running server. The importer
   incorporates committed WAL records, but cannot repair an inconsistent live
   tar copy. An existing export is usable only if its consistency is known;
   otherwise make a fresh stopped export.
3. Use your server's backup tooling to produce a regular `.tar`, `.tar.gz`,
   `.tgz`, `.tar.bz2` or `.tar.xz` archive. It may contain `webui.db` at its root
   or inside one directory such as `data/`. There must be exactly one
   `webui.db` and no files outside its containing data directory. Symlinks,
   hardlinks, device files, duplicate file entries and unsafe paths are rejected.
   If the data volume uses links or separate mounts, deliberately include their
   actual file contents in the backup rather than archiving links.
4. Retain the original export unmodified, record its SHA-256 checksum, and
   transfer it securely to the import host. Preserve server configuration and
   external-service backups separately. Keep the original production volume
   intact for rollback and keep the old instance stopped through cutover.

For a stopped source data directory on the source Ubuntu VM, the archive and
checksum commands are, for example (replace the source directory):

```bash
test ! -e /srv/openwebui-migration/openwebui-data.tar.gz \
  && test ! -L /srv/openwebui-migration/openwebui-data.tar.gz \
  && tar -czf /srv/openwebui-migration/openwebui-data.tar.gz -C /path/to/stopped-source-data . \
  && sha256sum /srv/openwebui-migration/openwebui-data.tar.gz \
  || { echo "Archive already exists, or export/checksum failed; do not use it." >&2; false; }
```

Create a protected `/srv/openwebui-migration` directory first and choose an
archive name that does not overwrite an existing backup. Securely transfer the
archive to the target VM and compare its `sha256sum` on both hosts instead of
copying a live remote directory.

The importer reads the tarball but never modifies it or connects to the source
production database. Allow free disk space for the uncompressed data volume,
an additional SQLite snapshot, and PostgreSQL data/WAL/indexes. Temporary
extraction is created beside the requested destination and removed on exit.

## 3. Prepare the empty PostgreSQL schema

1. Create a new dedicated PostgreSQL database/schema and role using your normal
   DBA process. The import role must be its owner (or have equivalent privileges
   for table locks, inserts/deletes, `ALTER TABLE` foreign keys and
   `ALTER SEQUENCE`). Superuser/trigger disabling is **not** required.
2. Point a private, inaccessible target Open WebUI deployment at it with
   `DATABASE_URL`, and `DATABASE_SCHEMA` if using a non-default schema. Use the
   exact source image/build and its required PostgreSQL driver dependencies.
   Ensure legacy `DATABASE_TYPE`/connection-part settings do not override the
   URL; the repository's production Compose file explicitly clears
   `DATABASE_TYPE`. Keep automatic admin/user provisioning disabled.
3. Start that target once with migrations enabled, using a **scratch data
   volume**, isolated ingress and background integrations disabled. Wait until
   startup/migrations finish successfully. Do not sign up, log in, seed an
   administrator, or upload anything.
4. Stop every target Open WebUI replica/worker. Keep PostgreSQL running.
   The importer requires matching tables/columns and Alembic revisions. If
   these differ, correct the build/schema or source export, rather than
   editing migration history or bypassing the check.
5. Back up the initialized target schema/database before proceeding. Bootstrap
   config rows are normal and can be replaced explicitly in the next step.
   Any other nonempty table requires a genuinely fresh target, not a forced
   overwrite.

Do not run the importer while either WebUI instance is accepting traffic.
Locks are an extra guard, not a substitute for stopping the application.

## 4. Set up the importer

The examples below run in **Bash on the target Ubuntu VM**, from the repository
root, with the archive transferred to `/srv/openwebui-migration`.
The script imports only SQLAlchemy and psycopg, not Open WebUI application modules;
running it does not start WebUI, migrations, model downloads, or background jobs.

Use Python 3.11 or 3.12 and a dedicated environment. Ensure that the matching
Python `venv` support is installed on the Ubuntu VM. The example uses Python
3.12; use `python3.11` instead if that is the supported version available:

```bash
python3.12 -m venv .venv-migration
./.venv-migration/bin/python -m pip install 'SQLAlchemy==2.0.50' 'psycopg[binary]==3.3.4'
```

Set `DATABASE_URL` in the current process through your approved secret-management
method. The importer reads it from the environment, **not a command-line URL
argument**, and does not load a `.env` file. It accepts `postgresql://`,
`postgres://`, `postgresql+psycopg://` or `postgresql+psycopg2://` and uses psycopg
3 synchronously. Percent-encode special characters in URL credentials.
Use standard libpq TLS parameters (`sslmode=verify-full`, `sslrootcert=...`,
etc.) appropriate to your server; certificate paths must exist on the import
host. The hostname/port must be reachable **from the import host**, not just
from the application container network.

Use `--database-url-env OTHER_VARIABLE` if the host has an existing
`DATABASE_URL` you do not want to reuse. If set, `DATABASE_SCHEMA` is the default
schema; otherwise the default is `public`. Prefer an explicit `--schema`.

Create a protected parent directory for restored files. The destination itself
must **not** exist, even as an empty directory or a symlink. The importer does
not merge into or delete an existing data volume.

## 5. Check, then execute

Replace the archive, destination and schema in these commands with your values:

```bash
./.venv-migration/bin/python ./scripts/import_sqlite_to_postgres.py \
  --archive /srv/openwebui-migration/openwebui-data.tar.gz \
  --data-dir /srv/openwebui-migration/restored-data \
  --schema public \
  --replace-config \
  || { echo "Migration check failed; do not continue." >&2; false; }
```

This is **check-only by default**. It extracts to temporary storage, verifies
SQLite, validates target schema/emptiness, parses all source rows and reports
row counts. It opens a read-only PostgreSQL transaction and leaves the
destination absent. It does **not** test inserts, PostgreSQL-specific data
constraints, sequence alteration privileges or file publication; execution can
still fail safely and roll back. `--replace-config` acknowledges replacing all
target bootstrap config with source config when executing; omit it if the
target config table is empty.

After a successful check, run the same command with `--execute`:

```bash
./.venv-migration/bin/python ./scripts/import_sqlite_to_postgres.py \
  --archive /srv/openwebui-migration/openwebui-data.tar.gz \
  --data-dir /srv/openwebui-migration/restored-data \
  --schema public \
  --replace-config \
  --execute \
  || { echo "Import failed; keep WebUI stopped and follow recovery instructions." >&2; false; }
```

Require exit code **0**, `VERIFIED` output for every application table and the
final **`IMPORT COMPLETE`** message. Save the counts/output securely. A second
execution is intentionally refused: this is not an upsert/resume tool.
`--batch-size 500` is the default; lower it for unusually large individual rows.
Batching limits transfer memory, but the complete import still uses one
transaction and may require substantial PostgreSQL WAL space.

## 6. Install the files and configure the target

1. Securely transfer/move the **entire restored directory** to the target
   server's final persistent data-volume location, if importing elsewhere.
   Compare checksums when transferring. Do not overwrite the old production
   volume or reuse the scratch initialization volume.
2. Mount it at the **same container-visible path** as the source. Restore
   separate file mounts and external services if applicable. Retain the same
   storage/vector settings and embedding model.
3. Set file ownership and access permissions for the actual container UID/GID.
   Extraction uses restrictive permissions (directories `0700`, files `0600`)
   and does not restore archive ownership/modes. Do not make the export or
   restored volume world-readable.
4. Restore the original encryption/signing keys, LDAP configuration and TLS
   mounts, environment-only settings, trusted proxies and deployment-specific
   URLs. Source database-backed configuration has been imported, so review
   settings pointing to old/internal endpoints before enabling traffic.
5. Ensure **every replica** uses the intended PostgreSQL `DATABASE_URL` and
   schema; remove any overrides that would choose SQLite instead. The restored
   `webui.db` is a backup, not the active database. Do not remove it or its
   sidecars until migration validation and retention requirements are met.

## 7. Validate privately, then cut over

1. Start one target replica behind restricted ingress. Verify logs show a
   successful PostgreSQL connection/startup and the expected version/build;
   there should be no unexpected schema upgrades.
2. Before allowing general LDAP logins, record a few known users' original
   `id`/email pairs and their target pairs via read-only database access.
   Compare exact values. For example:

   ```sql
   SELECT id, email FROM "user" ORDER BY id;
   SELECT id, email, active FROM auth ORDER BY id;
   ```

   Select the correct schema first, or qualify these tables. Treat the results
   as sensitive and keep them local. The importer already checked all rows;
   these checks confirm the deployed app is using the database you imported.
3. Sign in through LDAP as an existing test user. Confirm the returned/session
   user ID equals its original ID, the user count did not increase, existing
   chats/files/settings are visible and roles/groups are correct. Verify the
   LDAP-resolved email matches the copied address. Stop if a new account is
   created; do not attempt to merge or delete accounts ad hoc.
4. Test an administrator, multiple regular users, shared chats, attachments,
   knowledge retrieval (including existing embeddings), groups/permissions,
   saved tools/functions, MFA and encrypted credentials where used. Download
   an old file and run a retrieval query against an old document; row counts
   alone cannot validate external files/vector services.
5. Create a disposable new chat/upload and verify writes persist through a
   target restart. Confirm they reach PostgreSQL and the new persistent volume.
6. Only after these checks, switch ingress/DNS to the target and start any
   additional replicas. Keep the original instance stopped and preserve its
   data/config backups for your agreed rollback period.

## Recovery and rollback

- **Preflight failure:** no PostgreSQL application data was changed. Correct the
  reported archive, build/schema, permissions, connection or destination problem.
  Do not disable checks or point at a populated production database.
- **SQL/verification/constraint failure before commit:** the SQL import,
  config replacement, FK DDL and sequence restarts roll back together. The
  importer suppresses database exception details to avoid logging credentials,
  hashes or row contents; it reports the exception class and SQLSTATE where
  available. Use secured PostgreSQL server logs for diagnosis. A source
  integrity/FK failure requires repairing the source and making a new export.
- **Directory publication/commit ambiguity:** PostgreSQL and the filesystem
  cannot share a transaction. The restored directory is renamed into place
  immediately **before** the SQL commit. A crash, lost connection during commit,
  or cleanup failure can leave a destination directory even when the command
  reports failure or produces no final message. Keep all replicas stopped,
  retain that directory, and inspect PostgreSQL row counts/content to establish
  whether commit completed. Never assume an error means the database is empty.
  If it is empty, quarantine the restored directory and retry with a new absent
  destination. If it is populated, do not rerun or force an import: validate the
  completed data or restore the pre-import target backup/use a fresh dedicated
  database/schema and repeat. Temporary extraction may remain after a forced
  termination; inspect it before removing only that specific staging directory.
- **Application validation failure:** keep ingress on maintenance mode. Preserve
  target data for diagnosis and restore the target's pre-import backup or
  prepare a fresh isolated target for another attempt.
- **Production rollback:** stop all target writers, route traffic back to the
  unchanged original instance, and restart it with its original configuration
  and SQLite data volume. Writes accepted after cutover exist only on the new
  instance; preserve/reconcile those separately before rolling back. This tool
  does not synchronize changes in either direction.

## Importer tests

Install pytest in the dedicated environment and run:

```bash
./.venv-migration/bin/python -m pip install pytest
./.venv-migration/bin/python -m pytest ./scripts/tests/test_import_sqlite_to_postgres.py -q
```

Set `TEST_POSTGRES_URL` to a **disposable test database** to include the PostgreSQL
integration tests; otherwise those tests are explicitly skipped. Tests create
and drop uniquely named `import_test_*` schemas and never need the real export.
They cover WAL snapshots, unsafe archives, IDs, JSON/NULL/types, file restoration,
schema mismatch/overwrite refusal, deferred/self-referencing foreign keys,
rollback and serial-sequence continuation.
