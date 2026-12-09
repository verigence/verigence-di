"""Read-only test: does a page read the same when its photo is sent smaller? (6 Dec 2026)

Product owner, hosting cost: "go" on an accuracy test before any change to what is sent to
the reading model. Stored pages are almost always one phone photo inside a PDF (long edge
about 3,300 px). This sends the same stored documents again:

  classification  A  as today (the PDF page)
                  B  the same PDF with the photo capped at 768 px
                  C  the photo as a 768 px JPEG image (what an image upload already gets)
  reading         A  as today
                  B  the same PDF with the photo capped at 2048 px
                  C  the same PDF with the photo capped at 1536 px

and compares each answer with what is stored for that document. "A again" is the yardstick:
the model does not answer identically twice, so B and C are judged against A's agreement.

Nothing is written: not to the database, not to storage. The log holds counts, document type
keys and field keys only: no file names, no values read from a document.
"""
from __future__ import annotations

import asyncio
import hashlib
import io
import logging
import os
import re
import statistics
from collections import Counter, defaultdict
from typing import Any

import psycopg
import structlog
from PIL import Image
from psycopg.rows import dict_row
from pypdf import PdfReader, PdfWriter

# The service's own log lines are not wanted in a public workflow log: nothing below
# CRITICAL is printed, from structlog or from the standard library.
structlog.configure(wrapper_class=structlog.make_filtering_bound_logger(logging.CRITICAL))
logging.disable(logging.ERROR)

# 9 Dec 2026, second question (hosting cost): each field is answered with its value, a
# confidence, a page number and a location box, and the answer is 63% of what a reading
# costs. PROMPT_TEST=1 reads the same documents as today, without the box, and without
# box and page number, to measure the size of the answer and whether the values change.
import contextvars  # noqa: E402

from verigence.di.document_ai import gemini_adapter as _adapter_module  # noqa: E402
from verigence.di.document_ai.adapter import ExtractionField  # noqa: E402
from verigence.di.document_ai.gemini_adapter import GeminiDocumentAIAdapter  # noqa: E402
from verigence.di.document_ai.gemini_cost import AI_USAGE_SINK  # noqa: E402
from verigence.di.document_ai.v2_classifier import classify_document_v2  # noqa: E402
from verigence.di.settings import get_settings  # noqa: E402
from verigence.di.storage.adapter import get_storage_adapter  # noqa: E402

PROMPT_VARIANT: contextvars.ContextVar[str] = contextvars.ContextVar("prompt_variant", default="")
_BOX = ', "box_2d": <[ymin,xmin,ymax,xmax] normalized 0..1000>'
_PAGE = ', "pageNo": <1-based integer>'
_built_as_today = _adapter_module._build_prompt


def prompt_without(text: str, variant: str) -> str:
    """The reading prompt with the location box (and, for "no box, no page", the page number)
    taken out of every field and of the rules about them."""
    if variant not in ("no box", "no box, no page"):
        return text
    text = text.replace(_BOX, "")
    drop = ("box_2d", "bounding box")
    if variant == "no box, no page":
        text = text.replace(_PAGE, "")
        drop += ("pageNo",)
    kept = [line for line in text.split("\n") if not any(word in line for word in drop)]
    kept.append("Do not return a bounding box for any field." if variant == "no box"
                else "Do not return a page number or a bounding box for any field.")
    return "\n".join(kept)


def _build_prompt_for_test(schema, db_fields):
    return prompt_without(_built_as_today(schema, db_fields), PROMPT_VARIANT.get())


_adapter_module._build_prompt = _build_prompt_for_test

DAYS = int(os.environ.get("SAMPLE_DAYS", "4"))
N_CLASSIFY = int(os.environ.get("N_CLASSIFY", "200"))
N_READ = int(os.environ.get("N_READ", "150"))
PARALLEL = int(os.environ.get("PARALLEL", "6"))


# ── the page, smaller ────────────────────────────────────────────────────────

