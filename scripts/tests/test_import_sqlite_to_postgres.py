from __future__ import annotations

import errno
import importlib.util
import io
import os
import sqlite3
import tarfile
import uuid
from contextlib import closing
from pathlib import Path

import pytest
import sqlalchemy as sa

SPEC = importlib.util.spec_from_file_location('importer', Path(__file__).parents[1] / 'import_sqlite_to_postgres.py')
importer = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(importer)


def archive_members(path, members):
    with tarfile.open(path, 'w:gz') as archive:
        for name, kind, contents in members:
            member = tarfile.TarInfo(name)
            member.type = kind
            member.size = len(contents) if kind == tarfile.REGTYPE else 0
            member.linkname = '../outside'
            archive.addfile(member, io.BytesIO(contents))
    return path


@pytest.mark.parametrize(
    'name', ['../escape', '/absolute', 'C:/escape', 'data\\escape', '.. /escape', 'data/NUL', 'data/file.']
)
def test_rejects_unsafe_paths(tmp_path, name):
    archive = archive_members(tmp_path / 'export.tar.gz', [(name, tarfile.REGTYPE, b'bad')])
    with pytest.raises(importer.ImportErrorDetail, match='Unsafe archive'):
        importer.extract_data(archive, tmp_path / 'extracted')


@pytest.mark.parametrize('kind', [tarfile.SYMTYPE, tarfile.LNKTYPE, tarfile.FIFOTYPE])
def test_rejects_links_and_special_files(tmp_path, kind):
    archive = archive_members(tmp_path / 'export.tar.gz', [('data/link', kind, b'')])
    with pytest.raises(importer.ImportErrorDetail, match='Unsafe archive'):
        importer.extract_data(archive, tmp_path / 'extracted')


@pytest.mark.parametrize(
    'members',
    [
        [('data/upload', tarfile.REGTYPE, b'no database')],
        [('a/webui.db', tarfile.REGTYPE, b'a'), ('b/webui.db', tarfile.REGTYPE, b'b')],
        [('data/webui.db', tarfile.REGTYPE, b'a'), ('other/file', tarfile.REGTYPE, b'b')],
        [('data/webui.db', tarfile.REGTYPE, b'a'), ('data/webui.db', tarfile.REGTYPE, b'b')],
    ],
)
def test_rejects_ambiguous_or_duplicate_exports(tmp_path, members):
    archive = archive_members(tmp_path / 'export.tar.gz', members)
    with pytest.raises((importer.ImportErrorDetail, FileExistsError)):
        importer.extract_data(archive, tmp_path / 'extracted')


def test_snapshot_includes_committed_wal(tmp_path):
    root = tmp_path / 'data'
    root.mkdir()
    with closing(sqlite3.connect(root / 'webui.db')) as writer:
        writer.execute('PRAGMA journal_mode=WAL')
        writer.execute('PRAGMA wal_autocheckpoint=0')
        writer.execute('CREATE TABLE example (id TEXT)')
        writer.execute("INSERT INTO example VALUES ('committed-in-wal')")
        writer.commit()
        with tarfile.open(tmp_path / 'export.tar', 'w') as archive:
            archive.add(root, arcname='data')
        extracted = importer.extract_data(tmp_path / 'export.tar', tmp_path / 'extracted')
        snapshot = tmp_path / 'snapshot.db'
        importer.snapshot_database(extracted, snapshot)
        with closing(sqlite3.connect(snapshot)) as result:
            assert result.execute('SELECT id FROM example').fetchall() == [('committed-in-wal',)]


def test_conversion_preserves_json_and_sql_null():
    table = sa.Table(
        'example',
        sa.MetaData(),
        sa.Column('native', sa.JSON(none_as_null=True)),
        sa.Column('text_json', sa.Text),
        sa.Column('active', sa.Boolean),
        sa.Column('birthday', sa.Date),
    )
    assert importer.convert_value(None, table.c.native) is None
    assert importer.convert_value('null', table.c.native) is sa.JSON.NULL
    assert importer.convert_value('"string"', table.c.native) == 'string'
    assert importer.convert_value('{"a":[1,true]}', table.c.native) == {'a': [1, True]}
    assert importer.convert_value('{"a":1}', table.c.text_json) == '{"a":1}'
    assert importer.convert_value(0, table.c.active) is False
    assert str(importer.convert_value('2000-01-02', table.c.birthday)) == '2000-01-02'
    with pytest.raises(importer.ImportErrorDetail, match='Invalid boolean'):
        importer.convert_value(2, table.c.active)


