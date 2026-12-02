#!/usr/bin/env python3
"""Offline Open WebUI v0.12.5 data-volume migration. See docs/sqlite-to-postgres.md."""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import shutil
import sqlite3
import sys
import tarfile
import tempfile
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path, PurePosixPath, PureWindowsPath

import sqlalchemy as sa
from sqlalchemy.engine import Connection, Engine, make_url


class ImportErrorDetail(RuntimeError):
    """An actionable preflight or verification failure."""


def quote(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def extract_data(archive: Path, destination: Path) -> Path:
    """Extract regular files only; never trust tar paths, links, or permissions."""
    with tarfile.open(archive, 'r:*') as tar:
        for member in tar:
            path = PurePosixPath(member.name)
            if (
                path.is_absolute()
                or '..' in path.parts
                or '\\' in member.name
                or ':' in member.name
                or any(part.rstrip(' .') != part or PureWindowsPath(part).is_reserved() for part in path.parts)
                or not (member.isdir() or member.isfile())
            ):
                raise ImportErrorDetail(f'Unsafe archive member: {member.name!r}')
            target = destination.joinpath(*path.parts)
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True, mode=0o700)
            else:
                target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                source = tar.extractfile(member)
                if source is None:
                    raise ImportErrorDetail(f'Cannot read archive member: {member.name!r}')
                with source, target.open('xb') as output:
                    target.chmod(0o600)
                    shutil.copyfileobj(source, output)

    databases = []
    for entry in destination.rglob('*'):
        if entry.is_dir():
            entry.chmod(0o700)
        elif entry.name == 'webui.db':
            databases.append(entry)
    if len(databases) != 1:
        raise ImportErrorDetail('Archive must contain exactly one webui.db (the complete data volume).')
    root = databases[0].parent
    if any(p.is_file() and not p.is_relative_to(root) for p in destination.rglob('*')):
        raise ImportErrorDetail(
            'Archive contains files outside the webui.db data directory; export only the data volume.'
        )
    return root


def snapshot_database(root: Path, snapshot: Path) -> None:
    # Work only on extracted copies. SQLite's backup includes committed WAL records.
    uri = (root / 'webui.db').as_uri() + '?mode=rw'
    with closing(sqlite3.connect(uri, uri=True)) as source, closing(sqlite3.connect(snapshot)) as target:
        source.backup(target)
        if target.execute('PRAGMA integrity_check').fetchall() != [('ok',)]:
            raise ImportErrorDetail('SQLite integrity_check failed; obtain a new consistent export.')
        if target.execute('PRAGMA foreign_key_check').fetchone() is not None:
            raise ImportErrorDetail('SQLite contains foreign-key violations; repair the source before exporting.')


def postgres_engine(url_text: str) -> Engine:
    try:
        url = make_url(url_text)
    except (ValueError, sa.exc.ArgumentError) as exc:
        raise ImportErrorDetail('Invalid PostgreSQL URL; check its syntax and percent-encoded credentials.') from exc
    if url.drivername not in ('postgres', 'postgresql', 'postgresql+psycopg', 'postgresql+psycopg2'):
        raise ImportErrorDetail('The target URL must use PostgreSQL, not SQLite or an async-only driver.')
    query = dict(url.query)
    if 'ssl' in query:
        if 'sslmode' in query:
            raise ImportErrorDetail('Use sslmode only, not both ssl and sslmode.')
        query['sslmode'] = query.pop('ssl')
    return sa.create_engine(
        url.set(drivername='postgresql+psycopg', query=query),
        hide_parameters=True,
        connect_args={'connect_timeout': 15},
    )


def source_tables(source: sqlite3.Connection) -> set[str]:
    return {
        row[0]
        for row in source.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT GLOB 'sqlite_*'")
    }


