"""只连接 SULIU_TEST_ADMIN_DSN 创建的临时数据库。"""

import multiprocessing
import os
import socket
import subprocess
import sys
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path
from threading import Thread
from time import monotonic, sleep

import httpx2
import psycopg
import pytest
import uvicorn
from fastapi import APIRouter, FastAPI, Request
from fastapi.testclient import TestClient
from psycopg.conninfo import make_conninfo

from suliu.api import create_app
from suliu.config import Settings
from suliu.context import Identity
from suliu.database import Database
from suliu.migrate import upgrade
from suliu.resources import SCHEMA_HEAD


def db_settings(settings, dsn, **overrides):
    return Settings(**(settings.model_dump() | {"database_url": dsn} | overrides))


def test_migration_cli_with_redirected_output(postgres):
    def apply():
        result = subprocess.run(
            [sys.executable, "-m", "suliu.migrate"],
            cwd=Path(__file__).resolve().parents[1],
            env=os.environ
            | {"SULIU_DATABASE_URL": postgres, "PYTHONIOENCODING": "cp1252"},
            capture_output=True,
            check=True,
        )
        return result.stdout.decode("ascii").strip()

    assert SCHEMA_HEAD in apply()
    assert apply().endswith("[]")


def test_migration_order_and_failed_upgrade(postgres, tmp_path):
    assert upgrade(postgres, tmp_path) == []
    (tmp_path / "001_probe.sql").write_text("CREATE TABLE probe (id int PRIMARY KEY)")
    (tmp_path / "002_write.sql").write_text("INSERT INTO probe VALUES (1)")
    assert upgrade(postgres, tmp_path) == ["001_probe.sql", "002_write.sql"]
    assert upgrade(postgres, tmp_path) == []
    (tmp_path / "003_bad.sql").write_text(" \n")
    with pytest.raises(ValueError, match="文件为空"):
        upgrade(postgres, tmp_path)
    (tmp_path / "003_bad.sql").write_text(
        "INSERT INTO probe VALUES (2); INSERT INTO probe VALUES (1)"
    )
    with pytest.raises(psycopg.errors.UniqueViolation):
        upgrade(postgres, tmp_path)
    with psycopg.connect(postgres) as conn:
        assert conn.execute("SELECT * FROM probe").fetchall() == [(1,)]
        assert conn.execute("SELECT count(*) FROM platform_migration").fetchone() == (
            2,
        )


def test_transaction_rollback_and_visibility(postgres, settings):
    db = Database(db_settings(settings, postgres))
    with db.transaction() as tx:
        tx.execute("CREATE TABLE parent (id int PRIMARY KEY)")
        tx.execute(
            "CREATE TABLE child (id int REFERENCES parent, qty int CHECK (qty > 0))"
        )
    with pytest.raises(psycopg.errors.CheckViolation), db.transaction() as tx:
        tx.execute("INSERT INTO parent VALUES (1)")
        tx.execute("INSERT INTO child VALUES (1, 0)")
    with db.transaction() as tx:
        assert tx.execute("SELECT * FROM parent").fetchall() == []
        assert tx.execute("SELECT * FROM child").fetchall() == []
        tx.execute("INSERT INTO parent VALUES (1)")
        tx.execute("INSERT INTO child VALUES (1, 2)")
        with psycopg.connect(postgres) as other:
            assert other.execute("SELECT * FROM parent").fetchall() == []
    with psycopg.connect(postgres) as other:
        assert other.execute(
            "SELECT * FROM parent JOIN child USING (id)"
        ).fetchall() == [(1, 2)]
    assert db.statements == 8


def test_database_options_are_preserved_across_entry_points(postgres, settings):
    dsn = make_conninfo(
        postgres,
        options="-c search_path=custom,public -c TimeZone=UTC-8 -c statement_timeout=12000",
    )
    with psycopg.connect(postgres) as conn:
        conn.execute("CREATE SCHEMA custom")
    applied = upgrade(dsn)
    config = db_settings(settings, dsn)
    app = create_app(config)
    with TestClient(app):
        for pool in (None, app.state.pool):
            with Database(config, pool).transaction() as tx:
                assert tx.execute(
                    """SELECT current_schema(),current_setting('statement_timeout'),
                       extract(timezone FROM now()),count(*) FROM platform_migration"""
                ).fetchone() == ("custom", "500ms", 0, len(applied))


def test_resource_limit_on_small_output(postgres, settings):
    router = APIRouter()

    @router.get("/scan")
    def scan(request: Request, size: int):
        with request.state.db.transaction() as tx:
            return tx.execute(
                "SELECT sum(n) FROM generate_series(1, %s) AS n", (size,)
            ).fetchone()[0]

    app = create_app(
        db_settings(settings, postgres, statement_timeout_ms=100),
        routes=[router],
        authenticate=verify_test_identity,
    )
    with TestClient(app, headers={"Authorization": "Bearer isolated"}) as client:
        assert client.get("/api/v1/scan?size=10").json() == 55
        timeout = client.get("/api/v1/scan?size=100000000")
        assert timeout.status_code == 503
        assert timeout.json()["reason"] == "query_canceled"
        assert client.get("/api/v1/scan?size=10").json() == 55


