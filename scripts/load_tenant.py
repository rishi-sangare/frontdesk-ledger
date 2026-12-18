"""Load a tenant YAML file into the database. Safe to run again after editing the file.

Usage: python scripts/load_tenant.py tenants/brasswick.yaml [DATABASE_URL]
"""
import json
import os
import sys

import psycopg
import yaml

from tenant_vars import dynamic_variables

TABLE_KEYS = {"id", "name", "timezone", "ref_prefix", "chaos", "crews", "service_zips"}


def load_tenant(conn: psycopg.Connection, path: str) -> str:
    with open(path) as f:
        t = yaml.safe_load(f)
    config = {k: v for k, v in t.items() if k not in TABLE_KEYS}
    # What the agent is told at the start of each call. Stored here so the service that
    # starts browser calls reads the same facts the prompt was written against.
    config["agent_vars"] = dynamic_variables(t)
    with conn.transaction():
        conn.execute(
            """
            INSERT INTO ops.tenants (id, name, timezone, ref_prefix, config, chaos)
            VALUES (%s, %s, %s, %s, %s, %s)
            ON CONFLICT (id) DO UPDATE SET name = EXCLUDED.name, timezone = EXCLUDED.timezone,
                ref_prefix = EXCLUDED.ref_prefix, config = EXCLUDED.config, chaos = EXCLUDED.chaos,
                updated_at = now()
            """,
            (t["id"], t["name"], t["timezone"], t["ref_prefix"], json.dumps(config), bool(t.get("chaos"))),
        )
        crew_ids = [c["id"] for c in t["crews"]]
        for c in t["crews"]:
            conn.execute(
                """
                INSERT INTO ops.crews (tenant_id, id, name, active) VALUES (%s, %s, %s, true)
                ON CONFLICT (tenant_id, id) DO UPDATE SET name = EXCLUDED.name, active = true
                """,
                (t["id"], c["id"], c["name"]),
            )
        # A crew removed from the file is switched off, not deleted: old bookings still point at it.
        conn.execute(
            "UPDATE ops.crews SET active = false WHERE tenant_id = %s AND NOT (id = ANY(%s))",
            (t["id"], crew_ids),
        )
        conn.execute("DELETE FROM ops.service_zips WHERE tenant_id = %s", (t["id"],))
        for z in t["service_zips"]:
            conn.execute("INSERT INTO ops.service_zips (tenant_id, zip) VALUES (%s, %s)", (t["id"], str(z)))
    return t["id"]


if __name__ == "__main__":
    url = sys.argv[2] if len(sys.argv) > 2 else os.environ["DATABASE_URL"]
    with psycopg.connect(url, autocommit=True) as c:
        print("loaded tenant", load_tenant(c, sys.argv[1]))