def validate_schema(source: sqlite3.Connection, target: Connection, schema: str) -> list[sa.Table]:
    inspector = sa.inspect(target)
    if not inspector.has_schema(schema):
        raise ImportErrorDetail(f'Target schema {schema!r} does not exist.')
    names = set(inspector.get_table_names(schema=schema))
    exported = source_tables(source)
    if 'migratehistory' in exported and 'migratehistory' not in names:
        print('NOTE: Legacy Peewee migratehistory stays in the restored SQLite backup; it is not application data.')
        exported.remove('migratehistory')
    if names != exported or not {'user', 'auth', 'config', 'alembic_version'} <= names:
        raise ImportErrorDetail(
            f'Table mismatch: source-only={sorted(exported - names)}, target-only={sorted(names - exported)}. '
            'Initialize PostgreSQL using the exact same v0.12.5 image/build as the source.'
        )
    revisions = {row[0] for row in source.execute('SELECT version_num FROM alembic_version')}
    target_revisions = set(
        target.execute(sa.text(f'SELECT version_num FROM {quote(schema)}.alembic_version')).scalars()
    )
    if not revisions or revisions != target_revisions:
        raise ImportErrorDetail('Alembic revisions differ; use matching, fully migrated v0.12.5 databases.')
    metadata = sa.MetaData()
    tables = []
    for name in sorted(names - {'alembic_version'}):
        table = sa.Table(name, metadata, schema=schema, autoload_with=target)
        columns = {row[1] for row in source.execute(f'PRAGMA table_info({quote(name)})')}
        if columns != set(table.c.keys()):
            raise ImportErrorDetail(f'Column mismatch in {name!r}; use the exact same application build.')
        for column in table.c:
            if isinstance(column.type, sa.JSON):
                column.type.none_as_null = True
        tables.append(table)
    return tables


def validate_empty(target: Connection, tables: list[sa.Table], replace_config: bool) -> None:
    for table in tables:
        populated = target.execute(sa.select(sa.literal(1)).select_from(table).limit(1)).first() is not None
        if populated and not (table.name == 'config' and replace_config):
            raise ImportErrorDetail(
                f'Target table {table.name!r} is not empty. Refusing to merge or overwrite accounts/data. '
                'Only bootstrap config rows may be replaced, using --replace-config.'
            )


def convert_value(value: object, column: sa.Column) -> object:
    if value is None:
        return None
    if isinstance(column.type, sa.JSON):
        parsed = json.loads(value)
        return sa.JSON.NULL if parsed is None else parsed
    if isinstance(column.type, sa.Boolean):
        if value not in (0, 1):
            raise ImportErrorDetail(f'Invalid boolean in {column.table.name}.{column.name}.')
        return bool(value)
    if isinstance(column.type, sa.DateTime):
        return dt.datetime.fromisoformat(value)
    if isinstance(column.type, sa.Date):
        return dt.date.fromisoformat(value)
    return value


def batches(source: sqlite3.Connection, table: sa.Table, size: int) -> Iterator[list[dict]]:
    columns = ', '.join(quote(c.name) for c in table.c)
    cursor = source.execute(f'SELECT {columns} FROM {quote(table.name)}')
    while rows := cursor.fetchmany(size):
        batch = []
        for row in rows:
            try:
                batch.append({c.name: convert_value(value, c) for c, value in zip(table.c, row, strict=True)})
            except (ValueError, TypeError) as exc:
                raise ImportErrorDetail(f'Invalid value in source table {table.name!r}; no values logged.') from exc
        yield batch


