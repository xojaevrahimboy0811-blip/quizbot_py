import os
import re
import json
import logging
import base64
from io import BytesIO
from typing import Any, Dict, List, Optional, Tuple

import httpx
from pypdf import PdfReader, PdfWriter


GEMINI_API_KEY = (os.environ.get("GEMINI_API_KEY") or "").strip()
GEMINI_MODEL = (os.environ.get("GEMINI_MODEL") or "").strip()
AI_CHUNK_CHARS = int(os.environ.get("AI_CHUNK_CHARS", "12000"))
AI_TIMEOUT_SECONDS = float(os.environ.get("AI_TIMEOUT_SECONDS", "70"))

AI_PDF_PAGES_PER_BATCH = int(os.environ.get("AI_PDF_PAGES_PER_BATCH", "8"))
AI_MAX_SCAN_PAGES = int(os.environ.get("AI_MAX_SCAN_PAGES", "50"))

API_ROOT = "https://generativelanguage.googleapis.com/v1beta"

# Groq (OpenAI-compatible). Used FIRST for text parsing when GROQ_API_KEY is
# set; Gemini stays as the fallback and is still the only scanned-PDF reader.
GROQ_API_KEY = (os.environ.get("GROQ_API_KEY") or "").strip()
GROQ_MODEL = (os.environ.get("GROQ_MODEL") or "openai/gpt-oss-120b").strip()
GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"
# Groq's free tier has a small tokens-per-minute budget, so send smaller pieces.
GROQ_CHUNK_CHARS = int(os.environ.get("GROQ_CHUNK_CHARS", "6000"))

# These are tried only when GEMINI_MODEL is not explicitly configured.
# If both ever disappear, the module can discover another generateContent-capable
# Gemini model automatically from the API, so the bot file does not need editing.
DEFAULT_MODEL_CANDIDATES = [
    "gemini-2.5-flash",
    "gemini-2.0-flash",
]

QUESTION_START_RE = re.compile(
    r"(?m)^\s*(?:№\s*)?(\d{1,5})\s*(?:[\.\)\-:]|\s)\s*(.*?)\s*$"
)
WARNING_NUMBER_RE = re.compile(r"Question\s+(\d+)\s*:", re.IGNORECASE)


class AIParserError(RuntimeError):
    pass


def is_configured() -> bool:
    return bool(GEMINI_API_KEY or GROQ_API_KEY)


def _normalize_for_match(value: str) -> str:
    value = (value or "").replace("\u00a0", " ")
    value = value.replace("–", "-").replace("—", "-")
    value = re.sub(r"\s+", " ", value).strip().lower()
    return value


def _question_fingerprint(question: Dict[str, Any]) -> str:
    text = _normalize_for_match(question.get("question", ""))
    opts = "|".join(_normalize_for_match(x) for x in question.get("options", []))
    return f"{text}::{opts}"


def merge_questions(existing: List[dict], recovered: List[dict]) -> List[dict]:
    """Merge without overwriting deterministic-parser questions."""
    merged = list(existing)
    seen = {_question_fingerprint(q) for q in existing}
    for q in recovered:
        fp = _question_fingerprint(q)
        if fp and fp not in seen:
            merged.append(q)
            seen.add(fp)
    return merged


def _warning_numbers(warnings: List[str]) -> List[int]:
    nums: List[int] = []
    for warning in warnings:
        match = WARNING_NUMBER_RE.search(warning or "")
        if match:
            nums.append(int(match.group(1)))
    return nums


def _extract_numbered_blocks(text: str) -> List[Tuple[Optional[int], str]]:
    """
    Best-effort block extraction for unusual but still numbered tests.
    This is intentionally broader than the deterministic quiz parser.
    """
    lines = (text or "").replace("\r\n", "\n").replace("\r", "\n").split("\n")
    starts: List[Tuple[int, int]] = []

    for i, line in enumerate(lines):
        stripped = line.strip()
        # Match styles such as:
        # 1. ...
        # 1) ...
        # №1 ...
        # № 1. ...
        m = re.match(r"^\s*№\s*(\d{1,5})\s*[\.\)\-:]?\s*(.*)$", stripped, re.I)
        if not m:
            m = re.match(r"^\s*(\d{1,5})\s*[\.\)\-:]\s*(.*)$", stripped)
        if m:
            starts.append((i, int(m.group(1))))

    blocks: List[Tuple[Optional[int], str]] = []
    for pos, (start_i, number) in enumerate(starts):
        end_i = starts[pos + 1][0] if pos + 1 < len(starts) else len(lines)
        block = "\n".join(lines[start_i:end_i]).strip()
        if block:
            blocks.append((number, block))
    return blocks


