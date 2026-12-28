import os
from contextlib import contextmanager
from uuid import uuid4

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo

from suliu.config import Settings
from suliu.database import Database


@pytest.fixture
def settings():
    return Settings(
        database_url="postgresql://unused",
        max_request_bytes=1024,
        max_response_bytes=512,
        max_members=3,
        statement_timeout_ms=500,
    )


@contextmanager
def temporary_database(template):
    """仅在显式指定测试管理库时，新建并清理本次测试的独立库。"""
    admin_dsn = os.environ.get("SULIU_TEST_ADMIN_DSN")
    if not admin_dsn:
        pytest.skip("SULIU_TEST_ADMIN_DSN is required for PostgreSQL tests")
    name = "p101_" + uuid4().hex
    target = sql.Identifier(name)
    with psycopg.connect(admin_dsn, autocommit=True) as admin:
        admin.execute(
            sql.SQL("CREATE DATABASE {} TEMPLATE {}").format(
                target, sql.Identifier(template)
            )
        )
        try:
            yield make_conninfo(admin_dsn, dbname=name)
        finally:
            admin.execute(sql.SQL("DROP DATABASE {}").format(target))


@pytest.fixture
def postgres():
    with temporary_database("template0") as dsn:
        yield dsn


@pytest.fixture
def copy_database():
    @contextmanager
    def copy(db):
        dsn = db.settings.database_url.get_secret_value()
        with temporary_database(conninfo_to_dict(dsn)["dbname"]) as replica:
            yield Database(
                Settings(**(db.settings.model_dump() | {"database_url": replica}))
            )

    return copy
