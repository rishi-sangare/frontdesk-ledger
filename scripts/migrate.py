"""Apply db/migrations/*.sql in order, once each. Usage: python scripts/migrate.py [DATABASE_URL]"""
import os
import pathlib
import sys

import psycopg
from psycopg import sql

MIGRATIONS = pathlib.Path(__file__).resolve().parent.parent / "db" / "migrations"


def migrate(conn: psycopg.Connection) -> list:
    applied = []
    conn.execute(
        "CREATE TABLE IF NOT EXISTS public.schema_migrations "
        "(name text PRIMARY KEY, applied_at timestamptz NOT NULL DEFAULT now())"
    )
    done = {r[0] for r in conn.execute("SELECT name FROM public.schema_migrations")}
    for path in sorted(MIGRATIONS.glob("*.sql")):
        if path.name in done:
            continue
        with conn.transaction():
            conn.execute(path.read_text())
            conn.execute("INSERT INTO public.schema_migrations (name) VALUES (%s)", (path.name,))
        applied.append(path.name)
    return applied


def set_role_passwords(conn: psycopg.Connection) -> None:
    """Give the two service roles a login, using passwords from the environment."""
    for role, var in (("n8n_rw", "N8N_DB_PASSWORD"), ("ledger_ro", "LEDGER_DB_PASSWORD")):
        password = os.environ.get(var)
        if not password:
            raise SystemExit(f"{var} is not set")
        conn.execute(
            sql.SQL("ALTER ROLE {} LOGIN PASSWORD {}").format(
                sql.Identifier(role), sql.Literal(password)
            )
        )


if __name__ == "__main__":
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    url = args[0] if args else os.environ["DATABASE_URL"]
    with psycopg.connect(url, autocommit=True) as c:
        for name in migrate(c):
            print("applied", name)
        if "--roles" in sys.argv:
            set_role_passwords(c)
            print("role passwords set")
        print("database is up to date")