def _select_recovery_text(
    text: str,
    warnings: List[str],
    existing_questions: List[dict],
) -> Tuple[str, str]:
    """
    Prefer sending only deterministic-parser problem blocks.
    Fall back to the complete extracted document only when block targeting
    is impossible or when the normal parser found nothing at all.
    """
    if not existing_questions:
        return text, "full_document"

    targets = set(_warning_numbers(warnings))
    if not targets:
        # There are no explicit unresolved blocks to target.
        return "", "nothing_to_recover"

    numbered = _extract_numbered_blocks(text)
    selected = [block for number, block in numbered if number in targets]

    if selected:
        return "\n\n".join(selected), "unresolved_blocks"

    # We know something was unresolved but could not isolate it safely.
    return text, "full_document_fallback"


def _split_text(text: str, max_chars: int = AI_CHUNK_CHARS) -> List[str]:
    text = (text or "").strip()
    if not text:
        return []

    # Split first around apparent question starts to reduce the chance of cutting
    # a question in half.
    blocks = _extract_numbered_blocks(text)
    if blocks:
        pieces = [block for _, block in blocks]
    else:
        # Paragraph fallback for very unusual structures.
        pieces = [p.strip() for p in re.split(r"\n{2,}", text) if p.strip()]

    chunks: List[str] = []
    current: List[str] = []
    current_len = 0

    def flush():
        nonlocal current, current_len
        if current:
            chunks.append("\n\n".join(current).strip())
            current = []
            current_len = 0

    for piece in pieces:
        if len(piece) > max_chars:
            flush()
            # Last-resort split for a huge single block.
            for start in range(0, len(piece), max_chars):
                part = piece[start:start + max_chars].strip()
                if part:
                    chunks.append(part)
            continue

        projected = current_len + len(piece) + (2 if current else 0)
        if current and projected > max_chars:
            flush()

        current.append(piece)
        current_len += len(piece) + (2 if len(current) > 1 else 0)

    flush()
    return chunks


def _extract_json_text(raw_text: str) -> str:
    value = (raw_text or "").strip()
    if value.startswith("```"):
        value = re.sub(r"^```(?:json)?\s*", "", value, flags=re.I)
        value = re.sub(r"\s*```$", "", value)
    first = value.find("{")
    last = value.rfind("}")
    if first >= 0 and last > first:
        return value[first:last + 1]
    return value


def _build_prompt(chunk: str) -> str:
    return f"""
You are a STRICT TEST-STRUCTURE EXTRACTOR.

TASK:
Extract multiple-choice test questions from the SOURCE below.

CRITICAL RULES:
1. NEVER solve a question using your own knowledge.
2. NEVER infer or invent a correct answer.
3. A correct answer is allowed ONLY when the SOURCE explicitly identifies it
   using a marker, answer line, answer key, highlight represented in extracted
   text, star/check/plus marker, or another explicit textual indication.
4. If the source does not explicitly prove the correct answer, use:
   "status": "unknown", "correct_label": null, "answer_evidence": null
5. If more than one answer is explicitly marked and it is not clearly a
   multi-select question, use:
   "status": "ambiguous", "correct_label": null
6. Preserve the question and option wording. Only normalize whitespace and
   remove numbering/option-label punctuation from visible text.
7. "answer_evidence" MUST be a SHORT, EXACT substring copied from SOURCE that
   proves the marked answer (examples: "Javob: B", "+B)", "Answer: C",
   "#Toshkent", "Toshkent ⟦fmt:hl⟧"). Do not paraphrase evidence.
8. Word formatting is shown at the END of a line as a token such as
   "⟦fmt:hl⟧" (hl = highlighted, col = coloured text, ul = underlined,
   b = bold; several may be listed, e.g. "⟦fmt:hl,b⟧"). Such a token marks
   the correct option ONLY if exactly one option of that question has it.
   If every option (or none) has it, it is not evidence. Remove the token
   from the option text you return.
9. Other explicit markers that may appear: "#" or "+" before the correct
   option, "(+)", "[+]", "√", "✓", "*" before or after it, "=" for correct
   and "~" for wrong (Moodle style), or Cyrillic labels А Б В Г
   (return them as A B C D).
10. Do not return explanatory prose outside JSON.

RETURN ONLY THIS JSON SHAPE:
{{
  "questions": [
    {{
      "source_number": 1,
      "question": "question text",
      "options": [
        {{"label": "A", "text": "option text"}},
        {{"label": "B", "text": "option text"}}
      ],
      "correct_label": "B",
      "answer_evidence": "Javob: B",
      "status": "ready"
    }}
  ]
}}

Allowed status values: "ready", "unknown", "ambiguous".

SOURCE:
---BEGIN SOURCE---
{chunk}
---END SOURCE---
""".strip()


