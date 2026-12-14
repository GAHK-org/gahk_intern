"""Trigram indexes for searching Den Hurtige (den_hurtige/search.py), Postgres only.

The search is a substring match (`content__icontains`), which Django emits as
`UPPER("content"::text) LIKE UPPER(...)`; a trigram GIN index on exactly that expression lets
Postgres answer it without reading every message ever written, which the archive keeps forever.
Raw SQL because they are expression indexes, written character for character like
opslagstavle/0006. Skipped on SQLite.

pg_trgm is a trusted extension (Postgres 13+), and opslagstavle/0006 normally created it already. If
the server refuses anyway, the indexes are skipped inside a savepoint rather than failing the deploy:
search still works, just without them.
"""

import logging

from django.db import migrations, transaction

INDEXES = {
    "quickpost_content_trgm_idx": "den_hurtige_quickpost",
    "quickcomment_content_trgm_idx": "den_hurtige_quickcomment",
}


def create(apps, schema_editor):  # noqa: ANN001, ANN201
    if schema_editor.connection.vendor != "postgresql":
        return
    try:
        with transaction.atomic(using=schema_editor.connection.alias):
            schema_editor.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm")
            for name, table in INDEXES.items():
                schema_editor.execute(
                    f"CREATE INDEX IF NOT EXISTS {name} ON {table} USING gin (UPPER(content::text) gin_trgm_ops)"
                )
    except Exception:  # noqa: BLE001
        logging.getLogger(__name__).warning("pg_trgm unavailable; Den Hurtige search runs without its index")


def drop(apps, schema_editor):  # noqa: ANN001, ANN201
    if schema_editor.connection.vendor != "postgresql":
        return
    for name in INDEXES:
        schema_editor.execute(f"DROP INDEX IF EXISTS {name}")


class Migration(migrations.Migration):
    dependencies = [("den_hurtige", "0010_remove_channelmute")]

    operations = [migrations.RunPython(create, drop)]
