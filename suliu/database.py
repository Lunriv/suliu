from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass

import psycopg
from psycopg.abc import Params, Query
from psycopg.conninfo import conninfo_to_dict
from psycopg_pool import ConnectionPool

from .config import Settings


def _options(settings: Settings):
    options = conninfo_to_dict(settings.database_url.get_secret_value()).get(
        "options", ""
    )
    # 同一时刻经 PostgreSQL 转成 JSON 时应有一致的表示，保留实例提供的其余选项。
    return {
        "autocommit": True,
        "options": f"{options} -c TimeZone=GMT -c statement_timeout={settings.statement_timeout_ms}".strip(),
    }


def connection_pool(settings: Settings) -> ConnectionPool:
    return ConnectionPool(
        settings.database_url.get_secret_value(),
        kwargs=_options(settings),
        min_size=settings.pool_min_size,
        max_size=settings.pool_max_size,
        timeout=settings.pool_timeout_seconds,
        open=False,
    )


@dataclass
class Database:
    """请求独享计数。每次用例事务独立借还连接，独立工作可直接连接。"""

    settings: Settings
    pool: ConnectionPool | None = None
    statements: int = 0

    @contextmanager
    def transaction(self) -> Iterator["Session"]:
        connection = (
            self.pool.connection()
            if self.pool is not None
            else psycopg.connect(
                self.settings.database_url.get_secret_value(), **_options(self.settings)
            )
        )
        with connection as conn, conn.transaction():
            yield Session(conn, self)


class Session:
    def __init__(self, conn: psycopg.Connection, db: Database):
        self._conn = conn
        self._db = db
        self.issued_revisions = {}

    @property
    def settings(self):
        return self._db.settings

    @property
    def database(self):
        return self._db

    def savepoint(self):
        """同一事务中有独立承诺的端可分别撤销。"""
        return self._conn.transaction()

    def execute(self, query: Query, params: Params | None = None) -> psycopg.Cursor:
        self._db.statements += 1
        return self._conn.execute(query, params)
