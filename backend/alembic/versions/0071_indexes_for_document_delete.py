"""0071 -- deleting a document, and the job polls, stop reading whole tables (2026-12-03).

Product owner, 3 Dec 2026 (hosting cost): Neon sizes the database to the data read recently,
and holds 0.75 CU while awake largely because whole tables keep being read. Measured on the
live database that morning (08:00-12:50 IST), for Document Intelligence's own role:

- delete_document ran 269 times; its statements took 270 of the 373 seconds of database time
  the service used. No index starts with (tenant_id, document_id) on document_field_values,
  validation_results, document_classifications or document_artifacts, so each DELETE read the
  table from end to end (document_field_values: 200 MB a call, the size of the table).
- Postgres checks every foreign key that points at a deleted row, and reads the referencing
  table in full when no index starts with the referencing columns:
    extracted_facts            -> document_field_values (tenant_id, document_id, source_extracted_fact_id)
    processor_invocations      -> extracted_facts (tenant_id, invocation_id)
    processing_runs            -> extracted_facts, processor_invocations, validation_results,
                                  document_classifications (tenant_id, processing_run_id)
    processing_jobs            -> processing_runs (tenant_id, processing_job_id)
    documents                  -> the tables above, and documents itself (duplicate_of /
                                  replaces / replaced_by)
    human_verifications        -> document_field_values (tenant_id, source_verification_id)
  DELETE FROM extracted_facts touched 921 MB a call, DELETE FROM documents 332 MB.
- document_artifacts is read and updated by (tenant_id, document_id) for every document
  processed (the object key of a page, its size and hash): 21 MB a call, the whole table.
- the heartbeat's queue depth and the beat's look for stale leases read both job tables in
  full about once a minute (13 MB each) to find the handful of PENDING / RUNNING jobs.

Indexes only; nothing a statement returns changes. Built CONCURRENTLY, so reads and writes go
on while they build; an index left invalid by a build cut short is dropped and built again.
"""
from __future__ import annotations

from alembic import op
from sqlalchemy import text

revision = "0071"
down_revision = "0070"
branch_labels = None
depends_on = None

# name -> (table, columns, the rows it holds or None for all)
INDEXES: dict[str, tuple[str, str, str | None]] = {
    # delete by document, and the check that no field value still names a deleted fact
    "ix_document_field_values_document_fact": (
        "document_field_values", "(tenant_id, document_id, source_extracted_fact_id)", None),
    "ix_validation_results_document": ("validation_results", "(tenant_id, document_id)", None),
    "ix_document_classifications_document": ("document_classifications", "(tenant_id, document_id)", None),
    # a document's pages: read and updated for every document, deleted with it, and checked
    # when its runs are deleted (fk_artifact_processing_run)
    "ix_document_artifacts_document_run": (
        "document_artifacts", "(tenant_id, document_id, processing_run_id)", None),
    # what a run or an invocation produced: checked when the run or invocation is deleted
    "ix_extracted_facts_run": ("extracted_facts", "(tenant_id, processing_run_id)", None),
    "ix_extracted_facts_invocation": (
        "extracted_facts", "(tenant_id, invocation_id)", "invocation_id IS NOT NULL"),
    "ix_processor_invocations_run": ("processor_invocations", "(tenant_id, processing_run_id)", None),
    "ix_validation_results_run": ("validation_results", "(tenant_id, processing_run_id)", None),
    "ix_document_classifications_run": ("document_classifications", "(tenant_id, processing_run_id)", None),
    "ix_processing_runs_job": ("processing_runs", "(tenant_id, processing_job_id)", None),
    # the documents that name another as the one they duplicate, replace or were replaced by
    "ix_documents_duplicate_of": (
        "documents", "(tenant_id, duplicate_of_document_id)", "duplicate_of_document_id IS NOT NULL"),
    "ix_documents_replaces": (
        "documents", "(tenant_id, replaces_document_id)", "replaces_document_id IS NOT NULL"),
    "ix_documents_replaced_by": (
        "documents", "(tenant_id, replaced_by_document_id)", "replaced_by_document_id IS NOT NULL"),
    # the smaller tables of the same delete: what names the document, a verification or a job
    "ix_entity_links_document": ("entity_links", "(tenant_id, document_id)", None),
    "ix_integration_intake_events_document": (
        "integration_intake_events", "(tenant_id, document_id)", "document_id IS NOT NULL"),
    "ix_document_field_values_verification": (
        "document_field_values", "(tenant_id, source_verification_id)", "source_verification_id IS NOT NULL"),
    "ix_backout_jobs_job": ("backout_jobs", "(tenant_id, processing_job_id)", None),
    # the jobs waiting or running, for the queue depth and the look for stale leases
    "ix_processing_jobs_live": (
        "processing_jobs", "(job_status, locked_at_utc)", "job_status IN ('PENDING', 'RUNNING')"),
    "ix_document_capture_v2_classification_live": (
        "document_capture_v2_classification_jobs", "(job_status, locked_at_utc)",
        "job_status IN ('PENDING', 'RUNNING')"),
}


def upgrade() -> None:
    bind = op.get_bind()
    with op.get_context().autocommit_block():
        # A build over 0.9 million rows may outlast a statement timeout set for the role.
        op.execute("SET statement_timeout = 0")
        for name, (table, columns, rows) in INDEXES.items():
            broken = bind.execute(text(
                "SELECT 1 FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid "
                "JOIN pg_namespace n ON n.oid = c.relnamespace "
                "WHERE n.nspname = 'docintel' AND c.relname = :name AND NOT i.indisvalid"), {"name": name}).first()
            if broken is not None:
                op.execute(f"DROP INDEX CONCURRENTLY IF EXISTS docintel.{name}")
            op.execute(f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {name} ON docintel.{table} {columns}"
                       + (f" WHERE {rows}" if rows else ""))
        op.execute("RESET statement_timeout")


def downgrade() -> None:
    with op.get_context().autocommit_block():
        for name in INDEXES:
            op.execute(f"DROP INDEX CONCURRENTLY IF EXISTS docintel.{name}")