async def _list_generate_models(client: httpx.AsyncClient) -> List[str]:
    if not GEMINI_API_KEY:
        return []

    try:
        response = await client.get(
            f"{API_ROOT}/models",
            params={"key": GEMINI_API_KEY},
        )
        response.raise_for_status()
        payload = response.json()
    except Exception:
        logging.exception("Gemini model discovery failed")
        return []

    candidates: List[str] = []
    for item in payload.get("models", []):
        methods = item.get("supportedGenerationMethods") or []
        name = (item.get("name") or "").replace("models/", "")
        lname = name.lower()

        if "generateContent" not in methods or not name:
            continue
        if any(bad in lname for bad in ("embedding", "image", "live", "tts")):
            continue
        candidates.append(name)

    # Prefer Flash-family text models.
    candidates.sort(key=lambda x: (0 if "flash" in x.lower() else 1, x))
    return candidates


async def _candidate_models(client: httpx.AsyncClient) -> List[str]:
    if GEMINI_MODEL:
        return [GEMINI_MODEL]

    result: List[str] = []
    for item in DEFAULT_MODEL_CANDIDATES:
        if item not in result:
            result.append(item)

    for item in await _list_generate_models(client):
        if item not in result:
            result.append(item)

    return result


async def _call_model(
    client: httpx.AsyncClient,
    model: str,
    chunk: str,
) -> Dict[str, Any]:
    url = f"{API_ROOT}/models/{model}:generateContent"
    payload = {
        "contents": [
            {
                "role": "user",
                "parts": [{"text": _build_prompt(chunk)}],
            }
        ],
        "generationConfig": {
            "temperature": 0,
            "responseMimeType": "application/json",
        },
    }

    response = await client.post(
        url,
        params={"key": GEMINI_API_KEY},
        json=payload,
    )

    # Let model selection retry on missing/retired model.
    if response.status_code in (400, 404):
        raise AIParserError(f"MODEL_UNAVAILABLE:{model}:{response.status_code}")

    if response.status_code == 429:
        raise AIParserError("AI_QUOTA")

    if response.status_code >= 500:
        raise AIParserError(f"AI_PROVIDER_{response.status_code}")

    response.raise_for_status()
    data = response.json()

    try:
        parts = data["candidates"][0]["content"]["parts"]
        text = "".join(part.get("text", "") for part in parts)
    except Exception as exc:
        raise AIParserError("AI_EMPTY_RESPONSE") from exc

    try:
        return json.loads(_extract_json_text(text))
    except Exception as exc:
        logging.warning("Gemini returned invalid JSON: %s", text[:1000])
        raise AIParserError("AI_INVALID_JSON") from exc