def row_digest(row: dict, table: sa.Table) -> int:
    values = []
    for column in table.c:
        value = row[column.name]
        if value is sa.JSON.NULL:
            value = {'json': None}
        elif isinstance(column.type, sa.JSON) and value is not None:
            value = {'json': value}
        elif isinstance(value, (dt.date, dt.datetime)):
            value = value.isoformat()
        elif isinstance(value, bytes):
            value = {'bytes': value.hex()}
        values.append(value)
    try:
        encoded = json.dumps(values, sort_keys=True, ensure_ascii=True, separators=(',', ':'), allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise ImportErrorDetail(f'Unsupported or non-finite value in table {table.name!r}; no values logged.') from exc
    return int.from_bytes(hashlib.sha256(encoded.encode()).digest(), 'big')


def source_fingerprint(source: sqlite3.Connection, table: sa.Table, size: int) -> tuple[int, int]:
    count = checksum = 0
    for batch in batches(source, table, size):
        for row in batch:
            count += 1
            checksum = (checksum + row_digest(row, table)) % (1 << 256)
    return count, checksum


def target_fingerprint(target: Connection, table: sa.Table, size: int) -> tuple[int, int]:
    # Cast JSON to text to distinguish SQL NULL from the JSON literal null.
    columns = [sa.cast(c, sa.Text).label(c.name) if isinstance(c.type, sa.JSON) else c for c in table.c]
    count = checksum = 0
    with target.execute(sa.select(*columns).execution_options(yield_per=size)) as result:
        for mapping in result.mappings():
            row = dict(mapping)
            for column in table.c:
                if isinstance(column.type, sa.JSON):
                    row[column.name] = convert_value(row[column.name], column)
            count += 1
            checksum = (checksum + row_digest(row, table)) % (1 << 256)
    return count, checksum


def defer_foreign_keys(target: Connection, tables: list[sa.Table]) -> list[tuple[str, str, bool, bool]]:
    constraints = []
    for table in tables:
        for fk in sa.inspect(target).get_foreign_keys(table.name, schema=table.schema):
            options = fk.get('options', {})
            qualified = f'{quote(table.schema)}.{quote(table.name)}'
            name = quote(fk['name'])
            constraints.append(
                (qualified, name, bool(options.get('deferrable')), options.get('initially') == 'DEFERRED')
            )
            target.exec_driver_sql(f'ALTER TABLE {qualified} ALTER CONSTRAINT {name} DEFERRABLE INITIALLY DEFERRED')
    target.exec_driver_sql('SET CONSTRAINTS ALL DEFERRED')
    return constraints


def restore_foreign_keys(target: Connection, constraints: list[tuple[str, str, bool, bool]]) -> None:
    target.exec_driver_sql('SET CONSTRAINTS ALL IMMEDIATE')
    for table, name, deferrable, deferred in constraints:
        options = 'DEFERRABLE' if deferrable else 'NOT DEFERRABLE'
        initially = 'DEFERRED' if deferred else 'IMMEDIATE'
        target.exec_driver_sql(f'ALTER TABLE {table} ALTER CONSTRAINT {name} {options} INITIALLY {initially}')


def restart_sequences(target: Connection, tables: list[sa.Table]) -> None:
    for table in tables:
        qualified = f'{quote(table.schema)}.{quote(table.name)}'
        for column in table.c:
            if not isinstance(column.type, sa.Integer):
                continue
            sequence = target.scalar(
                sa.text('SELECT pg_get_serial_sequence(:table, :column)'),
                {'table': qualified, 'column': column.name},
            )
            if sequence is None:
                continue
            start, increment = target.execute(
                sa.text('SELECT seqstart, seqincrement FROM pg_sequence WHERE seqrelid = CAST(:seq AS regclass)'),
                {'seq': sequence},
            ).one()
            if increment <= 0:
                raise ImportErrorDetail('Descending sequences are not supported.')
            maximum = target.scalar(sa.select(sa.func.max(column)))
            next_value = max(start, maximum + increment) if maximum is not None else start
            # Unlike setval(), ALTER SEQUENCE RESTART rolls back on failure.
            target.exec_driver_sql(f'ALTER SEQUENCE {sequence} RESTART WITH {int(next_value)}')


def transfer(
    source: sqlite3.Connection,
    target: Connection,
    tables: list[sa.Table],
    expected: dict[str, tuple[int, int]],
    size: int,
    replace_config: bool,
) -> None:
    constraints = defer_foreign_keys(target, tables)
    if replace_config:
        config = next(t for t in tables if t.name == 'config')
        target.execute(config.delete())
    for table in tables:
        for batch in batches(source, table, size):
            target.execute(table.insert(), batch)
        if target_fingerprint(target, table, size) != expected[table.name]:
            raise ImportErrorDetail(f'Content verification failed for {table.name!r}; rolling back.')
        print(f'VERIFIED {table.name}: {expected[table.name][0]} rows (all columns, including IDs)')
    restore_foreign_keys(target, constraints)
    restart_sequences(target, tables)


def run(args: argparse.Namespace) -> None:
    destination = args.data_dir.resolve()
    if args.data_dir.is_symlink() or destination.exists() or not destination.parent.is_dir():
        raise ImportErrorDetail('--data-dir must not exist, and its parent directory must already exist.')
    url = os.environ.get(args.database_url_env)
    if not url:
        raise ImportErrorDetail(f'Set the {args.database_url_env} environment variable to the target PostgreSQL URL.')
    engine = postgres_engine(url)
    try:
        with tempfile.TemporaryDirectory(prefix='.openwebui-import-', dir=destination.parent) as work:
            staging = Path(work)
            extracted = staging / 'archive'
            extracted.mkdir(mode=0o700)
            root = extract_data(args.archive.resolve(), extracted)
            snapshot = staging / 'snapshot.db'
            snapshot_database(root, snapshot)
            with closing(sqlite3.connect(snapshot)) as source, engine.connect() as target:
                with target.begin():
                    if args.execute:
                        target.exec_driver_sql("SET LOCAL lock_timeout = '15s'")
                        target.exec_driver_sql(f'SET LOCAL search_path TO {quote(args.schema)}')
                    else:
                        target.exec_driver_sql('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY')
                    tables = validate_schema(source, target, args.schema)
                    if args.execute:
                        names = ', '.join(f'{quote(t.schema)}.{quote(t.name)}' for t in tables)
                        target.exec_driver_sql(f'LOCK TABLE {names} IN ACCESS EXCLUSIVE MODE')
                    validate_empty(target, tables, args.replace_config)
                    expected = {t.name: source_fingerprint(source, t, args.batch_size) for t in tables}
                    for table in tables:
                        print(f'SOURCE {table.name}: {expected[table.name][0]} rows')
                    if not args.execute:
                        print(
                            'CHECK PASSED: no PostgreSQL data or destination directory changed. '
                            'Use --execute to import.'
                        )
                        return
                    transfer(source, target, tables, expected, args.batch_size, args.replace_config)
                    # Publish immediately before commit. Filesystem and SQL cannot share a transaction.
                    if destination.exists() or destination.is_symlink():
                        raise ImportErrorDetail('The destination appeared during import; refusing to replace it.')
                    root.chmod(0o700)
                    root.rename(destination)
        print(f'IMPORT COMPLETE: PostgreSQL verified and data files restored to {destination}')
        print(
            'Keep the application stopped until configuration, file ownership, and LDAP checks in the runbook are done.'
        )
    finally:
        engine.dispose()


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--archive', type=Path, required=True, help='Consistent tar/tar.gz data-volume export')
    parser.add_argument('--data-dir', type=Path, required=True, help='New, nonexistent directory for restored data')
    parser.add_argument(
        '--database-url-env', default='DATABASE_URL', help='Environment variable containing the target URL'
    )
    parser.add_argument('--schema', default=os.environ.get('DATABASE_SCHEMA') or 'public')
    parser.add_argument('--batch-size', type=int, default=500)
    parser.add_argument(
        '--replace-config', action='store_true', help='Allow replacing target bootstrap config rows only'
    )
    parser.add_argument('--execute', action='store_true', help='Perform import; otherwise check only')
    args = parser.parse_args(argv)
    if args.batch_size <= 0:
        parser.error('--batch-size must be positive')
    return args


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        run(args)
    except (ImportErrorDetail, OSError, sqlite3.Error, tarfile.TarError, sa.exc.SQLAlchemyError) as exc:
        # DB exceptions may contain credentials, JSON payloads, or password hashes.
        if isinstance(exc, sa.exc.SQLAlchemyError):
            code = getattr(getattr(exc, 'orig', None), 'sqlstate', None)
            detail = f'{type(exc).__name__} (SQLSTATE {code or "unavailable"}); database details suppressed'
        else:
            detail = str(exc)
        print(f'IMPORT FAILED: {detail}', file=sys.stderr)
        print(
            'Keep both instances stopped. SQL changes roll back unless commit already completed; '
            'if the output directory exists, retain it and inspect PostgreSQL before retrying. '
            'See the recovery section in docs/sqlite-to-postgres.md.',
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
