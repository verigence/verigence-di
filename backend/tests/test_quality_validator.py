"""tests/test_quality_validator.py — Unit tests for the upload validator.

All tests are marked no_docker. The DB session is replaced by an AsyncMock so
no real PostgreSQL connection is needed.

Tests cover:
- Zero-byte file → CORRUPT / FILE_EMPTY
- Structurally corrupt image → CORRUPT / INVALID_FILE_CONTENT
- Missing quality policy → CORRUPT / QUALITY_POLICY_NOT_CONFIGURED
- FIT result when all rules pass
- NOT_FIT result when a rule fails
- Quality results are persisted (INSERT called per rule)
"""
from __future__ import annotations

import uuid
from unittest.mock import AsyncMock, MagicMock

import pytest

from verigence.di.domain.enums import UploadStatus
from verigence.di.quality.validator import validate_upload

pytestmark = pytest.mark.no_docker

# ── DB mock helpers ───────────────────────────────────────────────────────────

def _make_session(
    *,
    quality_policy: list | None = None,
    catalog_rows: list | None = None,
) -> AsyncMock:
    """Build a minimal async SQLAlchemy session mock.

    quality_policy: value returned for tenant_settings.quality_policy
                    None → row not found (no policy configured)
    catalog_rows:   list of {rule_key, implementation_key} dicts for the catalog
    """
    session = AsyncMock()

    # Prepare execute side effects in call order:
    # 1st execute → tenant quality_policy query
    # 2nd execute → quality_rule_catalog query
    # subsequent executes → INSERT quality_results rows (one per rule)

    policy_mapping = MagicMock()
    policy_mapping.__getitem__ = MagicMock(side_effect=lambda k: quality_policy)

    policy_result = MagicMock()
    policy_result.one_or_none.return_value = (
        policy_mapping if quality_policy is not None else None
    )

    # Build catalog result mock
    catalog_result = MagicMock()
    mappings_result = MagicMock()
    mappings_result.all.return_value = catalog_rows or []
    catalog_result.mappings.return_value = mappings_result

    # INSERT returns don't matter
    insert_result = MagicMock()

    # execute returns: policy → catalog → inserts (unlimited)
    session.execute = AsyncMock(
        side_effect=[policy_result, catalog_result] + [insert_result] * 20
    )

    return session


def _pdf_bytes() -> bytes:
    return (
        b"%PDF-1.4\n"
        b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n"
        b"2 0 obj\n<< /Type /Pages /Kids [3 0 R] /Count 1 >>\nendobj\n"
        b"3 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] >>\nendobj\n"
        b"xref\n0 4\n"
        b"0000000000 65535 f \n"
        b"0000000009 00000 n \n"
        b"0000000058 00000 n \n"
        b"0000000115 00000 n \n"
        b"trailer\n<< /Size 4 /Root 1 0 R >>\n"
        b"startxref\n190\n%%EOF\n"
    )


def _jpeg_bytes() -> bytes:
    return b"\xff\xd8\xff\xe0" + b"\x00" * 16 + b"\xff\xd9"


# ── Zero-byte file ────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_zero_byte_file_returns_corrupt() -> None:
    session = AsyncMock()
    result = await validate_upload(
        session=session,
        tenant_id="t1",
        document_id=uuid.uuid4(),
        data=b"",
        declared_mime="application/pdf",
        filename="empty.pdf",
    )
    assert result.upload_status == UploadStatus.CORRUPT
    assert result.upload_issue_code == "FILE_EMPTY"
    # No DB calls needed for empty-file short-circuit
    session.execute.assert_not_called()


# ── Missing quality policy ─────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_missing_quality_policy_returns_corrupt() -> None:
    session = _make_session(quality_policy=None)
    result = await validate_upload(
        session=session,
        tenant_id="t1",
        document_id=uuid.uuid4(),
        data=_pdf_bytes(),
        declared_mime="application/pdf",
        filename="test.pdf",
    )
    assert result.upload_status == UploadStatus.CORRUPT
    assert result.upload_issue_code == "QUALITY_POLICY_NOT_CONFIGURED"


# ── Empty quality policy (no rules) → FIT ────────────────────────────────────

@pytest.mark.asyncio
async def test_empty_policy_no_rules_returns_fit() -> None:
    session = _make_session(quality_policy=[], catalog_rows=[])
    # Use structurally valid PDF — pypdf parses it, PIL not involved
    result = await validate_upload(
        session=session,
        tenant_id="t1",
        document_id=uuid.uuid4(),
        data=_pdf_bytes(),
        declared_mime="application/pdf",
        filename="test.pdf",
    )
    assert result.upload_status == UploadStatus.FIT
    assert result.upload_issue_code is None
    assert result.quality_results == []


