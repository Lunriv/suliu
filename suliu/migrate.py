"""部署时显式执行有序 SQL 迁移。"""

from os import environ
from pathlib import Path

import psycopg

from .config import nonblank
from .resources import MIGRATIONS, migration_files

__all__ = ["MIGRATIONS", "upgrade"]


def upgrade(dsn: str, directory: Path | None = None) -> list[str]:
    nonblank(dsn)
    scripts = migration_files(directory)
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS platform_migration (
                name text PRIMARY KEY,
                applied_at timestamptz NOT NULL DEFAULT current_timestamp
            )
        """)
        done = [
            r[0]
            for r in conn.execute("SELECT name FROM platform_migration ORDER BY name")
        ]
        if done != [p.name for p in scripts[: len(done)]]:
            raise ValueError("数据库迁移历史与本次发布的有序脚本不一致")
        pending = scripts[len(done) :]
        for script in pending:
            with conn.transaction():
                conn.execute(script.read_text(encoding="utf-8"))
                conn.execute(
                    "INSERT INTO platform_migration(name) VALUES (%s)", (script.name,)
                )
    return [p.name for p in pending]


if __name__ == "__main__":
    applied = upgrade(environ["SULIU_DATABASE_URL"])
    print("Applied migrations:", applied)