def photo_capped(pdf: bytes, edge: int, quality: int) -> tuple[bytes, int, int]:
    """The same PDF with each one-photo page's photo capped at ``edge`` px on its long side.
    Returns (bytes, pages changed, pages). A page that is not exactly one picture is left alone."""
    reader = PdfReader(io.BytesIO(pdf))
    writer = PdfWriter(clone_from=reader)
    changed = 0
    for page in writer.pages:
        images = list(page.images)
        if len(images) != 1:
            continue
        picture = images[0].image
        if picture is None or max(picture.size) <= edge:
            continue
        smaller = picture.convert("RGB")
        smaller.thumbnail((edge, edge), Image.LANCZOS)
        images[0].replace(smaller, quality=quality)
        changed += 1
    if not changed:
        return pdf, 0, len(reader.pages)
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue(), changed, len(reader.pages)


def first_page_photo(pdf: bytes) -> bytes | None:
    """The first page's one photo, turned the way the page shows it, as a JPEG; None when the
    page is not exactly one picture."""
    page = PdfReader(io.BytesIO(pdf)).pages[0]
    images = list(page.images)
    if len(images) != 1 or images[0].image is None:
        return None
    picture = images[0].image.convert("RGB")
    turn = int(page.get("/Rotate") or 0) % 360
    if turn:
        picture = picture.rotate(-turn, expand=True)
    out = io.BytesIO()
    picture.save(out, format="JPEG", quality=92)
    return out.getvalue()


# ── what is stored ───────────────────────────────────────────────────────────

def read_only(conn):
    conn.execute("SET TRANSACTION READ ONLY")


def classification_sample(conn) -> list[dict[str, Any]]:
    with conn.transaction():
        read_only(conn)
        rows = conn.execute(
            """
            SELECT u.tenant_id, u.document_id, u.logical_object_key, u.candidate_document_type_keys,
                   u.classified_document_type_key AS stored_key,
                   (SELECT classification_acceptance_score FROM docintel.tenant_settings s
                     WHERE s.tenant_id = u.tenant_id) AS threshold
            FROM docintel.document_capture_v2_uploads u
            JOIN docintel.document_capture_v2_classification_jobs j
              ON j.tenant_id = u.tenant_id AND j.document_id = u.document_id
            JOIN docintel.documents d ON d.tenant_id = u.tenant_id AND d.document_id = u.document_id
            WHERE j.created_at_utc > now() - make_interval(days => %s)
              AND j.job_status = 'COMPLETED' AND j.usage_metrics ? 'service_tier'
              AND u.classified_document_type_key IS NOT NULL
              AND coalesce(d.detected_mime_type, d.declared_mime_type) = 'application/pdf'
            ORDER BY random() LIMIT %s
            """,
            (DAYS, N_CLASSIFY),
        ).fetchall()
        for row in rows:
            keys = [str(k) for k in row["candidate_document_type_keys"]]
            row["candidates"] = conn.execute(
                """
                SELECT dt.document_type_key, dt.display_name, dt.description
                FROM docintel.document_types dt
                JOIN docintel.tenant_document_types tdt
                  ON tdt.document_type_id = dt.document_type_id AND tdt.tenant_id = %s AND tdt.is_active = true
                WHERE dt.document_type_key = ANY(%s) AND dt.status IN ('ACTIVE', 'DRAFT')
                ORDER BY array_position(%s, dt.document_type_key)
                """,
                (row["tenant_id"], keys, keys),
            ).fetchall()
    return [r for r in rows if r["candidates"]]


