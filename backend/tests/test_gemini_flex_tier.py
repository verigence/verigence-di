"""Gemini's Flex tier for uploads nobody waits on (product owner 2026-11-12, migration 0067).

Flex is priced like the Batch API (half the standard price) and answers the same call in
minutes; DI asks for it on an upload's first classification and first reading, and (9 Dec
2026) on the retry after a refusal while a standard attempt still fits behind it. The last
attempt is always the standard tier, so the retry rule still holds."""
from __future__ import annotations

import inspect
from datetime import UTC, datetime, timedelta

import pytest

from verigence.di.document_ai import gemini_cost
from verigence.di.document_ai.gemini_cost import (
    FLEX_TIER,
    GEMINI_TIER,
    STANDARD_TIER,
    apply_service_tier,
    tier_timeout,
)
from verigence.di.retry_policy import (
    AI_MAX_ATTEMPTS,
    FLEX_REFUSAL_ALLOWANCE_SECONDS,
    attempt_tier,
    retry_delay_seconds,
)

pytestmark = pytest.mark.no_docker


def test_flex_is_asked_for_only_when_the_job_says_so() -> None:
    body: dict = {}
    assert apply_service_tier(body) == STANDARD_TIER and "service_tier" not in body
    assert tier_timeout(30.0, 360.0) == 30.0
    token = GEMINI_TIER.set(FLEX_TIER)
    try:
        assert apply_service_tier(body) == FLEX_TIER and body["service_tier"] == "flex"
        assert tier_timeout(30.0, 360.0) == 360.0
        assert gemini_cost.usage_from_response({}).service_tier == FLEX_TIER
    finally:
        GEMINI_TIER.reset(token)
    assert gemini_cost.usage_from_response({}).service_tier == STANDARD_TIER


def test_a_flex_upload_s_first_try_goes_to_flex() -> None:
    received = datetime(2026, 12, 9, 6, 0, tzinfo=UTC)
    assert attempt_tier("FLEX", attempt_no=1, received_at=received) == FLEX_TIER
    assert attempt_tier("FLEX", attempt_no=1, received_at=None) == FLEX_TIER
    assert attempt_tier("STANDARD", attempt_no=1, received_at=received) == STANDARD_TIER
    assert attempt_tier(None, attempt_no=1, received_at=received) == STANDARD_TIER


def test_the_retry_after_a_refusal_asks_flex_again_while_a_standard_attempt_still_fits() -> None:
    """9 Dec 2026. A refused Flex call costs nothing and says nothing about the document, so the
    second attempt asks Flex again -- when, were it refused too, the third (standard) attempt
    could still start within 25 minutes of receipt."""
    received = datetime(2026, 12, 9, 6, 0, tzinfo=UTC)
    # Refused within a minute of receipt, retried ten minutes later: room for another attempt.
    assert attempt_tier("FLEX", attempt_no=2, received_at=received,
                        now=received + timedelta(minutes=11)) == FLEX_TIER
    # The edge: now + 3 minutes for a refusal + 10 minutes' wait is exactly the 25th minute.
    assert attempt_tier("FLEX", attempt_no=2, received_at=received,
                        now=received + timedelta(minutes=12)) == FLEX_TIER
    assert attempt_tier("FLEX", attempt_no=2, received_at=received,
                        now=received + timedelta(minutes=12, seconds=1)) == STANDARD_TIER
    # Refused late (the page waited in the queue): a second refusal would leave no time.
    assert attempt_tier("FLEX", attempt_no=2, received_at=received,
                        now=received + timedelta(minutes=16)) == STANDARD_TIER
    # Not known when the page was received: no risk taken.
    assert attempt_tier("FLEX", attempt_no=2, received_at=None) == STANDARD_TIER
    assert attempt_tier("STANDARD", attempt_no=2, received_at=received,
                        now=received + timedelta(minutes=11)) == STANDARD_TIER


def test_the_last_attempt_is_always_the_standard_tier() -> None:
    received = datetime(2026, 12, 9, 6, 0, tzinfo=UTC)
    for attempt_no in (AI_MAX_ATTEMPTS, AI_MAX_ATTEMPTS + 1):
        assert attempt_tier("FLEX", attempt_no=attempt_no, received_at=received,
                            now=received + timedelta(minutes=1)) == STANDARD_TIER


def test_a_flex_retry_that_is_refused_is_still_followed_by_a_standard_attempt() -> None:
    """Whenever the rule sends a retry to Flex, the retry policy still grants the attempt after
    it, even if Flex takes its full allowance to refuse."""
    received = datetime(2026, 12, 9, 6, 0, tzinfo=UTC)
    for minute in range(0, 30):
        for second in (0, 30):
            now = received + timedelta(minutes=minute, seconds=second)
            if attempt_tier("FLEX", attempt_no=2, received_at=received, now=now) != FLEX_TIER:
                continue
            refused_at = now + timedelta(seconds=FLEX_REFUSAL_ALLOWANCE_SECONDS)
            assert retry_delay_seconds("DOCUMENT_AI_UNAVAILABLE", retryable=True, attempt_no=2,
                                       received_at=received, now=refused_at) is not None


def test_the_flex_wait_stays_inside_the_job_lease() -> None:
    from verigence.di.settings import Settings

    fields = Settings.model_fields
    assert fields["docai_gemini_flex_timeout_seconds"].default < fields["worker_lease_timeout_minutes"].default * 60


def test_both_workers_set_the_tier_around_their_gemini_call() -> None:
    from verigence.di.repositories import processing_jobs
    from verigence.di.workers import capture_v2_classifier, processor

    classifier = inspect.getsource(capture_v2_classifier)
    assert 'row.get("gemini_tier"), attempt_no=attempt_no, received_at=row.get("received_at_utc")' in classifier
    worker = inspect.getsource(processor)
    # The reading's place in the document's one budget: its own number plus the identification
    # attempts that failed before it. Only the day's own attempts; "Read again" is standard.
    assert 'attempt_no=budget_attempt(attempt_no, job.get("capture_v2_classification_attempt"))' in worker
    assert 'received_at=job.get("capture_v2_received_at")' in worker
    assert "if job_type in _V2_DAYTIME_JOB_TYPES" in worker
    claim = inspect.getsource(processing_jobs)
    assert "u.created_at_utc AS capture_v2_received_at" in claim
    assert "AS capture_v2_classification_attempt" in claim
