"""Async classification worker for UC03 Document Capture V2.

This queue is deliberately separate from the legacy processing worker. Once a V2
upload is classified, the accepted type is written as the document hint and the
existing INITIAL processing job is created. The existing worker then performs the
already-deployed Schema V2 extraction/lineage pipeline unchanged.

All failure paths use stable technical codes and correlation ids. Raw exception,
provider-response and document/request values are never logged or persisted as a
failure detail.
"""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import os
import socket
import time
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import structlog
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from verigence.di import night_rest
from verigence.di.application.intake import _detect_mime
from verigence.di.document_ai.gemini_cost import (
    AI_USAGE_SINK,
    GEMINI_TIER,
    summarise_calls,
)
from verigence.di.document_ai.v2_classifier import V2ClassificationResult, classify_document_v2
from verigence.di.domain.enums import UploadStatus
from verigence.di.quality.validator import validate_upload
from verigence.di.repositories.database import tenant_session
from verigence.di.repositories.documents import update_document_upload_complete
from verigence.di.repositories.processing_jobs import create_initial_job
from verigence.di.retry_policy import (
    AI_FAILURE_CODES,
    TECHNICAL_MAX_ATTEMPTS,
    attempt_tier,
    retry_delay_seconds,
)
from verigence.di.runtime_errors import (
    BUSINESS,
    CodedError,
    TechnicalFailure,
    correlation_id_or_new,
    safe_exception_context,
    safe_persisted_detail,
    technical_failure,
)
from verigence.di.settings import get_settings
from verigence.di.storage.adapter import get_storage_adapter
from verigence.di.workers.heartbeat import WorkerStats
from verigence.di.workers.idle_wait import NOTIFY_BACKSTOP_SECONDS, idle_wait

logger = structlog.get_logger(__name__)


def _numeric(value: Any) -> Decimal | None:
    """A float as the NUMERIC parameter the driver expects, or None."""
    return None if value is None else Decimal(str(value))


# Adds one attempt's provider calls to the job's running usage and cost (2026-11-16).
RECORD_USAGE_SQL = """
    UPDATE docintel.document_capture_v2_classification_jobs j
    SET usage_metrics = jsonb_build_object(
          'model', CAST(:model AS text),
          'service_tier', CAST(:tier AS text),
          'provider_calls', COALESCE((j.usage_metrics->>'provider_calls')::int, 0) + CAST(:calls AS int),
          'billed_prompt_tokens',
            COALESCE((j.usage_metrics->>'billed_prompt_tokens')::bigint, 0) + CAST(:prompt AS bigint),
          'response_tokens',
            COALESCE((j.usage_metrics->>'response_tokens')::bigint, 0) + CAST(:response AS bigint),
          'thoughts_tokens',
            COALESCE((j.usage_metrics->>'thoughts_tokens')::bigint, 0) + CAST(:thoughts AS bigint),
          'cached_tokens', COALESCE((j.usage_metrics->>'cached_tokens')::bigint, 0) + CAST(:cached AS bigint),
          'total_tokens', COALESCE((j.usage_metrics->>'total_tokens')::bigint, 0) + CAST(:total AS bigint),
          'billed_output_tokens',
            COALESCE((j.usage_metrics->>'billed_output_tokens')::bigint, 0) + CAST(:output AS bigint),
          'price_input_per_mtok', CAST(:price_in AS numeric),
          'price_output_per_mtok', CAST(:price_out AS numeric),
          -- No price for the model: the cost stays unknown, never a part sum.
          'cost_usd', CASE
            WHEN CAST(:cost AS numeric) IS NULL THEN NULL
            WHEN j.usage_metrics IS NOT NULL AND j.usage_metrics->>'cost_usd' IS NULL THEN NULL
            ELSE COALESCE((j.usage_metrics->>'cost_usd')::numeric, 0) + CAST(:cost AS numeric)
          END)
    WHERE j.tenant_id = :tenant_id AND j.classification_job_id = :job_id
"""


def usage_params(tenant_id: str, job_id: uuid.UUID, usage: dict[str, Any]) -> dict[str, Any]:
    return {
        "tenant_id": tenant_id, "job_id": job_id,
        "model": usage["model"], "tier": usage["service_tier"],
        "calls": usage["provider_calls"], "prompt": usage["billed_prompt_tokens"],
        "response": usage["response_tokens"], "thoughts": usage["thoughts_tokens"],
        "cached": usage["cached_tokens"], "total": usage["total_tokens"],
        "output": usage["billed_output_tokens"],
        "price_in": _numeric(usage["price_input_per_mtok"]),
        "price_out": _numeric(usage["price_output_per_mtok"]),
        "cost": _numeric(usage["cost_usd"]),
    }
