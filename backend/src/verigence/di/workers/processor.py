"""workers/processor.py — Async DI worker loops.

The legacy/V1 processing path remains sequential and unchanged in behaviour.
Document Capture V2 processing jobs are routed to a bounded worker pool so
extraction can start immediately after the hard classification gate and multiple
Booking documents can be extracted concurrently.

Both paths execute the same durable processing pipeline.  V2 only wraps the
configured adapter so the already-accepted byte-based V2 classification is reused
locally; extraction is delegated unchanged to the configured provider adapter.

Failure paths intentionally use stable technical codes, correlation ids and a
bounded code-location summary. Raw exception messages and full tracebacks are not
logged or persisted.
"""
from __future__ import annotations

import asyncio
import contextlib
import os
import socket
import time
import uuid
from decimal import Decimal
from typing import Any

import structlog
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from verigence.di import night_rest
from verigence.di.document_ai.adapter import DocumentAIAdapter, get_document_ai_adapter
from verigence.di.document_ai.gemini_cost import GEMINI_TIER, STANDARD_TIER
from verigence.di.document_ai.v2_preclassified_adapter import V2PreclassifiedAdapter
from verigence.di.integrations.audit_core import get_audit_core_link_client
from verigence.di.repositories.audit_links import (
    claim_pending_audit_link,
    mark_audit_link_attempt,
)
from verigence.di.repositories.backout import insert_backout_job
from verigence.di.repositories.processing_jobs import (
    RATE_LIMITED_CODE,
    SUPERSEDED_ERROR_CODE,
    cancel_superseded_job,
    claim_next_non_v2_job,
    claim_next_v2_job,
    close_job_after_handler_error,
    complete_job,
    defer_job_after_rate_limit,
    fail_job,
    job_superseded,
    retry_job,
    schedule_v2_fast_retry,
)
from verigence.di.retry_policy import (
    attempt_tier,
    budget_attempt,
    failure_kind,
    retry_delay_seconds,
)
from verigence.di.runtime_errors import (
    BUSINESS,
    CONFIGURATION,
    correlation_id_or_new,
    failure_category,
    safe_exception_context,
    safe_persisted_detail,
    technical_failure,
)
from verigence.di.settings import get_settings
from verigence.di.workers.heartbeat import WorkerStats
from verigence.di.workers.idle_wait import NOTIFY_BACKSTOP_SECONDS, idle_wait
from verigence.di.workers.job_runner import run_processing_job

logger = structlog.get_logger(__name__)

_NOTIFY_CHANNEL = "di_processing_jobs"
_V2_PROCESSING_CONCURRENCY = 4
_V2_FALLBACK_POLL_SECONDS = 0.5
_NOTIFY_REOPEN_SECONDS = 60.0  # a lost LISTEN connection is opened again at most this often
# Opening it is given this long and is done beside the lane, never in its turn
# (2026-11-21, see workers.capture_v2_classifier).
_NOTIFY_CONNECT_SECONDS = 5.0
# Capture V2 jobs whose failure may be followed by a daytime retry: the first
# attempt and the retries themselves.
_V2_DAYTIME_JOB_TYPES = frozenset({"INITIAL", "V2_FAST_RETRY"})


def _default_worker_id(prefix: str = "processing") -> str:
    try:
        hostname = socket.gethostname()
    except Exception:
        hostname = "unknown"
    return f"{prefix}.{hostname}.{os.getpid()}"


def _asyncpg_url(url: str) -> str:
    return (
        url
        .replace("postgresql+asyncpg://", "postgresql://")
        .replace("postgres+asyncpg://", "postgresql://")
    )