# ── Rule with PASS → FIT ──────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_passing_rule_returns_fit() -> None:
    policy = [
        {"rule_key": "file_not_empty", "enabled": True, "parameters": {}},
    ]
    catalog = [
        {"rule_key": "file_not_empty", "implementation_key": "di.quality.file_not_empty"},
    ]
    session = _make_session(quality_policy=policy, catalog_rows=catalog)

    result = await validate_upload(
        session=session,
        tenant_id="t1",
        document_id=uuid.uuid4(),
        data=_pdf_bytes(),
        declared_mime="application/pdf",
        filename="test.pdf",
    )
    assert result.upload_status == UploadStatus.FIT
    assert len(result.quality_results) == 1
    assert result.quality_results[0].outcome == "PASS"


# ── Rule with FAIL → NOT_FIT ──────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_failing_rule_returns_not_fit() -> None:
    policy = [
        # max_bytes=1 → will FAIL for any real content
        {"rule_key": "file_size_max", "enabled": True, "parameters": {"max_bytes": 1}},
    ]
    catalog = [
        {"rule_key": "file_size_max", "implementation_key": "di.quality.file_size_max"},
    ]
    session = _make_session(quality_policy=policy, catalog_rows=catalog)

    result = await validate_upload(
        session=session,
        tenant_id="t1",
        document_id=uuid.uuid4(),
        data=_pdf_bytes(),
        declared_mime="application/pdf",
        filename="test.pdf",
    )
    assert result.upload_status == UploadStatus.NOT_FIT
    assert result.upload_issue_code is not None
    assert len(result.quality_results) == 1
    assert result.quality_results[0].outcome == "FAIL"


# ── Disabled rule is skipped ──────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_disabled_rule_is_skipped() -> None:
    policy = [
        {"rule_key": "file_size_max", "enabled": False, "parameters": {"max_bytes": 1}},
    ]
    catalog = [
        {"rule_key": "file_size_max", "implementation_key": "di.quality.file_size_max"},
    ]
    session = _make_session(quality_policy=policy, catalog_rows=catalog)

    result = await validate_upload(
        session=session,
        tenant_id="t1",
        document_id=uuid.uuid4(),
        data=_pdf_bytes(),
        declared_mime="application/pdf",
        filename="test.pdf",
    )
    # Disabled rule must not run → FIT with zero quality_results
    assert result.upload_status == UploadStatus.FIT
    assert result.quality_results == []


# ── Rule_key missing from catalog → ERROR outcome, but overall FIT ───────────

@pytest.mark.asyncio
async def test_rule_key_not_in_catalog_produces_error_outcome() -> None:
    policy = [
        {"rule_key": "ghost_rule", "enabled": True, "parameters": {}},
    ]
    catalog: list = []  # empty catalog
    session = _make_session(quality_policy=policy, catalog_rows=catalog)

    result = await validate_upload(
        session=session,
        tenant_id="t1",
        document_id=uuid.uuid4(),
        data=_pdf_bytes(),
        declared_mime="application/pdf",
        filename="test.pdf",
    )
    # ERROR but no FAIL → FIT
    assert result.upload_status == UploadStatus.FIT
    assert len(result.quality_results) == 1
    assert result.quality_results[0].outcome == "ERROR"


# ── Multiple rules: one FAIL makes overall NOT_FIT ────────────────────────────

@pytest.mark.asyncio
async def test_multiple_rules_one_fail_is_not_fit() -> None:
    policy = [
        {"rule_key": "file_not_empty", "enabled": True, "parameters": {}},
        {"rule_key": "file_size_max", "enabled": True, "parameters": {"max_bytes": 1}},
    ]
    catalog = [
        {"rule_key": "file_not_empty", "implementation_key": "di.quality.file_not_empty"},
        {"rule_key": "file_size_max", "implementation_key": "di.quality.file_size_max"},
    ]
    session = _make_session(quality_policy=policy, catalog_rows=catalog)

    result = await validate_upload(
        session=session,
        tenant_id="t1",
        document_id=uuid.uuid4(),
        data=_pdf_bytes(),
        declared_mime="application/pdf",
        filename="test.pdf",
    )
    assert result.upload_status == UploadStatus.NOT_FIT
    assert len(result.quality_results) == 2
    outcomes = {r.rule_key: r.outcome for r in result.quality_results}
    assert outcomes["file_not_empty"] == "PASS"
    assert outcomes["file_size_max"] == "FAIL"


# ── UPLOADER_CONFIRMED: the person sent a refused page again (2026-11-06) ─────

def _small_png() -> bytes:
    import io as _io

    from PIL import Image

    buf = _io.BytesIO()
    Image.new("L", (300, 200), 255).save(buf, format="PNG")
    return buf.getvalue()


_SIZE_POLICY = [{"rule_key": "di.quality.image_min_dimensions", "enabled": True,
                 "parameters": {"min_width": 800, "min_height": 600}}]
_SIZE_CATALOG = [{"rule_key": "di.quality.image_min_dimensions",
                  "implementation_key": "di.quality.image_min_dimensions"}]