_NOTIFY_CHANNEL = "di_capture_v2_jobs"
_NOTIFY_REOPEN_SECONDS = 60.0  # a lost LISTEN connection is opened again at most this often
# Opening a LISTEN connection is given this long, and never the lane's time: it is
# opened beside the lane (2026-11-21). On 20 Nov the lanes reopened it in their own
# turn with no limit, and that evening 40 pages waited up to 2.6 minutes while five
# of the eight lanes took nothing.
_NOTIFY_CONNECT_SECONDS = 5.0
# A page that waited this long although the lane that took it was free is reported
# with where the lane's time went (capture_v2_lane_free_while_page_waited).
_REPORT_WAIT_SECONDS = 15.0
_REPORT_FREE_SECONDS = 3.0

# How often a failed classification is tried again (product owner's rule
# 2026-10-21, see retry_policy.py): a Gemini failure (quota, outage, timeout,
# unusable answer) or a technical one (storage, database) at T0+10 and T0+20
# minutes, then FAILED; a failure the page decides (unreadable file, refused
# content) never. A quota hit counts as an attempt.
# An expired lease (scheduler/beat.py) is a technical failure: it gets the
# technical number of attempts.
CLASSIFICATION_MAX_ATTEMPTS = TECHNICAL_MAX_ATTEMPTS


def _retry_delay_seconds(
    failure: TechnicalFailure, attempt_no: int, received_at: datetime | None = None,
) -> int | None:
    """Seconds to wait after the attempt that just failed (numbered from 1),
    or None when this failure is final (attempts used up, or the retry would
    start more than 25 minutes after the page was received)."""
    return retry_delay_seconds(failure.code, retryable=failure.retryable, attempt_no=attempt_no,
                               received_at=received_at)


def trusted_single_candidate(mode: str, candidate_keys: list[str]) -> str | None:
    """The type to accept without a provider call, or None to classify.

    Only an explicit TRUST_SINGLE_CANDIDATE upload whose single candidate is
    still an active type for the tenant is trusted; anything else is
    classified from the bytes as before."""
    if mode != "TRUST_SINGLE_CANDIDATE" or len(candidate_keys) != 1:
        return None
    return candidate_keys[0]


def classifier_candidates(
    rows: list[Any],
) -> tuple[list[tuple[str, str]], dict[str, str | None]]:
    """The (key, display name) candidates in the loaded order, and each key's
    definition (document_types.description) for the prompt; the first row of
    a key gives its definition."""
    candidates = [(str(r["document_type_key"]), str(r["display_name"])) for r in rows]
    definitions: dict[str, str | None] = {}
    for r in rows:
        definitions.setdefault(str(r["document_type_key"]), r.get("description"))
    return candidates, definitions


def _worker_id() -> str:
    try:
        host = socket.gethostname()
    except Exception:
        host = "unknown"
    return f"capture-v2.{host}.{os.getpid()}"


def _asyncpg_url(url: str) -> str:
    return url.replace("postgresql+asyncpg://", "postgresql://").replace(
        "postgres+asyncpg://", "postgresql://"
    )


def extraction_skip_reason(
    *, requires_processing: bool, has_published_profile: bool, skip_requested: bool = False
) -> str | None:
    """Why a classified page is not queued for reading, or None when it is.
    Decision 2026-10-01: every page with a readable type and a published
    profile is read, whether or not Audit Core's checklist had an open slot
    for it at upload time (a second PAN, a KYC form, a UPI screenshot used
    to be classified and left unread for ever). Audit Core decides at copy
    time where the values belong. The listing reports a page that is not
    queued (extractionQueued=false) so Audit Core settles it as supporting
    evidence instead of waiting.

    12 Nov 2026 (product owner): Audit Core may also ask, per upload, for types to
    be classified and not read (``skipReadingDocumentTypeKeys``, migration 0066):
    a document the journey already holds, a UPI screenshot, a page of a document
    that is read once merged. That is Audit Core's decision, not a checklist slot."""
    if not requires_processing:
        return "TYPE_NOT_READ"
    if not has_published_profile:
        return "NO_PUBLISHED_PROFILE"
    if skip_requested:
        return "NOT_READ_ON_REQUEST"
    return None


class _FreeTime:
    """What a lane did between two pages: seconds in its listener's upkeep, in
    looking for work, in waiting to be woken; how many looks found nothing."""

    def __init__(self) -> None:
        self.since = time.monotonic()
        self.listen = 0.0
        self.claim = 0.0
        self.waiting = 0.0
        self.looks = 0
        self.errors = 0

    def report(self, job: dict[str, Any], *, worker_id: str, notify_active: bool) -> None:
        """Say so when the page just taken was due long before, and this lane was
        free for part of that time: with eight lanes free a page starts at once."""
        due = job.get("due_at_utc")
        if not isinstance(due, datetime):
            return
        waited = (datetime.now(UTC) - due).total_seconds()
        free_for = time.monotonic() - self.since
        if waited < _REPORT_WAIT_SECONDS or free_for < _REPORT_FREE_SECONDS:
            return
        steps = {"listener": self.listen, "looking": self.claim, "waiting_to_be_woken": self.waiting}
        logger.warning(
            "capture_v2_lane_free_while_page_waited",
            document_id=str(job.get("document_id")),
            classification_job_id=str(job.get("classification_job_id")),
            correlation_id=job.get("correlation_id"),
            worker_id=worker_id,
            page_waited_seconds=round(waited, 1),
            lane_free_seconds=round(free_for, 1),
            listener_seconds=round(self.listen, 1),
            looking_seconds=round(self.claim, 1),
            waiting_to_be_woken_seconds=round(self.waiting, 1),
            looks_that_found_nothing=self.looks,
            loop_errors=self.errors,
            most_time_in=max(steps, key=lambda key: steps[key]),
            notify_active=notify_active,
        )