class _NotifyWorker:
    """Common LISTEN/NOTIFY lifecycle for processing workers."""

    def __init__(self, *, task_name: str, worker_prefix: str) -> None:
        self._task_name = task_name
        self._worker_prefix = worker_prefix
        self._task: asyncio.Task[None] | None = None
        self._stop_event = asyncio.Event()
        self._notify_event = asyncio.Event()
        self._notify_conn: Any | None = None
        self._notify_retry_at = 0.0
        self._reopening: asyncio.Task[bool] | None = None
        self._runtime_correlation_id = correlation_id_or_new()
        self.stats = WorkerStats()

    def start(self) -> None:
        self._stop_event.clear()
        self._notify_event.clear()
        self._task = asyncio.create_task(self._run(), name=self._task_name)
        logger.info(
            f"{self._task_name}_started",
            correlation_id=self._runtime_correlation_id,
        )

    async def stop(self) -> None:
        self._stop_event.set()
        self._notify_event.set()
        if self._task is not None:
            try:
                await asyncio.wait_for(self._task, timeout=30.0)
            except (TimeoutError, asyncio.CancelledError):
                self._task.cancel()
        await self._close_notify_conn()
        logger.info(
            f"{self._task_name}_stopped",
            correlation_id=self._runtime_correlation_id,
        )

    async def _open_notify_conn(self, notify_db_url: str) -> bool:
        try:
            import asyncpg
        except ImportError:
            logger.warning(
                "notify_listener_unavailable",
                error_code="NOTIFY_LISTENER_UNAVAILABLE",
                reason="asyncpg_not_installed",
                worker=self._task_name,
                correlation_id=self._runtime_correlation_id,
            )
            return False

        def _on_notify(
            connection: object,
            pid: int,
            channel: str,
            payload: str,
        ) -> None:
            del connection, pid
            logger.debug(
                "notify_received",
                channel=channel,
                payload=payload,
                correlation_id=self._runtime_correlation_id,
            )
            self._notify_event.set()

        conn: Any | None = None
        try:
            conn = await asyncpg.connect(_asyncpg_url(notify_db_url), timeout=_NOTIFY_CONNECT_SECONDS)
            await asyncio.wait_for(
                conn.add_listener(_NOTIFY_CHANNEL, _on_notify), timeout=_NOTIFY_CONNECT_SECONDS
            )
            self._notify_conn = conn
            logger.info(
                "notify_listener_started",
                channel=_NOTIFY_CHANNEL,
                worker=self._task_name,
                correlation_id=self._runtime_correlation_id,
            )
            return True
        except Exception as exc:  # noqa: BLE001
            if conn is not None:
                with contextlib.suppress(Exception):
                    conn.terminate()
            logger.warning(
                "notify_listener_failed",
                error_code="NOTIFY_LISTENER_UNAVAILABLE",
                fallback="poll_only",
                worker=self._task_name,
                correlation_id=self._runtime_correlation_id,
                **safe_exception_context(exc),
            )
            return False

    async def _close_notify_conn(self) -> None:
        if self._reopening is not None:
            self._reopening.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._reopening
            self._reopening = None
        if self._notify_conn is not None:
            with contextlib.suppress(Exception):
                await self._notify_conn.close()
            self._notify_conn = None

    async def _keep_listening(self, notify_db_url: str, notify_active: bool) -> bool:
        """Called at the top of every turn of a lane. Returns whether job
        notifications work for the turn ahead.

        The night's rest (verigence.di.night_rest): a resting worker closes its
        LISTEN connection -- the database drops it anyway when it stops -- and
        waits here, asking the database nothing, until it is woken; then it
        listens again. By day a LISTEN connection found closed is opened again,
        at most once a minute: without that a lane whose connection was lost
        went on with its six-second timer for good and was never woken at once
        again.

        It is opened beside the lane, never in its turn (2026-11-21): this
        returns at once, the lane looks for work on its short timer and takes
        documents as before, and a later turn finds the connection open."""
        if night_rest.resting():
            await self._close_notify_conn()
            await night_rest.wait_until_awake(self._stop_event)
            self._notify_retry_at = 0.0
            if self._stop_event.is_set():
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
        if not notify_db_url.strip() or time.monotonic() < self._notify_retry_at:
            return False
        self._notify_retry_at = time.monotonic() + _NOTIFY_REOPEN_SECONDS
        self._notify_conn = None
        self._reopening = asyncio.create_task(
            self._open_notify_conn(notify_db_url), name=f"{self._task_name}-listen"
        )
        return False

    async def _run(self) -> None:  # pragma: no cover - abstract runtime loop
        raise NotImplementedError