async def _call_groq(client: httpx.AsyncClient, chunk: str) -> Dict[str, Any]:
    """One extraction call to Groq's OpenAI-compatible chat endpoint."""
    import asyncio

    body: Dict[str, Any] = {
        "model": GROQ_MODEL,
        "messages": [{"role": "user", "content": _build_prompt(chunk)}],
        "temperature": 0,
        "response_format": {"type": "json_object"},
    }
    headers = {"Authorization": f"Bearer {GROQ_API_KEY}"}

    for attempt in range(3):
        response = await client.post(GROQ_URL, headers=headers, json=body)

        if response.status_code == 429:
            try:
                wait = float(response.headers.get("retry-after", "0"))
            except ValueError:
                wait = 0.0
            # Per-minute limit: worth a short wait. Daily limit: give up.
            if attempt < 2 and 0 < wait <= 20:
                await asyncio.sleep(wait + 0.5)
                continue
            raise AIParserError("AI_QUOTA")

        if response.status_code == 400 and "response_format" in body:
            # Some models reject JSON mode; retry with a plain request.
            body.pop("response_format", None)
            continue

        if response.status_code in (401, 403):
            raise AIParserError("AI_AUTH")
        if response.status_code == 404:
            raise AIParserError(f"MODEL_UNAVAILABLE:{GROQ_MODEL}:404")
        if response.status_code >= 500:
            raise AIParserError(f"AI_PROVIDER_{response.status_code}")
        if response.status_code >= 400:
            logging.warning("Groq error %s: %s", response.status_code, response.text[:500])
            raise AIParserError(f"AI_PROVIDER_{response.status_code}")

        data = response.json()
        try:
            text = data["choices"][0]["message"]["content"] or ""
        except Exception as exc:
            raise AIParserError("AI_EMPTY_RESPONSE") from exc
        try:
            return json.loads(_extract_json_text(text))
        except Exception as exc:
            logging.warning("Groq returned invalid JSON: %s", text[:1000])
            raise AIParserError("AI_INVALID_JSON") from exc

    raise AIParserError("AI_QUOTA")


def _fix_source_number(item: Dict[str, Any], blocks: List[Tuple[Optional[int], str]]) -> None:
    """
    Models sometimes return 1, 2, 3... instead of the real question number.
    Use the number of the source block that actually contains the question.
    """
    question = _normalize_for_match(
        re.sub(r"\s*⟦fmt:[a-z,]+⟧", "", str(item.get("question") or ""))
    )
    if not question or not blocks:
        return
    probe = question[:60]
    matches = [num for num, block in blocks if num is not None and probe in _normalize_for_match(block)]
    if len(matches) == 1:
        item["source_number"] = matches[0]


def _validate_item(item: Dict[str, Any], source_chunk: str) -> Tuple[Optional[dict], Optional[str]]:
    number = item.get("source_number")
    try:
        if number is not None:
            number = int(number)
    except Exception:
        number = None

    question = re.sub(r"\s*⟦fmt:[a-z,]+⟧", "", str(item.get("question") or "")).strip()
    raw_options = item.get("options") or []
    status = str(item.get("status") or "").strip().lower()
    correct_label = item.get("correct_label")
    evidence = item.get("answer_evidence")

    if not question:
        return None, f"AI: savol matni topilmadi{f' (№{number})' if number else ''}"

    if not isinstance(raw_options, list) or not (2 <= len(raw_options) <= 10):
        return None, f"AI: variantlar soni noto‘g‘ri{f' (№{number})' if number else ''}"

    labels: List[str] = []
    options: List[str] = []

    for opt in raw_options:
        if not isinstance(opt, dict):
            return None, f"AI: variant tuzilishi noto‘g‘ri{f' (№{number})' if number else ''}"

        label = str(opt.get("label") or "").strip().upper()
        label = {"А": "A", "Б": "B", "В": "C", "Г": "D", "Д": "E", "Е": "F"}.get(label, label)
        text = re.sub(r"\s*⟦fmt:[a-z,]+⟧", "", str(opt.get("text") or "")).strip()

        if not label or len(label) > 3 or not text:
            return None, f"AI: variant ma’lumoti yetarli emas{f' (№{number})' if number else ''}"
        if label in labels:
            return None, f"AI: variant harfi takrorlangan{f' (№{number})' if number else ''}"

        labels.append(label)
        options.append(text)

    if status != "ready":
        return None, (
            f"AI: to‘g‘ri javob aniqlanmadi"
            f"{f' (№{number})' if number else ''}"
        )

    correct_label = str(correct_label or "").strip().upper()
    correct_label = {"А": "A", "Б": "B", "В": "C", "Г": "D", "Д": "E", "Е": "F"}.get(correct_label, correct_label)
    if correct_label not in labels:
        return None, f"AI: to‘g‘ri javob varianti mos emas{f' (№{number})' if number else ''}"

    # Strong hallucination guard:
    # The model must quote exact source evidence for the answer.
    evidence = str(evidence or "").strip()
    if not evidence:
        return None, f"AI: javob dalili yo‘q{f' (№{number})' if number else ''}"

    if _normalize_for_match(evidence) not in _normalize_for_match(source_chunk):
        return None, f"AI: javob dalili manbada tasdiqlanmadi{f' (№{number})' if number else ''}"

    return {
        "number": number,
        "question": question,
        "options": options,
        "correct_index": labels.index(correct_label),
    }, None