@pytest.fixture
def postgres(monkeypatch):
    url = os.environ.get('TEST_POSTGRES_URL')
    if not url:
        pytest.skip('Set TEST_POSTGRES_URL to a disposable PostgreSQL database to run integration tests.')
    engine = importer.postgres_engine(url)
    schema = 'import_test_' + uuid.uuid4().hex
    with engine.begin() as connection:
        connection.exec_driver_sql(f'CREATE SCHEMA {importer.quote(schema)}')
    monkeypatch.setenv('IMPORT_TEST_DATABASE_URL', url)
    try:
        yield engine, schema
    finally:
        with engine.begin() as connection:
            connection.exec_driver_sql(f'DROP SCHEMA {importer.quote(schema)} CASCADE')
        engine.dispose()


def create_export(tmp_path, engine, schema, *, invalid_fk=False, archive_root='data'):
    metadata = sa.MetaData(schema=schema)
    revision = sa.Table('alembic_version', metadata, sa.Column('version_num', sa.Text, primary_key=True))
    sa.Table(
        'user',
        metadata,
        sa.Column('id', sa.Text, primary_key=True),
        sa.Column('email', sa.Text, unique=True),
        sa.Column('settings', sa.JSON),
        sa.Column('info', sa.Text),
        sa.Column('birthday', sa.Date),
    )
    sa.Table(
        'auth',
        metadata,
        sa.Column('id', sa.Text, sa.ForeignKey(f'{schema}.user.id'), primary_key=True),
        sa.Column('email', sa.Text),
        sa.Column('active', sa.Boolean),
        sa.Column('password', sa.Text),
    )
    sa.Table(
        'group',
        metadata,
        sa.Column('id', sa.Text, primary_key=True),
        sa.Column('parent_id', sa.Text, sa.ForeignKey(f'{schema}.group.id')),
    )
    sa.Table('config', metadata, sa.Column('key', sa.Text, primary_key=True), sa.Column('value', sa.JSON))
    sa.Table('counter', metadata, sa.Column('id', sa.Integer, primary_key=True), sa.Column('value', sa.Text))
    metadata.create_all(engine)
    with engine.begin() as target:
        target.execute(revision.insert().values(version_num='test_revision'))

    root = tmp_path / 'source'
    root.mkdir()
    with closing(sqlite3.connect(root / 'webui.db')) as source:
        source.executescript(
            """
            CREATE TABLE alembic_version (version_num TEXT PRIMARY KEY);
            INSERT INTO alembic_version VALUES ('test_revision');
            CREATE TABLE user (id TEXT PRIMARY KEY, email TEXT, settings JSON, info TEXT, birthday DATE);
            INSERT INTO user VALUES
                ('original-id', 'member@example.invalid', '{"theme":"dark"}', '{"raw":true}', '2000-01-02');
            INSERT INTO user VALUES ('second-id', 'second@example.invalid', 'null', NULL, NULL);
            INSERT INTO user VALUES ('third-id', 'third@example.invalid', NULL, NULL, NULL);
            CREATE TABLE auth (id TEXT PRIMARY KEY, email TEXT, active BOOLEAN, password TEXT);
            INSERT INTO auth VALUES ('original-id', 'member@example.invalid', 1, 'unchanged-hash');
            CREATE TABLE "group" (id TEXT PRIMARY KEY, parent_id TEXT);
            INSERT INTO "group" VALUES ('child', 'parent');
            INSERT INTO "group" VALUES ('parent', NULL);
            CREATE TABLE config (key TEXT PRIMARY KEY, value JSON);
            INSERT INTO config VALUES ('ldap.enable', 'true');
            CREATE TABLE counter (id INTEGER PRIMARY KEY, value TEXT);
            INSERT INTO counter VALUES (42, 'preserve-explicit-integer-id');
            """
        )
        if invalid_fk:
            source.execute("UPDATE auth SET id = 'missing-user'")
        source.commit()
    (root / 'uploads').mkdir()
    (root / 'uploads' / 'file.bin').write_bytes(b'\x00original upload\xff')
    (root / 'vector_db').mkdir()
    (root / 'vector_db' / 'index.bin').write_bytes(b'original local vector data')
    archive_path = tmp_path / 'export.tar.gz'
    with tarfile.open(archive_path, 'w:gz') as archive:
        archive.add(root, arcname=archive_root)
    return archive_path, metadata