class ProcessingWorker(_NotifyWorker):
    """Sequential legacy/V1 worker plus Audit-link delivery."""

    def __init__(self) -> None:
        super().__init__(task_name="processing-worker", worker_prefix="processing")

    async def _run(self) -> None:
        settings = get_settings()
        poll_interval: int = getattr(settings, "worker_poll_interval_seconds", 30)
        worker_id = getattr(settings, "worker_id", None) or _default_worker_id()
        notify_db_url: str = getattr(settings, "worker_notify_db_url", "") or ""

        engine = create_async_engine(str(settings.database_url), echo=False)
        session_factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
        ai_adapter = get_document_ai_adapter()
        log = logger.bind(
            worker_id=worker_id,
            processing_lane="legacy",
            correlation_id=self._runtime_correlation_id,
        )

        notify_active = False
        if notify_db_url.strip():
            notify_active = await self._open_notify_conn(notify_db_url)
        else:
            log.info(
                "notify_listener_fallback",
                reason="DI_WORKER_NOTIFY_DB_URL_not_set",
                poll_interval_seconds=poll_interval,
            )

        log.info(
            "processing_worker_loop_started",
            poll_interval=poll_interval,
            notify_active=notify_active,
        )

        try:
            while not self._stop_event.is_set():
                notify_active = await self._keep_listening(notify_db_url, notify_active)
                if self._stop_event.is_set():
                    break
                self.stats.cycles += 1
                try:
                    # Link delivery remains independent of extraction. One pending
                    # link per loop preserves the existing V1 behaviour.
                    did_work = await self._process_pending_audit_link(
                        session_factory=session_factory,
                        log=log,
                    )
                    if not did_work:
                        did_work = await self._process_one(
                            session_factory=session_factory,
                            worker_id=worker_id,
                            ai_adapter=ai_adapter,
                            log=log,
                        )
                except Exception as exc:  # noqa: BLE001
                    failure = technical_failure(exc, operation="worker")
                    log.error(
                        "processing_worker_loop_error",
                        error_code=failure.code,
                        retryable=failure.retryable,
                        **safe_exception_context(exc),
                    )
                    did_work = False

                if not did_work:
                    self._notify_event.clear()
                    await idle_wait(self._notify_event, poll_interval)
        finally:
            await engine.dispose()

    async def _process_pending_audit_link(
        self,
        *,
        session_factory: async_sessionmaker[AsyncSession],
        log: Any,
    ) -> bool:
        async with session_factory() as session, session.begin():
            link = await claim_pending_audit_link(session)
            if link is None:
                return False

            tenant_id = str(link["tenant_id"])
            document_id: uuid.UUID = link["document_id"]
            requirement_ref = str(link["audit_requirement_ref"])
            correlation_id = correlation_id_or_new(link.get("correlation_id"))
            link_log = log.bind(
                tenant_id=tenant_id,
                document_id=str(document_id),
                audit_requirement_ref=requirement_ref,
                correlation_id=correlation_id,
            )
            try:
                await get_audit_core_link_client().link_booking_document(
                    requirement_ref=requirement_ref,
                    document_id=str(document_id),
                    correlation_id=correlation_id,
                )
            except Exception as exc:  # noqa: BLE001
                failure = technical_failure(exc, operation="audit_core_link")
                safe_detail = safe_persisted_detail(failure.code)
                await mark_audit_link_attempt(
                    session,
                    tenant_id=tenant_id,
                    document_id=document_id,
                    acknowledged=False,
                    error_summary=f"{failure.code}: {safe_detail}",
                    retryable=failure.retryable,
                )
                link_log.warning(
                    "audit_document_link_delivery_failed" if failure.retryable
                    else "audit_document_link_delivery_permanently_failed",
                    attempt=int(link["audit_link_attempt_count"]) + 1,
                    error_code=failure.code,
                    retryable=failure.retryable,
                    **safe_exception_context(exc),
                )
            else:
                await mark_audit_link_attempt(
                    session,
                    tenant_id=tenant_id,
                    document_id=document_id,
                    acknowledged=True,
                )
                link_log.info(
                    "audit_document_link_acknowledged",
                    attempt=int(link["audit_link_attempt_count"]) + 1,
                )
            return True

    async def _process_one(
        self,
        *,
        session_factory: async_sessionmaker[AsyncSession],
        worker_id: str,
        ai_adapter: DocumentAIAdapter,
        log: Any,
    ) -> bool:
        async with session_factory() as session:
            async with session.begin():
                job = await claim_next_non_v2_job(session, worker_id=worker_id)
            if job is None:
                return False

        outcome = await _execute_claimed_job(
            session_factory=session_factory,
            job=job,
            ai_adapter=ai_adapter,
            log=log,
        )
        self.stats.record(outcome)
        return True