async def recover_questions(
    text: str,
    existing_questions: Optional[List[dict]] = None,
    parser_warnings: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """
    Recover questions the deterministic parser could not safely use.

    Result:
      questions: validated recovered ready questions
      warnings: unresolved AI findings
      source_mode: unresolved_blocks/full_document/...
      model: Gemini model used
      batches: number of successful AI calls
      ai_called: whether a provider request was made
    """
    existing_questions = existing_questions or []
    parser_warnings = parser_warnings or []

    if not (GEMINI_API_KEY or GROQ_API_KEY):
        raise AIParserError("AI_NOT_CONFIGURED")

    recovery_text, source_mode = _select_recovery_text(
        text,
        parser_warnings,
        existing_questions,
    )
    if not recovery_text.strip():
        return {
            "questions": [],
            "warnings": [],
            "source_mode": source_mode,
            "model": None,
            "batches": 0,
            "ai_called": False,
        }

    chunks = _split_text(recovery_text)
    if not chunks:
        return {
            "questions": [],
            "warnings": ["AI: tahlil qilinadigan matn topilmadi"],
            "source_mode": source_mode,
            "model": None,
            "batches": 0,
            "ai_called": False,
        }

    if GROQ_API_KEY:
        chunks = [
            part
            for chunk in chunks
            for part in (_split_text(chunk, GROQ_CHUNK_CHARS) or [chunk])
        ]

    timeout = httpx.Timeout(AI_TIMEOUT_SECONDS)
    recovered: List[dict] = []
    unresolved: List[str] = []
    model_used: Optional[str] = None
    successful_batches = 0
    ai_called = False
    last_failure: Optional[AIParserError] = None
    groq_disabled = not GROQ_API_KEY

    async with httpx.AsyncClient(timeout=timeout) as client:
        gemini_models: Optional[List[str]] = None
        active_model: Optional[str] = None

        async def gemini_chunk(chunk: str) -> Tuple[Dict[str, Any], str]:
            nonlocal gemini_models, active_model, ai_called
            if not GEMINI_API_KEY:
                raise AIParserError("AI_NOT_CONFIGURED")
            if gemini_models is None:
                gemini_models = await _candidate_models(client)
            if not gemini_models:
                raise AIParserError("AI_MODEL_NOT_FOUND")

            last_error: Optional[Exception] = None
            # Once one model succeeds, keep using it for later chunks.
            try_models = [active_model] if active_model else list(gemini_models)
            discovered = False

            while True:
                for model in [m for m in try_models if m]:
                    try:
                        ai_called = True
                        payload = await _call_model(client, model, chunk)
                        active_model = model
                        return payload, model
                    except AIParserError as exc:
                        last_error = exc
                        if str(exc).startswith("MODEL_UNAVAILABLE:"):
                            continue
                        raise
                # Every known model is retired: look up current ones once.
                if discovered or active_model:
                    break
                discovered = True
                try_models = [
                    m for m in await _list_generate_models(client)
                    if m not in gemini_models
                ]
                if not try_models:
                    break

            if isinstance(last_error, AIParserError):
                raise last_error
            raise AIParserError("AI_MODEL_NOT_FOUND")

        for chunk_index, chunk in enumerate(chunks, start=1):
            payload: Optional[Dict[str, Any]] = None
            errors: List[str] = []

            if not groq_disabled:
                try:
                    ai_called = True
                    payload = await _call_groq(client, chunk)
                    model_used = f"groq:{GROQ_MODEL}"
                except AIParserError as exc:
                    errors.append(f"groq={exc}")
                    last_failure = exc
                    # A missing/retired model or a bad key will not fix itself
                    # during this upload; stop asking Groq.
                    if str(exc).startswith(("MODEL_UNAVAILABLE", "AI_AUTH", "AI_QUOTA")):
                        groq_disabled = True
                    logging.warning("Groq chunk %s failed: %s", chunk_index, exc)

            if payload is None and GEMINI_API_KEY:
                try:
                    payload, gem_model = await gemini_chunk(chunk)
                    model_used = model_used or f"gemini:{gem_model}"
                    if model_used.startswith("groq") and gem_model not in model_used:
                        model_used += f" + gemini:{gem_model}"
                except AIParserError as exc:
                    errors.append(f"gemini={exc}")
                    last_failure = exc
                    logging.warning("Gemini chunk %s failed: %s", chunk_index, exc)

            if payload is None:
                # Keep going: one failed piece must not throw away the others.
                unresolved.append(
                    f"AI: {chunk_index}-bo‘lak o‘qilmadi ({'; '.join(errors) or 'AI mavjud emas'})"
                )
                continue

            successful_batches += 1
            raw_questions = payload.get("questions")
            if not isinstance(raw_questions, list):
                unresolved.append(f"AI: {chunk_index}-bo‘lakdan savol ro‘yxati olinmadi")
                continue

            chunk_blocks = _extract_numbered_blocks(chunk)
            for item in raw_questions:
                if not isinstance(item, dict):
                    unresolved.append("AI: noto‘g‘ri savol tuzilishi")
                    continue
                _fix_source_number(item, chunk_blocks)
                ready, warning = _validate_item(item, chunk)
                if ready:
                    recovered.append(ready)
                elif warning:
                    unresolved.append(warning)

    if successful_batches == 0 and last_failure is not None:
        # Nothing worked: let the bot show the quota/config message.
        raise last_failure

    # Remove duplicates created by chunk overlap or repeated source numbering.
    unique: List[dict] = []
    seen = set()
    for item in recovered:
        fp = _question_fingerprint(item)
        if fp not in seen:
            unique.append(item)
            seen.add(fp)

    return {
        "questions": unique,
        "warnings": unresolved,
        "source_mode": source_mode,
        "model": model_used,
        "batches": successful_batches,
        "ai_called": ai_called,
    }

# ---------------------------------------------------------------------------
# Scanned / image-only PDF recovery (PRO)
# ---------------------------------------------------------------------------
def _scan_prompt() -> str:
    return """
You are a STRICT OCR + TEST-STRUCTURE EXTRACTOR for a scanned PDF.

TASK:
Read the visible PDF pages, transcribe the relevant test text, and extract
multiple-choice questions.

CRITICAL RULES:
1. NEVER solve a test question using your own knowledge.
2. NEVER infer or invent a correct answer.
3. A correct answer is allowed ONLY when the visible source explicitly marks it
   using an answer line/key, highlight/check/star/plus, bold/underline that is
   clearly used as the answer marker, or another explicit visual indication.
4. If the correct answer is not visibly proven, status MUST be "unknown" and
   correct_label/answer_evidence MUST be null.
5. If more than one answer is marked and the question is not clearly multi-select,
   status MUST be "ambiguous".
6. Preserve wording. Only normalize whitespace and remove numbering punctuation.
7. answer_evidence MUST be a SHORT exact substring that also appears verbatim in
   your own transcribed_text. Never paraphrase it.
8. Do not output prose outside JSON.

RETURN ONLY:
{
  "transcribed_text": "the visible test text from these pages",
  "questions": [
    {
      "source_number": 1,
      "question": "question text",
      "options": [
        {"label": "A", "text": "option"},
        {"label": "B", "text": "option"}
      ],
      "correct_label": "B",
      "answer_evidence": "Javob: B",
      "status": "ready"
    }
  ]
}

Allowed status: ready, unknown, ambiguous.
""".strip()


def _split_pdf_batches(data: bytes) -> List[bytes]:
    try:
        reader = PdfReader(BytesIO(data))
    except Exception as exc:
        raise AIParserError("AI_PDF_INVALID") from exc

    page_count = len(reader.pages)
    if page_count <= 0:
        raise AIParserError("AI_PDF_EMPTY")
    if page_count > AI_MAX_SCAN_PAGES:
        raise AIParserError(f"AI_SCAN_PAGE_LIMIT:{page_count}:{AI_MAX_SCAN_PAGES}")

    batch_size = max(1, AI_PDF_PAGES_PER_BATCH)
    batches: List[bytes] = []
    for start in range(0, page_count, batch_size):
        writer = PdfWriter()
        for page in reader.pages[start:start + batch_size]:
            writer.add_page(page)
        buf = BytesIO()
        writer.write(buf)
        batches.append(buf.getvalue())
    return batches


async def _call_pdf_model(
    client: httpx.AsyncClient,
    model: str,
    pdf_bytes: bytes,
) -> Dict[str, Any]:
    url = f"{API_ROOT}/models/{model}:generateContent"
    payload = {
        "contents": [
            {
                "role": "user",
                "parts": [
                    {"text": _scan_prompt()},
                    {
                        "inline_data": {
                            "mime_type": "application/pdf",
                            "data": base64.b64encode(pdf_bytes).decode("ascii"),
                        }
                    },
                ],
            }
        ],
        "generationConfig": {
            "temperature": 0,
            "responseMimeType": "application/json",
        },
    }

    response = await client.post(url, params={"key": GEMINI_API_KEY}, json=payload)
    if response.status_code in (400, 404):
        raise AIParserError(f"MODEL_UNAVAILABLE:{model}:{response.status_code}")
    if response.status_code == 429:
        raise AIParserError("AI_QUOTA")
    if response.status_code >= 500:
        raise AIParserError(f"AI_PROVIDER_{response.status_code}")
    response.raise_for_status()
    data = response.json()

    try:
        parts = data["candidates"][0]["content"]["parts"]
        text = "".join(part.get("text", "") for part in parts)
        return json.loads(_extract_json_text(text))
    except Exception as exc:
        raise AIParserError("AI_INVALID_JSON") from exc


async def recover_scanned_pdf(data: bytes) -> Dict[str, Any]:
    """
    Recover questions from an image-only/scanned PDF with Gemini multimodal input.

    Safety model:
      PDF image -> Gemini transcription + structured extraction -> code verifies
      answer_evidence exists verbatim in Gemini's transcription. Questions with
      no explicit evidence remain unresolved; the model is never asked to solve.
    """
    if not GEMINI_API_KEY:
        raise AIParserError("AI_NOT_CONFIGURED")

    batches = _split_pdf_batches(data)
    timeout = httpx.Timeout(max(AI_TIMEOUT_SECONDS, 90.0))
    recovered: List[dict] = []
    unresolved: List[str] = []
    transcriptions: List[str] = []
    model_used: Optional[str] = None
    successful_batches = 0

    async with httpx.AsyncClient(timeout=timeout) as client:
        models = await _candidate_models(client)
        if not models:
            raise AIParserError("AI_MODEL_NOT_FOUND")

        active_model: Optional[str] = None
        for batch_index, pdf_batch in enumerate(batches, start=1):
            payload: Optional[Dict[str, Any]] = None
            last_error: Optional[Exception] = None
            try_models = [active_model] if active_model else models

            for model in [m for m in try_models if m]:
                try:
                    payload = await _call_pdf_model(client, model, pdf_batch)
                    active_model = model
                    model_used = model
                    break
                except AIParserError as exc:
                    last_error = exc
                    if str(exc).startswith("MODEL_UNAVAILABLE:"):
                        continue
                    raise

            if payload is None:
                discovered = await _list_generate_models(client)
                for model in discovered:
                    if model in models:
                        continue
                    try:
                        payload = await _call_pdf_model(client, model, pdf_batch)
                        active_model = model
                        model_used = model
                        break
                    except AIParserError as exc:
                        last_error = exc
                        if str(exc).startswith("MODEL_UNAVAILABLE:"):
                            continue
                        raise

            if payload is None:
                if last_error:
                    raise last_error
                raise AIParserError("AI_MODEL_NOT_FOUND")

            successful_batches += 1
            transcript = str(payload.get("transcribed_text") or "").strip()
            transcriptions.append(transcript)
            raw_questions = payload.get("questions")
            if not isinstance(raw_questions, list):
                unresolved.append(f"AI scan: {batch_index}-bo‘lakdan savollar olinmadi")
                continue

            for item in raw_questions:
                if not isinstance(item, dict):
                    unresolved.append("AI scan: noto‘g‘ri savol tuzilishi")
                    continue
                ready, warning = _validate_item(item, transcript)
                if ready:
                    recovered.append(ready)
                elif warning:
                    unresolved.append(warning)

    unique: List[dict] = []
    seen = set()
    for item in recovered:
        fp = _question_fingerprint(item)
        if fp and fp not in seen:
            unique.append(item)
            seen.add(fp)

    return {
        "questions": unique,
        "warnings": unresolved,
        "transcribed_text": "\n\n".join(x for x in transcriptions if x),
        "model": model_used,
        "batches": successful_batches,
        "ai_called": bool(successful_batches),
        "source_mode": "scanned_pdf",
    }