@pytest.mark.asyncio
async def test_a_small_page_is_refused_unless_the_uploader_confirmed_it() -> None:
    pytest.importorskip("PIL")
    enforced = await validate_upload(
        session=_make_session(quality_policy=_SIZE_POLICY, catalog_rows=_SIZE_CATALOG),
        tenant_id="t1", document_id=uuid.uuid4(), data=_small_png(), declared_mime="image/png", filename="p.png",
    )
    assert enforced.upload_status == UploadStatus.NOT_FIT
    assert enforced.upload_issue_code == "DI_QUALITY_IMAGE_MIN_DIMENSIONS"

    confirmed = await validate_upload(
        session=_make_session(quality_policy=_SIZE_POLICY, catalog_rows=_SIZE_CATALOG),
        tenant_id="t1", document_id=uuid.uuid4(), data=_small_png(), declared_mime="image/png", filename="p.png",
        image_rules_advisory=True,
    )
    assert confirmed.upload_status == UploadStatus.FIT
    # The score is still recorded for tuning.
    assert [r.outcome for r in confirmed.quality_results] == ["FAIL"]


@pytest.mark.asyncio
async def test_an_empty_file_is_refused_even_when_confirmed() -> None:
    result = await validate_upload(
        session=AsyncMock(), tenant_id="t1", document_id=uuid.uuid4(), data=b"",
        declared_mime="application/pdf", filename="empty.pdf", image_rules_advisory=True,
    )
    assert result.upload_status == UploadStatus.CORRUPT


# ── The blur score never refuses a page by itself (2026-12-11) ────────────────

_BLUR_POLICY = [{"rule_key": "di.quality.image_blur_score", "enabled": True, "parameters": {"min_variance": 80.0}}]
_BLUR_CATALOG = [{"rule_key": "di.quality.image_blur_score", "implementation_key": "di.quality.image_blur_score"}]


def _plain_page_png() -> bytes:
    """A large, sharp page that is mostly white paper with a few printed lines (a gate pass):
    its Laplacian variance is far below 80."""
    import io as _io

    from PIL import Image, ImageDraw

    page = Image.new("L", (3200, 2400), 235)
    draw = ImageDraw.Draw(page)
    for i in range(3):    # perfectly sharp printed lines; the score is about 50
        draw.text((300, 300 + i * 120), "GATEPASS  G.P. No: INV27A003700  Date: 09-11-2026", fill=20)
    buf = _io.BytesIO()
    page.save(buf, format="PNG")
    return buf.getvalue()


@pytest.mark.asyncio
async def test_a_sharp_page_with_little_print_is_read_and_its_blur_score_kept() -> None:
    """Live 1 Dec 2026: a delivery file's gate pass and 12 other readable pages were refused
    as blurred at scores of 12 to 75 against 80, and the delivery date was never read."""
    pytest.importorskip("cv2")
    result = await validate_upload(
        session=_make_session(quality_policy=_BLUR_POLICY, catalog_rows=_BLUR_CATALOG),
        tenant_id="t1", document_id=uuid.uuid4(), data=_plain_page_png(), declared_mime="image/png",
        filename="gate-pass.png",
    )
    [blur] = result.quality_results
    assert blur.outcome == "FAIL" and blur.measurement["laplacian_variance"] < 80
    assert result.upload_status == UploadStatus.FIT
    assert result.upload_issue_code is None


@pytest.mark.asyncio
async def test_size_still_refuses_a_page_when_the_blur_score_does_not() -> None:
    pytest.importorskip("PIL")
    result = await validate_upload(
        session=_make_session(quality_policy=_SIZE_POLICY, catalog_rows=_SIZE_CATALOG),
        tenant_id="t1", document_id=uuid.uuid4(), data=_small_png(), declared_mime="image/png", filename="p.png",
    )
    assert result.upload_status == UploadStatus.NOT_FIT


_CONTRAST_POLICY = [{"rule_key": "di.quality.image_contrast", "enabled": True,
                     "parameters": {"max_ink_level": 90.0, "min_stroke_contrast": 160.0}}]
_CONTRAST_CATALOG = [{"rule_key": "di.quality.image_contrast", "implementation_key": "di.quality.image_contrast"}]


def _faded_page_png() -> bytes:
    """A readable photocopy printed in grey ink: it fails the contrast rule."""
    import io as _io

    from PIL import Image, ImageDraw

    page = Image.new("L", (1600, 1200), 250)
    draw = ImageDraw.Draw(page)
    for i in range(12):
        draw.text((100, 100 + i * 80), "TAX INVOICE  Customer: RAKESH KUMAR DASH  VIN T6J57282", fill=140)
    buf = _io.BytesIO()
    page.save(buf, format="PNG")
    return buf.getvalue()


@pytest.mark.asyncio
async def test_a_faded_but_readable_page_is_read_and_its_contrast_kept() -> None:
    """Live to 11 Dec 2026: 756 pages that failed contrast were read as well as clean pages,
    while about 540 others were refused and never read."""
    pytest.importorskip("cv2")
    result = await validate_upload(
        session=_make_session(quality_policy=_CONTRAST_POLICY, catalog_rows=_CONTRAST_CATALOG),
        tenant_id="t1", document_id=uuid.uuid4(), data=_faded_page_png(), declared_mime="image/png",
        filename="invoice.png",
    )
    [contrast] = result.quality_results
    assert contrast.outcome == "FAIL"
    assert result.upload_status == UploadStatus.FIT
    assert result.upload_issue_code is None