class V2ProcessingWorker(_NotifyWorker):
    """One lane of the bounded V2 extraction pool.

    A classified V2 document has already passed the Step-1 hard gate.  This lane
    claims only those jobs and reuses that accepted classification, so no second
    provider classification call is made.  The unchanged processing pipeline then
    performs extraction, normalization, validation, lineage and scoring.
    """

    def __init__(self, slot: int) -> None:
        self._slot = slot
        super().__init__(
            task_name=f"v2-processing-worker-{slot}",
            worker_prefix=f"v2-processing-{slot}",
        )

    async def _run(self) -> None:
        settings = get_settings()
        worker_id = _default_worker_id(self._worker_prefix)
        notify_db_url: str = getattr(settings, "worker_notify_db_url", "") or ""
        engine = create_async_engine(str(settings.database_url), echo=False)
        session_factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
        delegate = get_document_ai_adapter()
        log = logger.bind(
            worker_id=worker_id,
            processing_lane="capture_v2",
            pool_slot=self._slot,
            correlation_id=self._runtime_correlation_id,
        )

        notify_active = False
        if notify_db_url.strip():
            notify_active = await self._open_notify_conn(notify_db_url)
        if not notify_active:
            log.info(
                "v2_notify_listener_fallback",
                poll_interval_seconds=_V2_FALLBACK_POLL_SECONDS,
            )

        log.info(
            "v2_processing_worker_loop_started",
            notify_active=notify_active,
            fallback_poll_seconds=_V2_FALLBACK_POLL_SECONDS,
        )
        try:
            while not self._stop_event.is_set():
                notify_active = await self._keep_listening(notify_db_url, notify_active)
                if self._stop_event.is_set():
                    break
                self.stats.cycles += 1
                try:
                    did_work = await self._process_one(
                        session_factory=session_factory,
                        worker_id=worker_id,
                        delegate=delegate,
                        log=log,
                    )
                except Exception as exc:  # noqa: BLE001
                    failure = technical_failure(exc, operation="worker")
                    log.error(
                        "v2_processing_worker_loop_error",
                        error_code=failure.code,
                        retryable=failure.retryable,
                        **safe_exception_context(exc),
                    )
                    did_work = False

                if not did_work:
                    self._notify_event.clear()
                    await idle_wait(
                        self._notify_event,
                        NOTIFY_BACKSTOP_SECONDS if notify_active else _V2_FALLBACK_POLL_SECONDS,
                    )
        finally:
            await engine.dispose()

    async def _process_one(
        self,
        *,
        session_factory: async_sessionmaker[AsyncSession],
        worker_id: str,
        delegate: DocumentAIAdapter,
        log: Any,
    ) -> bool:
        async with session_factory() as session:
            async with session.begin():
                job = await claim_next_v2_job(session, worker_id=worker_id)
            if job is None:
                return False

        document_type_key = str(job["capture_v2_document_type_key"])
        raw_confidence = job["capture_v2_classification_confidence"]
        classification_confidence = (
            Decimal(str(raw_confidence)) if raw_confidence is not None else Decimal("0")
        )
        adapter = V2PreclassifiedAdapter(
            delegate,
            document_type_key=document_type_key,
            confidence=classification_confidence,
        )
        outcome = await _execute_claimed_job(
            session_factory=session_factory,
            job=job,
            ai_adapter=adapter,
            log=log.bind(
                capture_v2_document_type_key=document_type_key,
                capture_v2_classification_confidence=str(classification_confidence),
                classification_reused=True,
            ),
        )
        self.stats.record(outcome)
        return True


async def _execute_claimed_job(
    *,
    session_factory: async_sessionmaker[AsyncSession],
    job: dict[str, Any],
    ai_adapter: DocumentAIAdapter,
    log: Any,
) -> str:
    """Run one claimed job; returns ``completed``, ``failed`` or ``superseded``.

    The job context is also bound to structlog contextvars for the duration of
    the job so adapter, repository and rules logs carry it without threading
    it through every call.
    """
    correlation_id = correlation_id_or_new(job.get("correlation_id"))
    context: dict[str, Any] = {
        "tenant_id": str(job["tenant_id"]),
        "document_id": str(job["document_id"]),
        "processing_job_id": str(job["processing_job_id"]),
        "correlation_id": correlation_id,
        "job_type": str(job["job_type"]),
        "attempt_no": int(job["attempt_no"]),
    }
    with structlog.contextvars.bound_contextvars(**context):
        return await _execute_claimed_job_in_context(
            session_factory=session_factory,
            job=job,
            ai_adapter=ai_adapter,
            log=log.bind(**context),
            correlation_id=correlation_id,
        )