class CaptureV2ClassificationWorker:
    def __init__(self) -> None:
        self._task: asyncio.Task[None] | None = None
        self._stop = asyncio.Event()
        self._wake = asyncio.Event()
        self._notify_conn: Any | None = None
        self._notify_retry_at = 0.0
        self._reopening: asyncio.Task[bool] | None = None
        self._runtime_correlation_id = correlation_id_or_new()
        self.stats = WorkerStats()

    def start(self) -> None:
        self._stop.clear()
        self._wake.clear()
        self._task = asyncio.create_task(self._run(), name="capture-v2-classifier")
        logger.info(
            "capture_v2_classifier_started",
            correlation_id=self._runtime_correlation_id,
        )

    async def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        if self._task is not None:
            try:
                await asyncio.wait_for(self._task, timeout=15)
            except (TimeoutError, asyncio.CancelledError):
                self._task.cancel()
        await self._drop_listener()
        logger.info(
            "capture_v2_classifier_stopped",
            correlation_id=self._runtime_correlation_id,
        )

    async def _open_notify(self, database_url: str) -> bool:
        conn: Any | None = None
        try:
            import asyncpg

            conn = await asyncpg.connect(_asyncpg_url(database_url), timeout=_NOTIFY_CONNECT_SECONDS)

            def _on_notify(connection: object, pid: int, channel: str, payload: str) -> None:
                del connection, pid, channel, payload
                self._wake.set()

            await asyncio.wait_for(
                conn.add_listener(_NOTIFY_CHANNEL, _on_notify), timeout=_NOTIFY_CONNECT_SECONDS
            )
            self._notify_conn = conn
            return True
        except Exception as exc:  # noqa: BLE001
            if conn is not None:
                with contextlib.suppress(Exception):
                    conn.terminate()
            logger.warning(
                "capture_v2_notify_unavailable",
                error_code="NOTIFY_LISTENER_UNAVAILABLE",
                correlation_id=self._runtime_correlation_id,
                **safe_exception_context(exc),
            )
            return False

    async def _drop_listener(self) -> None:
        if self._reopening is not None:
            self._reopening.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._reopening
            self._reopening = None
        if self._notify_conn is not None:
            with contextlib.suppress(Exception):
                await self._notify_conn.close()
            self._notify_conn = None

    async def _keep_listening(self, notify_url: str, notify_active: bool) -> bool:
        """The same rule as the processing lanes
        (workers.processor._NotifyWorker._keep_listening): resting at night the
        lane closes its LISTEN connection and waits without the database; a
        connection found closed is opened again, at most once a minute -- beside
        the lane, never in its turn (2026-11-21): until it is open the lane
        looks for work on its short timer and takes pages as before."""
        if night_rest.resting():
            await self._drop_listener()
            await night_rest.wait_until_awake(self._stop)
            self._notify_retry_at = 0.0
            if self._stop.is_set():
                return False
        elif self._notify_conn is not None and not self._notify_conn.is_closed():
            return True
        elif notify_active and self._notify_conn is None and self._reopening is None:
            return notify_active  # a listener this class did not open (tests)
        if self._reopening is not None:
            if not self._reopening.done():
                return False
            reopened, self._reopening = self._reopening, None
            if not reopened.cancelled() and reopened.exception() is None and reopened.result():
                return True
        if time.monotonic() < self._notify_retry_at:
            return False
        self._notify_retry_at = time.monotonic() + _NOTIFY_REOPEN_SECONDS
        self._notify_conn = None
        self._reopening = asyncio.create_task(self._open_notify(notify_url), name="capture-v2-listen")
        return False

    async def _run(self) -> None:
        settings = get_settings()
        database_url = str(settings.database_url)
        engine = create_async_engine(database_url, echo=False)
        factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
        notify_url = getattr(settings, "worker_notify_db_url", "") or database_url
        notify_active = await self._open_notify(str(notify_url))
        worker_id = _worker_id()
        # Where the lane's time went since its last page: read when a page it takes
        # has been waiting although the lane was free (2026-11-21).
        free = _FreeTime()
        try:
            while not self._stop.is_set():
                mark = time.monotonic()
                notify_active = await self._keep_listening(str(notify_url), notify_active)
                free.listen += time.monotonic() - mark
                if self._stop.is_set():
                    break
                self.stats.cycles += 1
                did_work = False
                try:
                    mark = time.monotonic()
                    job = await self._claim(factory, worker_id)
                    free.claim += time.monotonic() - mark
                    if job is not None:
                        did_work = True
                        free.report(job, worker_id=worker_id, notify_active=notify_active)
                        self.stats.record(await self._process(job))
                        free = _FreeTime()
                    else:
                        free.looks += 1
                except Exception as exc:  # noqa: BLE001
                    free.errors += 1
                    failure = technical_failure(exc, operation="worker")
                    logger.error(
                        "capture_v2_worker_error",
                        error_code=failure.code,
                        retryable=failure.retryable,
                        worker_id=worker_id,
                        correlation_id=self._runtime_correlation_id,
                        **safe_exception_context(exc),
                    )
                if not did_work:
                    self._wake.clear()
                    mark = time.monotonic()
                    await idle_wait(self._wake, NOTIFY_BACKSTOP_SECONDS if notify_active else 0.25)
                    free.waiting += time.monotonic() - mark
        finally:
            await engine.dispose()

    async def _claim(
        self,
        factory: async_sessionmaker[AsyncSession],
        worker_id: str,
    ) -> dict[str, Any] | None:
        now = datetime.now(UTC)
        async with factory() as session, session.begin():
            row = (
                await session.execute(
                    text(
                        """
                        SELECT j.tenant_id, j.classification_job_id, j.document_id,
                               j.attempt_no, d.correlation_id, j.due_at_utc
                        FROM docintel.document_capture_v2_classification_jobs j
                        JOIN docintel.documents d
                          ON d.tenant_id=j.tenant_id AND d.document_id=j.document_id
                        WHERE j.job_status='PENDING' AND j.due_at_utc <= :now
                        ORDER BY j.due_at_utc, j.created_at_utc
                        LIMIT 1
                        FOR UPDATE OF j SKIP LOCKED
                        """
                    ),
                    {"now": now},
                )
            ).mappings().one_or_none()
            if row is None:
                return None
            await session.execute(
                text(
                    """
                    UPDATE docintel.document_capture_v2_classification_jobs
                    SET job_status='RUNNING', locked_by=:worker_id,
                        locked_at_utc=:now, started_at_utc=:now, updated_at_utc=:now
                    WHERE tenant_id=:tenant_id AND classification_job_id=:job_id
                    """
                ),
                {
                    "worker_id": worker_id,
                    "now": now,
                    "tenant_id": row["tenant_id"],
                    "job_id": row["classification_job_id"],
                },
            )
            correlation_id = correlation_id_or_new(row["correlation_id"])
            logger.info(
                "capture_v2_classification_job_claimed",
                tenant_id=str(row["tenant_id"]),
                document_id=str(row["document_id"]),
                classification_job_id=str(row["classification_job_id"]),
                attempt_no=int(row["attempt_no"]),
                worker_id=worker_id,
                correlation_id=correlation_id,
            )
            result = dict(row)
            result["correlation_id"] = correlation_id
            return result

    async def _process(self, job: dict[str, Any]) -> str:
        """Classify one claimed job; returns ``completed`` or ``failed``."""
        tenant_id = str(job["tenant_id"])
        document_id = uuid.UUID(str(job["document_id"]))
        job_id = uuid.UUID(str(job["classification_job_id"]))
        correlation_id = correlation_id_or_new(job.get("correlation_id"))
        attempt_no = int(job["attempt_no"])
        context = {
            "tenant_id": tenant_id,
            "document_id": str(document_id),
            "classification_job_id": str(job_id),
            "correlation_id": correlation_id,
            "attempt_no": attempt_no,
        }
        with structlog.contextvars.bound_contextvars(**context):
            log = logger.bind(**context)
            log.info("capture_v2_classification_started")
            started = time.monotonic()
            # The provider calls of this attempt (none when the caller's single
            # candidate is trusted); stored on the job whatever the outcome.
            calls: list[dict[str, Any]] = []
            usage_sink = AI_USAGE_SINK.set(calls)
            try:
                await self._classify(
                    tenant_id,
                    document_id,
                    job_id,
                    correlation_id=correlation_id,
                    attempt_no=attempt_no,
                )
            except Exception as exc:  # noqa: BLE001
                AI_USAGE_SINK.reset(usage_sink)
                await self._record_usage(tenant_id, job_id, calls)
                failure = technical_failure(exc, operation="capture_v2_classification")
                duration_ms = round((time.monotonic() - started) * 1000, 1)
                log.warning(
                    "capture_v2_classification_attempt_failed",
                    technical_error_code=failure.code,
                    retryable=failure.retryable,
                    error_category=failure.category,
                    duration_ms=duration_ms,
                    **safe_exception_context(exc),
                )
                await self._fail_job(
                    tenant_id=tenant_id,
                    job_id=job_id,
                    document_id=document_id,
                    attempt_no=attempt_no,
                    correlation_id=correlation_id,
                    failure=failure,
                    duration_ms=duration_ms,
                )
                return "failed"
            AI_USAGE_SINK.reset(usage_sink)
            await self._record_usage(tenant_id, job_id, calls)
            return "completed"

    async def _record_usage(self, tenant_id: str, job_id: uuid.UUID, calls: list[dict[str, Any]]) -> None:
        """Add this attempt's provider calls to the job's running usage and cost
        (2026-11-16). A job retried three times holds all three calls. Its own
        short transaction, and never the reason a classification fails."""
        usage = summarise_calls(calls)
        if not usage:
            return
        try:
            async with tenant_session(tenant_id) as session:
                await session.execute(text(RECORD_USAGE_SQL), usage_params(tenant_id, job_id, usage))
                await session.commit()
        except Exception as exc:  # noqa: BLE001 - cost keeping never fails a read
            logger.warning(
                "capture_v2_classification_usage_not_recorded",
                tenant_id=tenant_id, classification_job_id=str(job_id), error_type=type(exc).__name__,
            )

    async def _classify(
        self,
        tenant_id: str,
        document_id: uuid.UUID,
        job_id: uuid.UUID,
        *,
        correlation_id: str,
        attempt_no: int = 1,
    ) -> None:
        log = logger.bind(
            tenant_id=tenant_id,
            document_id=str(document_id),
            classification_job_id=str(job_id),
            correlation_id=correlation_id,
        )
        storage = get_storage_adapter()
        async with tenant_session(tenant_id) as session:
            row = (
                await session.execute(
                    text(
                        """
                        SELECT u.logical_object_key, u.candidate_document_type_keys,
                               u.requirement_refs_by_document_type_key,
                               u.classification_mode, u.quality_gate,
                               u.read_skip_document_type_keys, u.gemini_tier,
                               u.created_at_utc AS received_at_utc,
                               u.declared_mime_type, u.state,
                               d.original_filename, d.correlation_id
                        FROM docintel.document_capture_v2_uploads u
                        JOIN docintel.documents d
                          ON d.tenant_id=u.tenant_id AND d.document_id=u.document_id
                        WHERE u.tenant_id=:tenant_id AND u.document_id=:document_id
                        FOR UPDATE OF u, d
                        """
                    ),
                    {"tenant_id": tenant_id, "document_id": document_id},
                )
            ).mappings().one()
            await session.execute(
                text(
                    """
                    UPDATE docintel.document_capture_v2_uploads
                    SET state='CLASSIFYING', updated_at_utc=now()
                    WHERE tenant_id=:tenant_id AND document_id=:document_id
                    """
                ),
                {"tenant_id": tenant_id, "document_id": document_id},
            )
            await session.commit()

        download_started = time.monotonic()
        try:
            document_bytes = b"".join(
                [chunk async for chunk in storage.get_stream(str(row["logical_object_key"]))]
            )
        except Exception as exc:
            log.warning(
                "capture_v2_artifact_download_failed",
                error_code="STORAGE_READ_ERROR",
                duration_ms=round((time.monotonic() - download_started) * 1000, 1),
                **safe_exception_context(exc),
            )
            raise CodedError("STORAGE_READ_ERROR", retryable=True) from exc
        log.info(
            "capture_v2_artifact_downloaded",
            file_bytes=len(document_bytes),
            duration_ms=round((time.monotonic() - download_started) * 1000, 1),
        )
        detected_mime = _detect_mime(
            document_bytes, str(row["original_filename"] or "")
        )
        sha256_hex = hashlib.sha256(document_bytes).hexdigest()

        async with tenant_session(tenant_id) as session:
            validation = await validate_upload(
                session=session,
                tenant_id=tenant_id,
                document_id=document_id,
                data=document_bytes,
                declared_mime=row["declared_mime_type"],
                filename=row["original_filename"],
                image_rules_advisory=str(row.get("quality_gate") or "ENFORCE") == "UPLOADER_CONFIRMED",
            )
            await update_document_upload_complete(
                session,
                tenant_id=tenant_id,
                document_id=document_id,
                file_size_bytes=len(document_bytes),
                content_hash_sha256=sha256_hex,
                detected_mime_type=validation.detected_mime or detected_mime,
                upload_status=validation.upload_status,
                upload_issue_code=validation.upload_issue_code,
                upload_issue_detail=validation.upload_issue_detail,
            )
            await session.execute(
                text(
                    """
                    UPDATE docintel.document_artifacts
                    SET mime_type=:mime_type, file_size_bytes=:size,
                        content_hash_sha256=:sha256
                    WHERE tenant_id=:tenant_id AND document_id=:document_id
                      AND artifact_type='ORIGINAL'
                    """
                ),
                {
                    "tenant_id": tenant_id,
                    "document_id": document_id,
                    "mime_type": validation.detected_mime or detected_mime,
                    "size": len(document_bytes),
                    "sha256": sha256_hex,
                },
            )
            if validation.upload_status != UploadStatus.FIT:
                code = validation.upload_issue_code or "UPLOAD_NOT_FIT"
                await self._finish_failed(
                    session,
                    tenant_id=tenant_id,
                    job_id=job_id,
                    document_id=document_id,
                    code=code,
                    detail=safe_persisted_detail(code),
                )
                await session.commit()
                log.warning(
                    "capture_v2_upload_not_fit",
                    error_code=code,
                )
                return

            candidate_keys = [
                str(value) for value in row["candidate_document_type_keys"]
            ]
            candidates = (
                await session.execute(
                    text(
                        """
                        SELECT dt.document_type_key, dt.display_name, dt.description
                        FROM docintel.document_types dt
                        JOIN docintel.tenant_document_types tdt
                          ON tdt.document_type_id=dt.document_type_id
                         AND tdt.tenant_id=:tenant_id
                         AND tdt.is_active=true
                        WHERE dt.document_type_key = ANY(:candidate_keys)
                          AND dt.status IN ('ACTIVE','DRAFT')
                        ORDER BY array_position(:candidate_keys, dt.document_type_key)
                        """
                    ),
                    {"tenant_id": tenant_id, "candidate_keys": candidate_keys},
                )
            ).mappings().all()
            threshold: object = (
                await session.execute(
                    text(
                        "SELECT classification_acceptance_score "
                        "FROM docintel.tenant_settings WHERE tenant_id=:tenant_id"
                    ),
                    {"tenant_id": tenant_id},
                )
            ).scalar_one()
            await session.commit()

        trusted = trusted_single_candidate(
            str(row.get("classification_mode") or "CLASSIFY"),
            [str(r["document_type_key"]) for r in candidates],
        )
        if trusted is not None:
            # The caller already classified this document (e.g. Audit Core's
            # merged pages of one business document): no second paid call.
            result = V2ClassificationResult(
                document_type_key=trusted,
                confidence=Decimal("100"),
                provider_request_id=str(uuid.uuid4()),
                raw_provider_response={"trustedSingleCandidate": True, "documentTypeKey": trusted},
            )
            log.info("capture_v2_classification_trusted", document_type_key=trusted)
        else:
            choices, definitions = classifier_candidates(list(candidates))
            # Flex (half price, migration 0067) on the upload's first try, and on the retry after
            # a refusal while a standard attempt still fits behind it (retry_policy.attempt_tier).
            tier_token = GEMINI_TIER.set(attempt_tier(
                row.get("gemini_tier"), attempt_no=attempt_no, received_at=row.get("received_at_utc")))
            try:
                result = await classify_document_v2(
                    document_bytes=document_bytes,
                    mime_type=validation.detected_mime or detected_mime,
                    candidates=choices,
                    definitions=definitions,
                )
            finally:
                GEMINI_TIER.reset(tier_token)
        accepted = (
            result.document_type_key
            if result.document_type_key is not None
            and result.confidence >= Decimal(str(threshold))
            else None
        )
        log.info(
            "capture_v2_classification_result",
            result_document_type_key=result.document_type_key,
            accepted_document_type_key=accepted,
            confidence=str(result.confidence),
            acceptance_threshold=str(threshold),
        )

        async with tenant_session(tenant_id) as session:
            now = datetime.now(UTC)
            if accepted is None:
                await session.execute(
                    text(
                        """
                        UPDATE docintel.document_capture_v2_uploads
                        SET state='UNKNOWN', classification_confidence=:confidence,
                            classified_document_type_key=NULL, classified_at_utc=:now,
                            updated_at_utc=:now
                        WHERE tenant_id=:tenant_id AND document_id=:document_id
                        """
                    ),
                    {
                        "tenant_id": tenant_id,
                        "document_id": document_id,
                        "confidence": result.confidence,
                        "now": now,
                    },
                )
                await self._complete_job(session, tenant_id, job_id, now)
                await session.commit()
                # An expected outcome the PC resolves, not an incident.
                log.info(
                    "capture_v2_classification_unknown",
                    error_code="CLASSIFICATION_AMBIGUOUS",
                )
                return

            type_row = (
                await session.execute(
                    text(
                        """
                        SELECT dt.document_type_id, tdt.physical_form_type,
                               tdt.requires_processing,
                               EXISTS (
                                   SELECT 1 FROM docintel.extraction_profiles ep
                                   WHERE ep.document_type_id=dt.document_type_id
                                     AND ep.status='PUBLISHED'
                                     AND (ep.scope_tenant_id IS NULL OR ep.scope_tenant_id=:tenant_id)
                               ) AS has_published_profile
                        FROM docintel.document_types dt
                        JOIN docintel.tenant_document_types tdt
                          ON tdt.document_type_id=dt.document_type_id
                         AND tdt.tenant_id=:tenant_id
                        WHERE dt.document_type_key=:document_type_key
                          AND tdt.is_active=true
                        LIMIT 1
                        """
                    ),
                    {"tenant_id": tenant_id, "document_type_key": accepted},
                )
            ).mappings().one_or_none()
            if type_row is None:
                # The model chose a candidate (e.g. the internal generic invoice
                # fallback) that is not an active type for this tenant: a
                # configuration gap a retry cannot fix.
                log.error(
                    "capture_v2_classified_type_not_configured",
                    document_type_key=accepted,
                    error_code="DOCUMENT_TYPE_NOT_FOUND",
                    error_category="CONFIGURATION",
                )
                raise CodedError("DOCUMENT_TYPE_NOT_FOUND", retryable=False)

            requirement_map = dict(
                row["requirement_refs_by_document_type_key"] or {}
            )
            requirement_ref = requirement_map.get(accepted)
            if requirement_ref is None:
                log.warning(
                    "capture_v2_requirement_ref_missing",
                    document_type_key=accepted,
                    error_code="REQUIREMENT_REF_MISSING",
                )

            await session.execute(
                text(
                    """
                    UPDATE docintel.documents
                    SET document_type_id=:document_type_id,
                        document_type_hint_key=:document_type_key,
                        physical_form_type=:physical_form_type,
                        requires_processing=:requires_processing,
                        audit_requirement_ref=COALESCE(
                            :audit_requirement_ref, audit_requirement_ref
                        ),
                        audit_link_status=CASE
                            WHEN :audit_requirement_ref IS NOT NULL THEN 'PENDING'
                            ELSE audit_link_status
                        END,
                        audit_link_last_error=CASE
                            WHEN :audit_requirement_ref IS NOT NULL THEN NULL
                            ELSE audit_link_last_error
                        END,
                        updated_at_utc=:now
                    WHERE tenant_id=:tenant_id AND document_id=:document_id
                    """
                ),
                {
                    "tenant_id": tenant_id,
                    "document_id": document_id,
                    "document_type_id": type_row["document_type_id"],
                    "document_type_key": accepted,
                    "physical_form_type": type_row["physical_form_type"],
                    "requires_processing": type_row["requires_processing"],
                    "audit_requirement_ref": (
                        str(requirement_ref) if requirement_ref is not None else None
                    ),
                    "now": now,
                },
            )
            await session.execute(
                text(
                    """
                    UPDATE docintel.document_capture_v2_uploads
                    SET state='CLASSIFIED', classified_document_type_key=:document_type_key,
                        classification_confidence=:confidence, classified_at_utc=:now,
                        updated_at_utc=:now, failure_code=NULL, failure_detail=NULL
                    WHERE tenant_id=:tenant_id AND document_id=:document_id
                    """
                ),
                {
                    "tenant_id": tenant_id,
                    "document_id": document_id,
                    "document_type_key": accepted,
                    "confidence": result.confidence,
                    "now": now,
                },
            )

            # requirement_ref is None both for a genuinely unmapped type
            # (the existing capture_v2_requirement_ref_missing warning
            # above) and, by Audit Core's own design
            # (_requirements_with_open_slot), for an extra copy of a
            # single-document requirement that already has one -- Audit
            # Core simply omits a ref for it. Extraction is real DI compute
            # spent on data nothing will ever read; classification (already
            # done above, unconditionally) is enough to know what the extra
            # copy is and let it be counted/labelled without ever queuing it.
            skipped_reason = extraction_skip_reason(
                requires_processing=bool(type_row["requires_processing"]),
                has_published_profile=bool(type_row["has_published_profile"]),
                skip_requested=accepted in set(row.get("read_skip_document_type_keys") or []),
            )
            if skipped_reason is None:
                # One attempt budget per document (2026-10-21 review): the
                # reading's retries count this job's attempt_no as attempts
                # already spent (processor._handle_failure, budget_attempt).
                processing_job_id = await create_initial_job(
                    session,
                    tenant_id=tenant_id,
                    document_id=document_id,
                    correlation_id=correlation_id,
                )
                await session.execute(
                    text("SELECT pg_notify('di_processing_jobs', :payload)"),
                    {"payload": str(processing_job_id)},
                )

            await self._complete_job(session, tenant_id, job_id, now)
            await session.commit()
            log.info(
                "capture_v2_classification_completed",
                document_type_key=accepted,
                audit_requirement_ref=(
                    str(requirement_ref) if requirement_ref is not None else None
                ),
                extraction_queued=skipped_reason is None,
                extraction_skipped_reason=skipped_reason,
                audit_requirement_ref_present=requirement_ref is not None,
            )

    async def _complete_job(
        self,
        session: AsyncSession,
        tenant_id: str,
        job_id: uuid.UUID,
        now: datetime,
    ) -> None:
        await session.execute(
            text(
                """
                UPDATE docintel.document_capture_v2_classification_jobs
                SET job_status='COMPLETED', completed_at_utc=:now, updated_at_utc=:now
                WHERE tenant_id=:tenant_id AND classification_job_id=:job_id
                """
            ),
            {"tenant_id": tenant_id, "job_id": job_id, "now": now},
        )

    async def _finish_failed(
        self,
        session: AsyncSession,
        *,
        tenant_id: str,
        job_id: uuid.UUID,
        document_id: uuid.UUID,
        code: str,
        detail: str,
    ) -> None:
        now = datetime.now(UTC)
        safe_detail = safe_persisted_detail(code)
        await session.execute(
            text(
                """
                UPDATE docintel.document_capture_v2_uploads
                SET state='FAILED', failure_code=:code, failure_detail=:detail,
                    updated_at_utc=:now
                WHERE tenant_id=:tenant_id AND document_id=:document_id
                """
            ),
            {
                "tenant_id": tenant_id,
                "document_id": document_id,
                "code": code[:120],
                "detail": safe_detail,
                "now": now,
            },
        )
        await session.execute(
            text(
                """
                UPDATE docintel.document_capture_v2_classification_jobs
                SET job_status='FAILED', completed_at_utc=:now,
                    error_code=:code, error_detail=:detail, updated_at_utc=:now
                WHERE tenant_id=:tenant_id AND classification_job_id=:job_id
                """
            ),
            {
                "tenant_id": tenant_id,
                "job_id": job_id,
                "code": code[:120],
                "detail": safe_detail,
                "now": now,
            },
        )
        del detail

    async def _fail_job(
        self,
        *,
        tenant_id: str,
        job_id: uuid.UUID,
        document_id: uuid.UUID,
        attempt_no: int,
        correlation_id: str,
        failure: TechnicalFailure,
        duration_ms: float | None = None,
    ) -> None:
        async with tenant_session(tenant_id) as session:
            now = datetime.now(UTC)
            received_at = (
                await session.execute(
                    text(
                        "SELECT created_at_utc FROM docintel.document_capture_v2_uploads "
                        "WHERE tenant_id=:tenant_id AND document_id=:document_id"
                    ),
                    {"tenant_id": tenant_id, "document_id": document_id},
                )
            ).scalar_one_or_none()
            retry_delay = _retry_delay_seconds(failure, attempt_no, received_at)
            if retry_delay is not None:
                retry_code = "CLASSIFICATION_RETRY"
                logger.warning(
                    "capture_v2_classification_retry",
                    tenant_id=tenant_id,
                    document_id=str(document_id),
                    classification_job_id=str(job_id),
                    attempt_no=attempt_no,
                    technical_error_code=failure.code,
                    error_code=retry_code,
                    error_category=failure.category,
                    duration_ms=duration_ms,
                    retry_in_seconds=retry_delay,
                    correlation_id=correlation_id,
                )
                # The job keeps the failed attempt's own code (2026-10-20), so
                # the status listing can say whether the AI or the system
                # failed while the retry waits.
                await session.execute(
                    text(
                        """
                        UPDATE docintel.document_capture_v2_classification_jobs
                        SET job_status='PENDING', attempt_no=attempt_no+1,
                            due_at_utc=:due, locked_by=NULL, locked_at_utc=NULL,
                            error_code=:error_code, error_detail=:detail,
                            updated_at_utc=:now
                        WHERE tenant_id=:tenant_id AND classification_job_id=:job_id
                        """
                    ),
                    {
                        "tenant_id": tenant_id,
                        "job_id": job_id,
                        "due": now + timedelta(seconds=retry_delay),
                        "error_code": failure.code[:120],
                        "detail": safe_persisted_detail(retry_code),
                        "now": now,
                    },
                )
                await session.execute(
                    text(
                        """
                        UPDATE docintel.document_capture_v2_uploads
                        SET state='STORED', updated_at_utc=:now
                        WHERE tenant_id=:tenant_id AND document_id=:document_id
                        """
                    ),
                    {"tenant_id": tenant_id, "document_id": document_id, "now": now},
                )
            else:
                # Exhausted technical retries keep the established
                # CLASSIFICATION_FAILED. An AI failure keeps its own code
                # (2026-10-20), so Audit Core can tell the PC the plain reason.
                # A non-retryable failure (unreadable file, rejected request,
                # missing configuration) records its own code too.
                final_code = (
                    failure.code
                    if not failure.retryable or failure.code in AI_FAILURE_CODES
                    else "CLASSIFICATION_FAILED"
                )
                final_log = logger.info if failure.category == BUSINESS else logger.error
                final_log(
                    "capture_v2_classification_failed",
                    tenant_id=tenant_id,
                    document_id=str(document_id),
                    classification_job_id=str(job_id),
                    attempt_no=attempt_no,
                    technical_error_code=failure.code,
                    error_code=final_code,
                    retryable=failure.retryable,
                    error_category=failure.category,
                    duration_ms=duration_ms,
                    correlation_id=correlation_id,
                )
                await self._finish_failed(
                    session,
                    tenant_id=tenant_id,
                    job_id=job_id,
                    document_id=document_id,
                    code=final_code,
                    detail=safe_persisted_detail(final_code),
                )
            await session.commit()


_worker = CaptureV2ClassificationWorker()


def get_capture_v2_classifier_worker() -> CaptureV2ClassificationWorker:
    return _worker