def reading_sample(conn) -> list[dict[str, Any]]:
    with conn.transaction():
        read_only(conn)
        rows = conn.execute(
            """
            SELECT d.tenant_id, d.document_id, d.document_type_id, dt.document_type_key,
                   r.processing_run_id, r.extraction_profile_id,
                   (SELECT a.logical_object_key FROM docintel.document_artifacts a
                     WHERE a.tenant_id = d.tenant_id AND a.document_id = d.document_id
                       AND a.artifact_type = 'ORIGINAL' ORDER BY a.created_at_utc LIMIT 1) AS logical_object_key,
                   coalesce((SELECT t.physical_form_type FROM docintel.tenant_document_types t
                              WHERE t.tenant_id = d.tenant_id AND t.document_type_id = d.document_type_id),
                            'PRINTABLE') AS physical_form_type
            FROM docintel.documents d
            JOIN docintel.processing_runs r
              ON r.tenant_id = d.tenant_id AND r.processing_run_id = d.current_processing_run_id
            JOIN docintel.document_types dt ON dt.document_type_id = d.document_type_id
            WHERE d.registered_at_utc > now() - make_interval(days => %s)
              AND d.processing_status = 'PROCESSED' AND r.run_status = 'COMPLETED'
              AND r.extraction_profile_id IS NOT NULL
              AND coalesce(d.detected_mime_type, d.declared_mime_type) = 'application/pdf'
            ORDER BY random() LIMIT %s
            """,
            (DAYS, N_READ),
        ).fetchall()
        for row in rows:
            row["profile_fields"] = conn.execute(
                """
                SELECT epf.profile_field_id, epf.aliases, epf.extraction_instruction, epf.extraction_key,
                       cf.field_key AS canonical_field_key
                FROM docintel.extraction_profile_fields epf
                JOIN docintel.canonical_fields cf ON cf.canonical_field_id = epf.canonical_field_id
                WHERE epf.profile_id = %s AND epf.enabled = true
                ORDER BY epf.display_sequence, cf.field_key, epf.fact_role_override
                """,
                (row["extraction_profile_id"],),
            ).fetchall()
            row["stored"] = {
                str(f["profile_field_id"]): (str(f["found_status"]), f["raw_value_text"])
                for f in conn.execute(
                    "SELECT profile_field_id, found_status, raw_value_text FROM docintel.extracted_facts "
                    "WHERE tenant_id = %s AND processing_run_id = %s",
                    (row["tenant_id"], row["processing_run_id"]),
                ).fetchall()
            }
    return [r for r in rows if r["logical_object_key"] and r["profile_fields"] and r["stored"]]


def provider_key(field: dict[str, Any]) -> str:
    key = field.get("extraction_key")
    return key.strip() if isinstance(key, str) and key.strip() else str(field["canonical_field_key"])


# ── calls ────────────────────────────────────────────────────────────────────

async def stored_bytes(storage, key: str) -> bytes:
    return b"".join([chunk async for chunk in storage.get_stream(key)])


async def one_call(coro_factory) -> tuple[Any, list[dict[str, Any]], str | None]:
    """Run one provider call in its own context; returns (answer, its priced calls, error kind)."""
    calls: list[dict[str, Any]] = []

    async def run():
        AI_USAGE_SINK.set(calls)
        return await coro_factory()

    last = None
    for attempt in range(3):
        try:
            return await asyncio.create_task(run()), calls, None
        except Exception as exc:  # noqa: BLE001 - counted by kind, never printed with its text
            last = type(exc).__name__ + ":" + str(getattr(exc, "technical_code", getattr(exc, "status_code", "")))
            if not getattr(exc, "retryable", False):
                break
            await asyncio.sleep(5 * (attempt + 1))
    return None, calls, last


def loose(value: str | None) -> str:
    return re.sub(r"[^0-9a-z]", "", (value or "").casefold())


def strict(value: str | None) -> str:
    return " ".join((value or "").casefold().split())


class Tally:
    def __init__(self) -> None:
        self.n: Counter = Counter()
        self.detail: dict[str, Counter] = defaultdict(Counter)
        self.cost: dict[str, list[float]] = defaultdict(list)
        self.tokens: dict[str, list[int]] = defaultdict(list)
        self.bytes: Counter = Counter()
        self.answer: dict[str, list[int]] = {}

    def priced(self, variant: str, calls: list[dict[str, Any]]) -> None:
        for call in calls:
            if call.get("cost_usd") is not None:
                self.cost[variant].append(float(call["cost_usd"]))
            if call.get("prompt_tokens") is not None:
                self.tokens[variant].append(int(call["prompt_tokens"]))
            if call.get("billed_output_tokens") is not None:
                self.answer.setdefault(variant, []).append(int(call["billed_output_tokens"]))