async def _execute_claimed_job_in_context(
    *,
    session_factory: async_sessionmaker[AsyncSession],
    job: dict[str, Any],
    ai_adapter: DocumentAIAdapter,
    log: Any,
    correlation_id: str,
) -> str:
    tenant_id: str = str(job["tenant_id"])
    job_id: uuid.UUID = job["processing_job_id"]
    document_id: uuid.UUID = job["document_id"]
    job_type: str = str(job["job_type"])
    attempt_no = int(job["attempt_no"])
    # Only claim_next_v2_job's LEFT JOIN populates this key with a non-NULL
    # value (the document has a Capture V2 upload row); claim_next_non_v2_job
    # explicitly excludes such documents, so this is a reliable signal for
    # which retry policy a first failure should get, below.
    is_capture_v2 = job.get("capture_v2_document_type_key") is not None

    job_log = log
    job_log.info("job_claimed")

    # A retry queued while the document was failing may
    # run after another attempt already PROCESSED it: nothing to do.
    if job_type != "INITIAL":
        async with session_factory() as session, session.begin():
            superseded = await job_superseded(
                session, tenant_id=tenant_id, document_id=document_id, processing_job_id=job_id,
            )
            if superseded:
                await cancel_superseded_job(session, tenant_id=tenant_id, processing_job_id=job_id)
        if superseded:
            job_log.info("job_superseded", error_code=SUPERSEDED_ERROR_CODE)
            return "superseded"

    job_start = time.monotonic()
    # Flex (half price, migration 0067) for an upload's first reading, and for the retry
    # after a refusal while a standard attempt still fits behind it (retry_policy.attempt_tier);
    # a person's "Read again" and the like go to the standard tier.
    tier_token = GEMINI_TIER.set(
        attempt_tier(
            job.get("capture_v2_gemini_tier"),
            attempt_no=budget_attempt(attempt_no, job.get("capture_v2_classification_attempt")),
            received_at=job.get("capture_v2_received_at"),
        )
        if job_type in _V2_DAYTIME_JOB_TYPES
        else STANDARD_TIER
    )
    try:
        return await _run_claimed_job(
            job=job, session_factory=session_factory, ai_adapter=ai_adapter, job_log=job_log,
            tenant_id=tenant_id, job_id=job_id, document_id=document_id, job_type=job_type,
            attempt_no=attempt_no, is_capture_v2=is_capture_v2, correlation_id=correlation_id,
            job_start=job_start,
        )
    finally:
        GEMINI_TIER.reset(tier_token)


async def _run_claimed_job(
    *,
    job: dict[str, Any],
    session_factory: Any,
    ai_adapter: DocumentAIAdapter,
    job_log: Any,
    tenant_id: str,
    job_id: uuid.UUID,
    document_id: uuid.UUID,
    job_type: str,
    attempt_no: int,
    is_capture_v2: bool,
    correlation_id: str,
    job_start: float,
) -> str:
    async with session_factory() as session:
        try:
            async with session.begin():
                result = await run_processing_job(
                    session=session,
                    tenant_id=tenant_id,
                    document_id=document_id,
                    processing_job_id=job_id,
                    job_type=job_type,
                    correlation_id=correlation_id,
                    ai_adapter=ai_adapter,
                )

            if result.success:
                async with session_factory() as s2, s2.begin():
                    await complete_job(
                        s2,
                        tenant_id=tenant_id,
                        processing_job_id=job_id,
                        success=True,
                    )
                total_ms = round((time.monotonic() - job_start) * 1000, 1)
                job_log.info(
                    "job_completed",
                    confidence_score=str(result.confidence_score),
                    human_verification_status=result.human_verification_status,
                    total_duration_ms=total_ms,
                )
                return "completed"

            await _handle_failure_safely(
                session_factory=session_factory,
                tenant_id=tenant_id,
                job_id=job_id,
                document_id=document_id,
                correlation_id=correlation_id,
                processing_run_id=result.processing_run_id,
                error_code=result.error_code,
                error_detail=result.error_detail,
                retryable=result.retryable,
                attempt_no=attempt_no,
                job_type=job_type,
                is_capture_v2=is_capture_v2,
                job_log=job_log,
                duration_ms=round((time.monotonic() - job_start) * 1000, 1),
            )
            return "failed"

        except Exception as exc:  # noqa: BLE001
            failure = technical_failure(exc, operation="worker")
            job_log.error(
                "job_runner_unexpected_escape",
                error_code=failure.code,
                retryable=failure.retryable,
                error_category=failure.category,
                duration_ms=round((time.monotonic() - job_start) * 1000, 1),
                **safe_exception_context(exc),
            )
            await _handle_failure_safely(
                session_factory=session_factory,
                tenant_id=tenant_id,
                job_id=job_id,
                document_id=document_id,
                correlation_id=correlation_id,
                processing_run_id=None,
                error_code=failure.code,
                error_detail=failure.detail,
                retryable=failure.retryable,
                attempt_no=attempt_no,
                job_type=job_type,
                is_capture_v2=is_capture_v2,
                job_log=job_log,
                duration_ms=round((time.monotonic() - job_start) * 1000, 1),
            )
            return "failed"