def arguments(archive, destination, schema, *extra):
    return [
        '--archive',
        str(archive),
        '--data-dir',
        str(destination),
        '--database-url-env',
        'IMPORT_TEST_DATABASE_URL',
        '--schema',
        schema,
        '--batch-size',
        '1',
        *extra,
    ]


@pytest.mark.parametrize('archive_root', ['.', 'data'])
def test_postgres_end_to_end_preserves_ids_files_types_and_constraints(tmp_path, postgres, archive_root):
    engine, schema = postgres
    archive, metadata = create_export(tmp_path, engine, schema, archive_root=archive_root)
    destination = tmp_path / 'restored'
    args = arguments(archive, destination, schema)
    config = metadata.tables[f'{schema}.config']
    with engine.begin() as target:
        target.execute(config.insert().values(key='bootstrap', value='replace me'))
    assert importer.main(args) == 1
    assert importer.main([*args, '--replace-config']) == 0
    assert not destination.exists()
    with engine.connect() as target:
        assert target.scalar(sa.select(sa.func.count()).select_from(config)) == 1

    assert importer.main([*args, '--replace-config', '--execute']) == 0
    assert (destination / 'uploads' / 'file.bin').read_bytes() == b'\x00original upload\xff'
    assert (destination / 'vector_db' / 'index.bin').read_bytes() == b'original local vector data'
    with engine.begin() as target:
        users = target.execute(sa.text(f'SELECT id, email FROM "{schema}"."user" ORDER BY id')).all()
        assert users == [
            ('original-id', 'member@example.invalid'),
            ('second-id', 'second@example.invalid'),
            ('third-id', 'third@example.invalid'),
        ]
        assert target.execute(sa.text(f'SELECT id, active, password FROM "{schema}".auth')).one() == (
            'original-id',
            True,
            'unchanged-hash',
        )
        assert (
            target.scalar(sa.text(f'SELECT settings IS NULL FROM "{schema}"."user" WHERE id = \'second-id\'')) is False
        )
        assert target.scalar(sa.text(f'SELECT settings IS NULL FROM "{schema}"."user" WHERE id = \'third-id\'')) is True
        assert target.execute(sa.select(config)).all() == [('ldap.enable', True)]
        counter = metadata.tables[f'{schema}.counter']
        assert target.scalar(counter.insert().values(value='next').returning(counter.c.id)) == 43
        fk = sa.inspect(target).get_foreign_keys('group', schema=schema)[0]
        assert not fk.get('options', {}).get('deferrable')
    # A new output path does not bypass the populated-target guard.
    retry = arguments(archive, tmp_path / 'retry', schema, '--execute', '--replace-config')
    assert importer.main(retry) == 1
    assert not (tmp_path / 'retry').exists()


def test_postgres_foreign_key_failure_rolls_back_everything(tmp_path, postgres, capsys):
    engine, schema = postgres
    archive, metadata = create_export(tmp_path, engine, schema, invalid_fk=True)
    config = metadata.tables[f'{schema}.config']
    with engine.begin() as target:
        target.execute(config.insert().values(key='bootstrap', value='must survive rollback'))
    destination = tmp_path / 'restored'
    assert importer.main(arguments(archive, destination, schema, '--execute', '--replace-config')) == 1
    error = capsys.readouterr().err
    assert 'SQLSTATE 23503' in error
    assert 'missing-user' not in error
    assert 'unchanged-hash' not in error
    assert not destination.exists()
    with engine.connect() as target:
        assert target.execute(sa.select(config)).all() == [('bootstrap', 'must survive rollback')]
        for table in metadata.tables.values():
            if table.name not in ('config', 'alembic_version'):
                assert target.scalar(sa.select(sa.func.count()).select_from(table)) == 0
        assert not sa.inspect(target).get_foreign_keys('auth', schema=schema)[0].get('options', {}).get('deferrable')