async def classification(rows: list[dict[str, Any]], storage, gate: asyncio.Semaphore) -> None:
    tally = Tally()

    async def one(row: dict[str, Any]) -> None:
        async with gate:
            try:
                original = await stored_bytes(storage, str(row["logical_object_key"]))
                small_pdf, changed, _ = photo_capped(original, 768, 82)
                photo = first_page_photo(original)
            except Exception as exc:  # noqa: BLE001
                tally.n[f"could not be prepared ({type(exc).__name__})"] += 1
                return
            candidates = [(str(c["document_type_key"]), str(c["display_name"])) for c in row["candidates"]]
            definitions = {str(c["document_type_key"]): c.get("description") for c in row["candidates"]}
            variants: dict[str, tuple[bytes, str] | None] = {}
            if os.environ.get("CLASSIFY_AS_TODAY", "1") == "1":
                variants["A as today"] = (original, "application/pdf")
                variants["B pdf, photo 768px"] = (small_pdf, "application/pdf") if changed else None
                variants["C photo as 768px image"] = (photo, "image/jpeg") if photo else None
            for edge in [int(e) for e in os.environ.get("CLASSIFY_EDGES", "").split(",") if e.strip()]:
                try:
                    capped, capped_changed, _ = photo_capped(original, edge, 85)
                except Exception:  # noqa: BLE001
                    capped, capped_changed = original, 0
                variants[f"pdf, photo {edge}px"] = (capped, "application/pdf") if capped_changed else None
                tally.bytes[f"pdf, photo {edge}px (same documents as today)"] += len(original) if capped_changed else 0
            tally.n["documents"] += 1
            threshold = float(row["threshold"] or 0)
            answers: dict[str, str | None] = {}
            for variant, payload in variants.items():
                if payload is None:
                    tally.n[f"{variant}: not applicable (not one photo, or already small)"] += 1
                    continue
                data, mime = payload
                tally.bytes[variant] += len(data)
                result, calls, error = await one_call(lambda d=data, m=mime: classify_document_v2(
                    document_bytes=d, mime_type=m, candidates=candidates, definitions=definitions))
                tally.priced(variant, calls)
                if result is None:
                    tally.n[f"{variant}: call failed"] += 1
                    tally.detail[f"{variant}: failures"][str(error)] += 1
                    continue
                key = result.document_type_key if float(result.confidence or 0) >= threshold else None
                answers[variant] = key
                tally.n[f"{variant}: answered"] += 1
                if key == row["stored_key"]:
                    tally.n[f"{variant}: same type as stored"] += 1
                else:
                    tally.detail[f"{variant}: differs from stored (stored -> now)"][
                        f"{row['stored_key']} -> {key}"] += 1
            for variant in ("B pdf, photo 768px", "C photo as 768px image"):
                if variant in answers and "A as today" in answers:
                    tally.n[f"{variant}: compared with A now"] += 1
                    if answers[variant] == answers["A as today"]:
                        tally.n[f"{variant}: same as A now"] += 1

    await asyncio.gather(*(one(r) for r in rows))
    report("CLASSIFICATION", tally)