async def _handle_failure_safely(**kwargs: Any) -> None:
    """_handle_failure, and if recording the failure itself fails, close
    the job anyway: left RUNNING, the stale-job reaper would reset and re-run
    it every lease period, forever (seen live for NIGHTLY_REPROCESS)."""
    try:
        await _handle_failure(**kwargs)
    except Exception as exc:  # noqa: BLE001
        failure = technical_failure(exc, operation="worker")
        kwargs["job_log"].error(
            "job_failure_handling_failed",
            error_code=failure.code,
            **safe_exception_context(exc),
        )
        async with kwargs["session_factory"]() as session, session.begin():
            await close_job_after_handler_error(
                session,
                tenant_id=kwargs["tenant_id"],
                processing_job_id=kwargs["job_id"],
                error_code=kwargs.get("error_code") or failure.code,
            )


async def _handle_failure(
    *,
    session_factory: async_sessionmaker[AsyncSession],
    tenant_id: str,
    job_id: uuid.UUID,
    document_id: uuid.UUID,
    correlation_id: str,
    processing_run_id: uuid.UUID | None,
    error_code: str | None,
    error_detail: str | None,
    retryable: bool,
    attempt_no: int,
    is_capture_v2: bool,
    job_log: Any,
    duration_ms: float | None = None,
    job_type: str = "INITIAL",
) -> None:
    from datetime import UTC, datetime

    from sqlalchemy import text

    del error_detail  # Never persist a raw exception/provider detail from a caller.
    safe_code = error_code or "WORKER_INTERNAL_ERROR"
    safe_detail = safe_persisted_detail(safe_code)
    error_class = "RETRYABLE" if retryable else "NON_RETRYABLE"
    error_category = failure_category(safe_code)

    # Capture V2 follows the product owner's retry rule (2026-10-21, see
    # retry_policy.py): an AI or technical failure is tried again at T0+10
    # and T0+20 minutes, and only the first attempt and its retries take
    # part -- a person's "Read again" is one attempt of its own. There is no
    # night re-read (2026-10-22). A quota hit counts like any other AI failure.
    if is_capture_v2:
        delay = None
        if job_type in _V2_DAYTIME_JOB_TYPES:
            # One budget per document, inside 25 minutes of receipt
            # (2026-10-21 review): attempt_no continues classification's.
            async with session_factory() as session:
                budget = (
                    await session.execute(
                        text(
                            "SELECT u.created_at_utc, "
                            "  (SELECT MAX(c.attempt_no) FROM docintel.document_capture_v2_classification_jobs c "
                            "   WHERE c.tenant_id=u.tenant_id AND c.document_id=u.document_id) AS classification_attempt "
                            "FROM docintel.document_capture_v2_uploads u "
                            "WHERE u.tenant_id=:tenant_id AND u.document_id=:document_id"
                        ),
                        {"tenant_id": tenant_id, "document_id": document_id},
                    )
                ).mappings().one_or_none()
            delay = retry_delay_seconds(
                safe_code,
                retryable=retryable,
                attempt_no=budget_attempt(attempt_no, budget["classification_attempt"] if budget else None),
                received_at=budget["created_at_utc"] if budget else None,
            )
        if delay is not None:
            async with session_factory() as session, session.begin():
                await retry_job(
                    session,
                    tenant_id=tenant_id,
                    processing_job_id=job_id,
                    error_code=safe_code,
                    error_detail=safe_detail,
                )
                await schedule_v2_fast_retry(
                    session,
                    tenant_id=tenant_id,
                    document_id=document_id,
                    correlation_id=correlation_id,
                    attempt_no=attempt_no + 1,
                    delay_seconds=delay,
                )
            job_log.warning(
                "job_retry_pending",
                error_class=error_class,
                error_code=safe_code,
                error_category=error_category,
                failure_kind=failure_kind(safe_code),
                attempt_no=attempt_no,
                duration_ms=duration_ms,
                is_capture_v2=True,
                fast_retry_scheduled=True,
                retry_in_seconds=delay,
            )
            return

    # A quota hit is the burst's doing, not the document's: wait it out
    # without spending the attempt (see defer_job_after_rate_limit). Legacy
    # (non-Capture-V2) documents only.
    elif safe_code == RATE_LIMITED_CODE:
        async with session_factory() as session, session.begin():
            deferred_for = await defer_job_after_rate_limit(
                session, tenant_id=tenant_id, processing_job_id=job_id,
            )
        if deferred_for is not None:
            job_log.warning(
                "job_rate_limited_deferred",
                error_code=safe_code,
                error_category=error_category,
                attempt_no=attempt_no,
                duration_ms=duration_ms,
                retry_in_seconds=deferred_for,
                is_capture_v2=is_capture_v2,
            )
            return

    # A legacy (non-Capture-V2) document's failure is final at once. Its first
    # retryable failure used to wait as RETRY_PENDING for the once-daily retry
    # (scheduler/beat.py), which is gone (product owner, 20 Nov 2026); left
    # waiting, the document would never be read and never be reported failed.
    # Capture V2's daytime retries are scheduled above.
    settings = get_settings()
    ttl_hours: int = settings.backout_ttl_hours

    async with session_factory() as session, session.begin():
        await fail_job(
            session,
            tenant_id=tenant_id,
            processing_job_id=job_id,
            document_id=document_id,
            error_code=safe_code,
            error_detail=safe_detail,
        )
        await session.execute(
            text("""
                UPDATE docintel.documents
                SET processing_status     = 'FAILED',
                    confirmation_status   = 'NOT_CONFIRMED',
                    processing_failure_code   = :error_code,
                    processing_failure_detail = :error_detail,
                    updated_at_utc        = :now
                WHERE tenant_id = :tid AND document_id = :doc_id
                  AND processing_status != 'PROCESSED'
            """),
            {
                "tid": tenant_id,
                "doc_id": document_id,
                "error_code": safe_code,
                "error_detail": safe_detail,
                "now": datetime.now(UTC),
            },
        )
        await insert_backout_job(
            session,
            tenant_id=tenant_id,
            document_id=document_id,
            processing_job_id=job_id,
            processing_run_id=processing_run_id,
            error_class=error_class,
            error_code=safe_code,
            error_detail=safe_detail,
            ttl_hours=ttl_hours,
        )

    # A business outcome (ambiguous, unreadable, blocked ...) is the expected
    # answer for that document, not an incident; configuration needs an admin.
    if error_category == BUSINESS:
        backout_log = job_log.info
    elif error_category == CONFIGURATION:
        backout_log = job_log.warning
    else:
        backout_log = job_log.error
    backout_log(
        "job_failed_backout",
        error_class=error_class,
        error_code=safe_code,
        error_category=error_category,
        attempt_no=attempt_no,
        duration_ms=duration_ms,
        ttl_hours=ttl_hours,
    )


class ProcessingWorkerGroup:
    """One legacy lane plus a bounded V2 extraction pool."""

    def __init__(self, v2_concurrency: int = _V2_PROCESSING_CONCURRENCY) -> None:
        self._legacy = ProcessingWorker()
        self._v2 = [V2ProcessingWorker(slot + 1) for slot in range(v2_concurrency)]

    def start(self) -> None:
        self._legacy.start()
        for worker in self._v2:
            worker.start()
        logger.info(
            "processing_worker_group_started",
            v2_concurrency=len(self._v2),
        )

    async def stop(self) -> None:
        await asyncio.gather(
            self._legacy.stop(),
            *(worker.stop() for worker in self._v2),
        )
        logger.info("processing_worker_group_stopped")


_worker = ProcessingWorkerGroup()


def get_worker() -> ProcessingWorkerGroup:
    return _worker
