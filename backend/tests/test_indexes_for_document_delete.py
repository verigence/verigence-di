"""Deleting a document reads the rows of that document, not whole tables (migration 0071).

Found on the live database 3 Dec 2026: delete_document's statements took 270 of the 373 seconds
of database time the service used that morning, because (a) four of its DELETEs had no index
on (tenant_id, document_id) and (b) Postgres, checking the foreign keys that point at each
deleted row, read the referencing table from end to end wherever no index starts with the
referencing columns (DELETE FROM extracted_facts: 921 MB a call).

A foreign key added later that points at one of these tables needs an index on its own
columns too: the second test fails until it has one.
"""
from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

_MIGRATION = Path(__file__).resolve().parents[1] / "alembic" / "versions" / "0071_indexes_for_document_delete.py"

# The tables delete_document deletes from; a row of any of them going makes Postgres look at
# everything that references it.
_DELETED_FROM = (
    "documents", "processing_runs", "processing_jobs", "extracted_facts", "processor_invocations",
    "human_verifications", "document_field_values", "validation_results", "document_classifications",
    "document_artifacts", "backout_jobs", "document_quality_results", "document_search_index",
    "entity_links", "document_capture_v2_classification_jobs", "document_capture_v2_uploads",
)


def _indexes() -> dict[str, tuple[str, str, str | None]]:
    spec = importlib.util.spec_from_file_location("migration_0071", _MIGRATION)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return dict(module.INDEXES)


@pytest.mark.asyncio
async def test_every_index_of_the_migration_is_there_and_usable(db_session: AsyncSession) -> None:
    valid = {r[0] for r in (await db_session.execute(text(
        """SELECT c.relname FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid
           JOIN pg_namespace n ON n.oid = c.relnamespace
           WHERE n.nspname = 'docintel' AND i.indisvalid AND i.indisready"""))).all()}
    assert set(_indexes()) <= valid, sorted(set(_indexes()) - valid)


@pytest.mark.asyncio
async def test_what_references_a_deleted_row_is_found_through_an_index(db_session: AsyncSession) -> None:
    """Each foreign key pointing at a table delete_document deletes from has an index on the
    referencing table that starts with the key's columns (two of them at least), holding every
    row that has a value there."""
    rows = (await db_session.execute(text(
        """
        SELECT c.conrelid::regclass::text AS child, c.confrelid::regclass::text AS parent, c.conname,
               (SELECT array_agg(a.attname::text ORDER BY k.ord)
                FROM unnest(c.conkey) WITH ORDINALITY k(attnum, ord)
                JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = k.attnum) AS columns,
               COALESCE((
                   SELECT array_agg(i.indexrelid::regclass::text || ' ' || pg_get_indexdef(i.indexrelid))
                   FROM pg_index i WHERE i.indrelid = c.conrelid AND i.indisvalid), '{}') AS indexes
        FROM pg_constraint c
        WHERE c.contype = 'f' AND c.confrelid::regclass::text = ANY(:parents)
        """), {"parents": [f"docintel.{t}" for t in _DELETED_FROM]})).mappings().all()
    assert len(rows) > 20  # the query sees the schema's foreign keys
    unanswered = []
    for row in rows:
        columns = list(row["columns"])
        need = min(2, len(columns))
        found = False
        for definition in row["indexes"]:
            keys, _, rows_held = definition.partition(" USING btree (")[2].partition(")")
            leading = [k.strip() for k in keys.split(",")][:need]
            if len(leading) < need or any(k not in columns for k in leading):
                continue
            held = rows_held.strip()
            # every row, or every row that names something: "WHERE (<a column of the key> IS NOT NULL)"
            if not held or any(held == f"WHERE ({c} IS NOT NULL)" for c in columns):
                found = True
                break
        if not found:
            unanswered.append(f"{row['child']} -> {row['parent']} ({', '.join(columns)})")
    assert not unanswered, unanswered


@pytest.mark.asyncio
async def test_a_documents_rows_are_deleted_by_their_document(db_session: AsyncSession) -> None:
    """Every table delete_document deletes from by (tenant_id, document_id) has an index starting
    with those two columns."""
    by_document = [t for t in _DELETED_FROM if t not in ("processor_invocations",)]
    leading = {}
    for r in (await db_session.execute(text(
        """SELECT i.indrelid::regclass::text AS tbl, pg_get_indexdef(i.indexrelid) AS definition
           FROM pg_index i JOIN pg_class c ON c.oid = i.indrelid JOIN pg_namespace n ON n.oid = c.relnamespace
           WHERE n.nspname = 'docintel' AND i.indisvalid AND i.indpred IS NULL"""))).all():
        keys = [k.strip() for k in r[1].partition(" USING btree (")[2].partition(")")[0].split(",")]
        leading.setdefault(r[0].removeprefix("docintel."), []).append(keys[:2])
    missing = [t for t in by_document if ["tenant_id", "document_id"] not in leading.get(t, [])]
    assert not missing, missing