async def reading(rows: list[dict[str, Any]], storage, gate: asyncio.Semaphore) -> None:
    tally = Tally()
    adapter = GeminiDocumentAIAdapter(get_settings().docai_gemini_api_key)

    async def one(row: dict[str, Any]) -> None:
        async with gate:
            try:
                original = await stored_bytes(storage, str(row["logical_object_key"]))
                at_2048, changed_2048, pages = photo_capped(original, 2048, 85)
                at_1536, changed_1536, _ = photo_capped(original, 1536, 85)
            except Exception as exc:  # noqa: BLE001
                tally.n[f"could not be prepared ({type(exc).__name__})"] += 1
                return
            fields = [ExtractionField(field_key=provider_key(f), aliases=f.get("aliases") or [],
                                      instruction=f.get("extraction_instruction")) for f in row["profile_fields"]]
            by_key: dict[str, list[str]] = defaultdict(list)
            for f in row["profile_fields"]:
                by_key[provider_key(f)].append(str(f["profile_field_id"]))
            variants: dict[str, bytes | None] = {
                "A as today": original,
                "B photo 2048px": at_2048 if changed_2048 else None,
                "C photo 1536px": at_1536 if changed_1536 else None,
            }
            prompts = {name: "" for name in variants}
            if os.environ.get("PROMPT_TEST") == "1":
                variants = {"A as today": original, "B no box": original, "C no box, no page": original}
                prompts = {"A as today": "", "B no box": "no box", "C no box, no page": "no box, no page"}
            tally.n["documents"] += 1
            tally.n["documents of one page" if pages == 1 else "documents of several pages"] += 1
            for variant, data in variants.items():
                if data is None:
                    tally.n[f"{variant}: not applicable (already within the cap, or not one photo a page)"] += 1
                    continue
                tally.bytes[variant] += len(data)
                tally.bytes[f"{variant} (same documents as today)"] += len(original)
                async def read(d: bytes = data, asked: str = prompts[variant]):
                    PROMPT_VARIANT.set(asked)  # this call's own context: one_call runs it as a task
                    return await adapter.extract(
                        artifact_bytes=d, mime_type="application/pdf", fields=fields,
                        physical_form_type=str(row["physical_form_type"]),
                        document_type_key=str(row["document_type_key"]))

                result, calls, error = await one_call(read)
                tally.priced(variant, calls)
                if result is None:
                    tally.n[f"{variant}: call failed"] += 1
                    tally.detail[f"{variant}: failures"][str(error)] += 1
                    continue
                tally.n[f"{variant}: documents answered"] += 1
                if os.environ.get("PROMPT_TEST") == "1":
                    tally.n[f"{variant}: fields that came with a box"] += sum(
                        1 for a in result.results if a.evidence_region is not None)
                    tally.n[f"{variant}: fields that came with a page number"] += sum(
                        1 for a in result.results if a.page_no is not None)
                all_same = True
                for answer in result.results:
                    ids = by_key.get(str(answer.field_key)) or []
                    if len(ids) != 1 or ids[0] not in row["stored"]:
                        continue
                    stored_status, stored_value = row["stored"][ids[0]]
                    now_status = getattr(answer.found_status, "value", str(answer.found_status))
                    stored_has = bool(loose(stored_value))
                    now_has = bool(loose(answer.raw_value))
                    tally.n[f"{variant}: fields compared"] += 1
                    if not stored_has and not now_has:
                        tally.n[f"{variant}: fields the same"] += 1
                        tally.n[f"{variant}: fields the same (both empty)"] += 1
                    elif strict(stored_value) == strict(answer.raw_value):
                        tally.n[f"{variant}: fields the same"] += 1
                    elif loose(stored_value) == loose(answer.raw_value):
                        tally.n[f"{variant}: fields the same"] += 1
                        tally.n[f"{variant}: fields the same but for spacing or punctuation"] += 1
                    else:
                        all_same = False
                        kind = ("value lost" if stored_has and not now_has else
                                "value gained" if now_has and not stored_has else "value differs")
                        tally.n[f"{variant}: fields - {kind}"] += 1
                        tally.detail[f"{variant}: fields that differ, by field"][
                            f"{row['document_type_key']}.{answer.field_key} ({kind})"] += 1
                    del stored_status, now_status
                if all_same:
                    tally.n[f"{variant}: documents with every field the same"] += 1

    await asyncio.gather(*(one(r) for r in rows))
    report("READING", tally)


def report(title: str, tally: Tally) -> None:
    print(f"\n===== {title}")
    for key in sorted(tally.n):
        print(f"{tally.n[key]:>7}  {key}")
    print("-- bytes sent (before base64)")
    for key in sorted(tally.bytes):
        print(f"{tally.bytes[key] / 1e6:>9.1f} MB  {key}")
    print("-- what the model charged, per answered call")
    for variant in sorted(tally.cost):
        costs, tokens = tally.cost[variant], tally.tokens.get(variant) or [0]
        answer = tally.answer.get(variant) or [0]
        print(f"   {variant}: calls={len(costs)} mean_usd={statistics.mean(costs):.6f} "
              f"total_usd={sum(costs):.2f} mean_input_tokens={statistics.mean(tokens):.0f} "
              f"mean_answer_tokens={statistics.mean(answer):.0f}")
    for name in sorted(tally.detail):
        print(f"-- {name}")
        for key, count in tally.detail[name].most_common(25):
            print(f"{count:>7}  {key}")


async def main() -> None:
    url = os.environ["SAMPLE_DATABASE_URL"].replace("postgresql+psycopg://", "postgresql://")
    with psycopg.connect(url, row_factory=dict_row, autocommit=True) as conn:
        to_classify = classification_sample(conn)
        to_read = reading_sample(conn)
    print(f"sample: {len(to_classify)} documents to classify, {len(to_read)} to read, stored in the last {DAYS} days")
    print("sample id (so two runs can be told apart):",
          hashlib.sha256("".join(sorted(str(r["document_id"]) for r in to_read)).encode()).hexdigest()[:12])
    storage = get_storage_adapter()
    gate = asyncio.Semaphore(PARALLEL)
    if to_classify:
        await classification(to_classify, storage, gate)
    if to_read:
        await reading(to_read, storage, gate)


if __name__ == "__main__":
    asyncio.run(main())