def verify_test_identity(token):
    if token == "isolated":
        return Identity("test", "registrar", "executor", "test-grant")
    return None


def probe_app(settings):
    router = APIRouter()

    @router.post("/probe")
    def add(request: Request):
        with request.state.db.transaction() as tx:
            tx.execute(
                "INSERT INTO probe VALUES (%s)", (request.state.identity.subject,)
            )
        return {"written": True}

    @router.get("/probe")
    def read(request: Request):
        with request.state.db.transaction() as tx:
            return tx.execute("SELECT subject FROM probe").fetchall()

    return create_app(settings, routes=[router], authenticate=verify_test_identity)


def mounted(app, prefix):
    @asynccontextmanager
    async def lifespan(_):
        async with app.router.lifespan_context(app):
            yield

    host = FastAPI(lifespan=lifespan)
    host.mount(prefix, app)
    return host


def serve(settings, channel, factory, prefix):
    app = factory(settings)
    if prefix:
        app = mounted(app, prefix)
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", log_level="warning"))
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        thread = Thread(target=server.run, kwargs={"sockets": [listener]})
        thread.start()
        deadline = monotonic() + 15
        while thread.is_alive() and not server.started and monotonic() < deadline:
            sleep(0.02)
        try:
            if server.started:
                channel.send(listener.getsockname()[1])
                channel.recv()
        finally:
            server.should_exit = True
            thread.join()


@contextmanager
def running_server(settings, factory=probe_app, *, prefix=""):
    ctx = multiprocessing.get_context("spawn")
    parent, child = ctx.Pipe()
    process = ctx.Process(target=serve, args=(settings, child, factory, prefix))
    process.start()
    child.close()
    try:
        assert parent.poll(30), "HTTP startup timed out"
        port = parent.recv()
        try:
            with httpx2.Client(
                base_url=f"http://127.0.0.1:{port}{prefix}", trust_env=False
            ) as client:
                yield client
        finally:
            parent.send("stop")
    finally:
        parent.close()
        process.join(timeout=10)
        if process.is_alive():
            process.terminate()
            process.join()
    assert process.exitcode == 0


def test_real_http_restart(postgres, settings, tmp_path):
    settings = db_settings(settings, postgres)
    assert upgrade(postgres, tmp_path) == []
    with TestClient(create_app(settings)) as client:
        assert client.get("/openapi.json").status_code == 200
    (tmp_path / "001_probe.sql").write_text(
        "CREATE TABLE probe (subject text NOT NULL)"
    )
    upgrade(postgres, tmp_path)
    headers = {"Authorization": "Bearer isolated"}
    with running_server(settings) as client:
        assert client.post("/api/v1/probe").status_code == 401
        assert client.post("/api/v1/probe", headers=headers).json() == {"written": True}
    with running_server(settings) as client:
        assert client.get("/api/v1/probe", headers=headers).json() == [["registrar"]]


def test_pool_reuse_rollback_budget_and_lifespan(postgres, settings):
    from contextlib import ExitStack

    router = APIRouter()

    @router.get("/session")
    def session(request: Request, abort: bool = False):
        with request.state.db.transaction() as tx:
            pid, timeout = tx.execute(
                "SELECT pg_backend_pid(), current_setting('statement_timeout')"
            ).fetchone()
            if abort:
                tx.execute("CREATE TABLE rolled_back (id integer)")
                tx.execute("SELECT 1/0")
            exists = tx.execute(
                "SELECT to_regclass('rolled_back') IS NOT NULL"
            ).fetchone()[0]
            return {
                "pid": pid,
                "timeout": timeout,
                "exists": exists,
                "statements": request.state.db.statements,
            }

    app = create_app(
        db_settings(settings, postgres, pool_max_size=2, pool_timeout_seconds=0.1),
        routes=[router],
        authenticate=verify_test_identity,
    )
    headers = {"Authorization": "Bearer isolated"}
    with TestClient(app, headers=headers) as api:
        pool = app.state.pool
        first = api.get("/api/v1/session").json()
        assert first["timeout"] == "500ms" and first["statements"] == 2
        assert api.get("/api/v1/session?abort=true").status_code == 500
        assert api.get("/api/v1/session").json() == first
        assert not first["exists"] and pool.get_stats()["connections_num"] == 1
        with ExitStack() as held:
            connections = [
                held.enter_context(pool.connection(timeout=10))
                for _ in range(pool.max_size)
            ]
            assert len({c.info.backend_pid for c in connections}) == pool.max_size
            assert pool.max_size == 2 and pool.timeout == 0.1
            busy = api.get("/api/v1/session")
            assert busy.status_code == 503 and busy.json()["reason"] == "database_busy"
        assert api.get("/api/v1/session").status_code == 200
        assert pool.get_stats()["pool_available"] == pool.max_size
    assert pool.closed and all(c.closed for c in connections)
    with TestClient(app, headers=headers) as api:
        assert app.state.pool is not pool
        assert api.get("/api/v1/session").status_code == 200
    assert app.state.pool.closed