def test_postgres_content_verification_failure_rolls_back(tmp_path, postgres, monkeypatch):
    engine, schema = postgres
    archive, metadata = create_export(tmp_path, engine, schema)
    monkeypatch.setattr(importer, 'target_fingerprint', lambda *_: (-1, 0))
    destination = tmp_path / 'restored'
    assert importer.main(arguments(archive, destination, schema, '--execute')) == 1
    assert not destination.exists()
    with engine.connect() as target:
        for table in metadata.tables.values():
            if table.name != 'alembic_version':
                assert target.scalar(sa.select(sa.func.count()).select_from(table)) == 0


def test_postgres_failure_after_sequence_restart_rolls_back(tmp_path, postgres, monkeypatch):
    engine, schema = postgres
    archive, metadata = create_export(tmp_path, engine, schema)
    transfer = importer.transfer

    def fail_after_transfer(*args):
        transfer(*args)
        raise importer.ImportErrorDetail('Simulated failure before publication.')

    monkeypatch.setattr(importer, 'transfer', fail_after_transfer)
    destination = tmp_path / 'restored'
    assert importer.main(arguments(archive, destination, schema, '--execute')) == 1
    assert not destination.exists()
    with engine.begin() as target:
        counter = metadata.tables[f'{schema}.counter']
        assert target.scalar(sa.select(sa.func.count()).select_from(counter)) == 0
        assert target.scalar(counter.insert().values(value='after rollback').returning(counter.c.id)) == 1


def test_postgres_refuses_destination_created_during_import(tmp_path, postgres, monkeypatch):
    engine, schema = postgres
    archive, metadata = create_export(tmp_path, engine, schema)
    destination = tmp_path / 'restored'
    transfer = importer.transfer

    def create_destination_after_transfer(*args):
        transfer(*args)
        destination.mkdir()
        (destination / 'existing').write_text('must not change')

    monkeypatch.setattr(importer, 'transfer', create_destination_after_transfer)
    assert importer.main(arguments(archive, destination, schema, '--execute')) == 1
    assert (destination / 'existing').read_text() == 'must not change'
    with engine.connect() as target:
        for table in metadata.tables.values():
            if table.name != 'alembic_version':
                assert target.scalar(sa.select(sa.func.count()).select_from(table)) == 0


def test_non_finite_json_is_reported_without_payload():
    table = sa.Table('example', sa.MetaData(), sa.Column('native', sa.JSON))
    with pytest.raises(importer.ImportErrorDetail, match='non-finite value'):
        importer.row_digest({'native': {'number': float('nan')}}, table)


@pytest.mark.parametrize('mismatch', ['revision', 'column', 'table'])
def test_postgres_schema_mismatch_is_non_destructive(tmp_path, postgres, mismatch):
    engine, schema = postgres
    archive, _ = create_export(tmp_path, engine, schema)
    with engine.begin() as target:
        if mismatch == 'revision':
            target.exec_driver_sql(f'UPDATE "{schema}".alembic_version SET version_num = \'wrong\'')
        elif mismatch == 'column':
            target.exec_driver_sql(f'ALTER TABLE "{schema}"."user" ADD COLUMN unexpected TEXT')
        else:
            target.exec_driver_sql(f'CREATE TABLE "{schema}".unexpected (id TEXT)')
    destination = tmp_path / 'restored'
    assert importer.main(arguments(archive, destination, schema, '--execute')) == 1
    assert not destination.exists()


def test_refuses_existing_destination(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv('IMPORT_TEST_DATABASE_URL', 'postgresql://not-used')
    args = arguments(tmp_path / 'unused.tar', tmp_path, 'public', '--execute')
    assert importer.main(args) == 1
    assert '--data-dir must not exist' in capsys.readouterr().err


def test_refuses_dangling_symlink_destination(tmp_path, monkeypatch):
    destination = tmp_path / 'link'
    try:
        destination.symlink_to(tmp_path / 'missing', target_is_directory=True)
    except OSError as exc:
        if exc.errno not in (errno.EACCES, errno.EPERM) and getattr(exc, 'winerror', None) != 1314:
            raise
        pytest.skip('Creating symbolic links is not permitted on this host.')
    monkeypatch.setenv('IMPORT_TEST_DATABASE_URL', 'postgresql://not-used')
    args = arguments(tmp_path / 'unused.tar', destination, 'public', '--execute')
    assert importer.main(args) == 1
    assert not (tmp_path / 'missing').exists()
