"""Gemini's Flex tier for uploads nobody waits on (product owner 2026-11-12, migration 0067).

Flex is priced like the Batch API (half the standard price) and answers the same call in
minutes; DI asks for it on an upload's first classification and first reading only. Every
retry is the standard tier (asking Flex again on the retry was tried on 9-10 Dec 2026 and
taken back: four in five of those retries were refused again)."""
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
    attempt_tier,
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


def test_every_retry_is_the_standard_tier() -> None:
    """A refusal is followed by more refusals: on 10 Dec 2026, 52 of the 65 retries sent to
    Flex were refused again and each document waited another ten minutes. So whatever the
    time left, the attempt after a refusal is a standard one."""
    received = datetime(2026, 12, 10, 6, 0, tzinfo=UTC)
    for attempt_no in range(2, AI_MAX_ATTEMPTS + 2):
        for minute in (1, 11, 12, 16, 24):
            assert attempt_tier("FLEX", attempt_no=attempt_no, received_at=received,
                                now=received + timedelta(minutes=minute)) == STANDARD_TIER
        assert attempt_tier("FLEX", attempt_no=attempt_no, received_at=None) == STANDARD_TIER
        assert attempt_tier("STANDARD", attempt_no=attempt_no, received_at=received) == STANDARD_TIER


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
