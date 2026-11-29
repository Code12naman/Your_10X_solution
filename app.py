import os, re, time, hmac, hashlib, secrets, sqlite3, math
from io import BytesIO
from pathlib import Path
from typing import Optional
from zipfile import BadZipFile
from difflib import SequenceMatcher
from fastapi import FastAPI, Depends, HTTPException, UploadFile, File, Header
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from docx import Document as WordDocument
from docx.opc.exceptions import PackageNotFoundError
from pypdf import PdfReader
from pypdf.errors import PdfReadError

DB_PATH = os.getenv("DB_PATH", "knowledge_assistant.db")
BASE_DIR = Path(__file__).resolve().parent
TOKEN_SECRET = os.getenv("TOKEN_SECRET") or secrets.token_hex(32)
MAX_FILE_BYTES = 1_000_000
RATE_LIMIT = 30  # requests per user per minute

app = FastAPI(title="Your 10x Solution - AI Knowledge Assistant API",
              description="A small SIP-aligned document Q&A and summarization API.",
              version="1.0.0")
app.mount("/static", StaticFiles(directory=BASE_DIR / "static"), name="static")
request_times = {}

def db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn

def init_db():
    with db() as c:
        c.executescript("""
        CREATE TABLE IF NOT EXISTS users(
          id INTEGER PRIMARY KEY AUTOINCREMENT, email TEXT UNIQUE NOT NULL,
          salt TEXT NOT NULL, password_hash TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS documents(
          id INTEGER PRIMARY KEY AUTOINCREMENT, owner_id INTEGER NOT NULL,
          filename TEXT NOT NULL, file_type TEXT DEFAULT 'Unknown',
          page_count INTEGER DEFAULT 1, word_count INTEGER DEFAULT 0,
          upload_status TEXT DEFAULT 'Processed',
          created_at TEXT DEFAULT CURRENT_TIMESTAMP);
        CREATE TABLE IF NOT EXISTS chunks(
          id INTEGER PRIMARY KEY AUTOINCREMENT, document_id INTEGER NOT NULL,
          owner_id INTEGER NOT NULL, chunk_no INTEGER NOT NULL, content TEXT NOT NULL,
          page_no INTEGER DEFAULT 1);
        CREATE TABLE IF NOT EXISTS queries(
          id INTEGER PRIMARY KEY AUTOINCREMENT, owner_id INTEGER NOT NULL,
          question TEXT NOT NULL, answer TEXT NOT NULL, created_at TEXT DEFAULT CURRENT_TIMESTAMP);
        CREATE TABLE IF NOT EXISTS usage_logs(
          id INTEGER PRIMARY KEY AUTOINCREMENT, owner_id INTEGER NOT NULL,
          endpoint TEXT NOT NULL, elapsed_ms INTEGER NOT NULL, created_at TEXT DEFAULT CURRENT_TIMESTAMP);
        """)
        document_columns = {row["name"] for row in c.execute("PRAGMA table_info(documents)").fetchall()}
        for column, definition in {
            "file_type": "TEXT DEFAULT 'Unknown'",
            "page_count": "INTEGER DEFAULT 1",
            "word_count": "INTEGER DEFAULT 0",
            "upload_status": "TEXT DEFAULT 'Processed'",
        }.items():
            if column not in document_columns:
                c.execute(f"ALTER TABLE documents ADD COLUMN {column} {definition}")
        chunk_columns = {row["name"] for row in c.execute("PRAGMA table_info(chunks)").fetchall()}
        if "page_no" not in chunk_columns:
            c.execute("ALTER TABLE chunks ADD COLUMN page_no INTEGER DEFAULT 1")
        c.executescript("""
        CREATE INDEX IF NOT EXISTS idx_documents_owner_id ON documents(owner_id, id);
        CREATE INDEX IF NOT EXISTS idx_chunks_owner_document_order
          ON chunks(owner_id, document_id, chunk_no);
        CREATE INDEX IF NOT EXISTS idx_usage_owner_created
          ON usage_logs(owner_id, created_at);
        CREATE INDEX IF NOT EXISTS idx_queries_owner_created
          ON queries(owner_id, created_at);
        """)
init_db()

def password_hash(password, salt):
    return hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), 180_000).hex()

def make_token(user_id):
    payload = f"{user_id}:{int(time.time()) + 3600}"
    sig = hmac.new(TOKEN_SECRET.encode(), payload.encode(), hashlib.sha256).hexdigest()
    return payload + ":" + sig

def current_user(authorization: Optional[str] = Header(default=None)):
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(401, "Bearer token required")
    try:
        token = authorization[7:]
        uid, expiry, sig = token.split(":")
        payload = f"{uid}:{expiry}"
        expected = hmac.new(TOKEN_SECRET.encode(), payload.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(sig, expected) or int(expiry) < int(time.time()):
            raise ValueError()
        return int(uid)
    except Exception:
        raise HTTPException(401, "Invalid or expired token")

def rate_check(uid):
    now = time.time()
    times = [t for t in request_times.get(uid, []) if now - t < 60]
    if len(times) >= RATE_LIMIT:
        raise HTTPException(429, "Rate limit reached. Try again in a minute.")
    times.append(now)
    request_times[uid] = times

def record_usage(uid, endpoint, started):
    with db() as c:
        c.execute("INSERT INTO usage_logs(owner_id, endpoint, elapsed_ms) VALUES(?,?,?)",
                  (uid, endpoint, int((time.time()-started)*1000)))

def chunk_text(text, size=700, overlap=100):
    clean = re.sub(r"\s+", " ", text).strip()
    if not clean:
        return []
    chunks, start = [], 0
    while start < len(clean):
        end = min(start + size, len(clean))
        if end < len(clean):
            boundary = clean.rfind(" ", start, end)
            if boundary > start + size//2:
                end = boundary
        chunks.append(clean[start:end].strip())
        if end >= len(clean):
            break
        start = max(end - overlap, start + 1)
    return chunks

METADATA_LINE_PATTERNS = (
    r"(?i)^\s*(turnitin\s+)?submission\s*(id|number)\b",
    r"(?i)^\s*(downloaded|generated|created)(?:\s+(?:on|at))?\s*[:\-]",
    r"(?i)^\s*(file\s*size|document\s*size)\s*[:=]",
    r"(?i)^\s*(turnitin\s+)?similarity\s*(report|score|index)\b",
    r"(?i)^\s*(turnitin|originality)\s+(similarity|originality)\s+report\b",
    r"(?i)^\s*\d+(?:\.\d+)?\s*(?:kb|mb|gb)\s*$",
    r"(?i)^\s*page\s+\d+\s*(of\s+\d+)?\s*$",
    r"(?i)^\s*\d+\s*/\s*\d+\s*$",
)

def clean_document_text(text):
    lines = []
    seen = set()
    for raw_line in re.split(r"[\r\n]+", text or ""):
        line = re.sub(r"[ \t]+", " ", raw_line).strip()
        if not line:
            continue
        if any(re.search(pattern, line) for pattern in METADATA_LINE_PATTERNS):
            continue
        if re.fullmatch(r"\d{1,4}", line):
            continue
        normalized = re.sub(r"[^a-z0-9]+", " ", line.lower()).strip()
        if not normalized:
            continue
        if normalized in seen:
            continue
        seen.add(normalized)
        lines.append(line)
    clean = "\n".join(lines)
    clean = re.sub(r"\n{3,}", "\n\n", clean)
    clean = re.sub(r"[^\S\r\n]+", " ", clean)
    return clean.strip()

def is_duplicate_chunk(text, existing):
    normalized = re.sub(r"\s+", " ", text.lower()).strip()
    if not normalized:
        return True
    for current in existing:
        if normalized == current:
            return True
        if len(normalized) >= 80 and SequenceMatcher(None, normalized, current).ratio() >= 0.86:
            return True
    return False

def chunk_pages(pages, size=700, overlap=100):
    pieces = []
    seen = set()
    for page_no, page_text in pages:
        clean = clean_document_text(page_text)
        if not clean:
            continue
        units = []
        for line in clean.splitlines():
            line = line.strip()
            if not line:
                continue
            if len(line) <= size:
                units.append(line)
                continue
            sentences = re.split(r"(?<=[.!?])\s+(?=[A-Z0-9])", line)
            for sentence in sentences:
                if len(sentence) <= size:
                    units.append(sentence.strip())
                else:
                    units.extend(chunk_text(sentence, size=size, overlap=overlap))
        buffer = ""
        for unit in units:
            separator = "\n" if buffer else ""
            if len(buffer) + len(unit) + len(separator) <= size:
                buffer = f"{buffer}{separator}{unit}"
            else:
                if buffer and not is_duplicate_chunk(buffer, seen):
                    pieces.append((buffer, page_no))
                    seen.add(re.sub(r"\s+", " ", buffer.lower()).strip())
                buffer = unit
        if buffer and not is_duplicate_chunk(buffer, seen):
            pieces.append((buffer, page_no))
            seen.add(re.sub(r"\s+", " ", buffer.lower()).strip())
    return pieces

def extract_document_text(filename, raw):
    extension = Path(filename).suffix.lower()
    if extension in {".txt", ".md", ".markdown"}:
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise HTTPException(422, "Please upload a UTF-8 text file") from exc

    if extension == ".pdf":
        try:
            reader = PdfReader(BytesIO(raw))
            if reader.is_encrypted:
                raise HTTPException(422, "Password-protected PDFs are not supported")
            return "\n\n".join(page.extract_text() or "" for page in reader.pages)
        except (PdfReadError, ValueError) as exc:
            raise HTTPException(422, "Unable to read PDF. Please upload a valid PDF file.") from exc

    if extension == ".docx":
        try:
            document = WordDocument(BytesIO(raw))
        except (BadZipFile, PackageNotFoundError, KeyError, ValueError) as exc:
            raise HTTPException(422, "Unable to read Word document. Please upload a valid .docx file.") from exc
        paragraphs = [paragraph.text for paragraph in document.paragraphs]
        tables = [
            " ".join(cell.text for row in table.rows for cell in row.cells)
            for table in document.tables
        ]
        return "\n".join(paragraphs + tables)

    raise HTTPException(422, "Supported files are TXT, Markdown, PDF, and Word (.docx)")

def extract_document_info(filename, raw):
    extension = Path(filename).suffix.lower()
    if extension in {".txt", ".md", ".markdown"}:
        text = extract_document_text(filename, raw)
        cleaned_pages = [(1, clean_document_text(text))]
    elif extension == ".pdf":
        try:
            reader = PdfReader(BytesIO(raw))
            if reader.is_encrypted:
                raise HTTPException(422, "Password-protected PDFs are not supported")
            cleaned_pages = [
                (page_no, page.extract_text() or "")
                for page_no, page in enumerate(reader.pages, start=1)
            ]
        except (PdfReadError, ValueError) as exc:
            raise HTTPException(422, "Unable to read PDF. Please upload a valid PDF file.") from exc
    elif extension == ".docx":
        text = extract_document_text(filename, raw)
        cleaned_pages = [(1, clean_document_text(text))]
    else:
        raise HTTPException(422, "Supported files are TXT, Markdown, PDF, and Word (.docx)")

    seen_page_lines = set()
    unique_pages = []
    for page_no, page_text in cleaned_pages:
        page_lines = []
        for line in clean_document_text(page_text).splitlines():
            normalized = re.sub(r"[^a-z0-9]+", " ", line.lower()).strip()
            if not normalized or normalized in seen_page_lines:
                continue
            seen_page_lines.add(normalized)
            page_lines.append(line)
        unique_pages.append((page_no, "\n".join(page_lines)))
    cleaned_pages = unique_pages
    combined = "\n\n".join(clean_document_text(page_text) for _, page_text in cleaned_pages)
    return {
        "text": combined,
        "pages": cleaned_pages,
        "page_count": len(cleaned_pages),
        "word_count": len(re.findall(r"\b[\w'-]+\b", combined)),
        "file_type": extension.lstrip(".").upper() if extension else "FILE",
    }

STOP = {"the","and","for","that","this","with","from","are","was","were","what","when",
        "where","which","how","can","you","your","about","into","have","has","had","does",
        "did","who","why","a","an","to","of","in","on","is","it","name","names","tell",
        "show","find","give","list","file","document","please","all","reference","references",
        "every","mention","mentions","section","compare","comparison","difference","different",
        "between","versus","vs","two"}

INTENT_TERMS = {
    "project": {"project", "projects", "portfolio", "application"},
    "address": {"address", "location", "located", "street", "road", "avenue", "city",
                "postal", "zip", "residence", "office", "contact"},
    "skills": {"skill", "skills", "technology", "technologies", "tools", "expertise",
               "proficiency", "programming", "framework"},
    "experience": {"experience", "employment", "role", "responsibility", "career"},
    "education": {"education", "degree", "qualification", "university", "course"},
    "qualification": {"qualification", "degree", "bachelor", "master", "diploma", "education"},
    "duration": {"duration", "timeline", "period", "month", "year", "week", "day"},
    "search": set(),
}

SECTION_HEADINGS = {
    "education", "experience", "work experience", "skills", "technical skills",
    "professional experience", "employment", "projects", "project experience",
    "certifications", "summary", "profile", "technical qualifications",
    "contact", "contact information", "address", "location", "objective",
    "results", "conclusion", "references",
}

def words(text):
    normalized = []
    for word in re.findall(r"[a-z0-9]+", text.lower()):
        if word.endswith("ies") and len(word) > 4:
            word = word[:-3] + "y"
        elif word.endswith("s") and len(word) > 3 and not word.endswith(("ss", "us", "is")):
            word = word[:-1]
        if len(word) > 1 and word not in STOP:
            normalized.append(word)
    return normalized

def question_intent(question):
    lowered = re.sub(r"\s+", " ", question.lower()).strip()
    if (re.search(r"\bwhat(?:'s| is) (?:in|inside|contained in) (?:(?:the|this) )?(?:file|document|pdf)\b", lowered)
            or re.search(r"\bwhat(?:'s| is) (?:the|this) (?:file|document|pdf) about\b", lowered)
            or re.search(r"\b(summarize|summary|overview)\b", lowered)
            or re.search(r"\bwhat does (?:(?:the|this) )?(?:file|document|pdf) (?:contain|cover)\b", lowered)
            or re.search(r"\b(?:explain|describe) (?:the )?(?:complete|entire|whole) (?:file|document|pdf)\b", lowered)):
        return "overview"
    if re.search(r"\b(compare|comparison|difference between|different from|versus|vs\.?)\b", lowered):
        return "comparison"
    section_aliases = {
        "experience": r"(?:work |professional )?experience|employment",
        "education": r"education|academic background",
        "projects": r"projects?|project experience",
        "skills": r"skills?|technical skills|technologies",
    }
    if re.search(r"\b(?:in|explain|describe|show)\b.*\bsection\b", lowered):
        for section_name, aliases in section_aliases.items():
            if re.search(rf"\b(?:{aliases})\b", lowered):
                return f"section_{section_name}"
    if (re.search(r"\bproject\s+(?:names?|titles?)\b", lowered)
            or re.search(r"\b(?:names?|titles?)\s+of\s+(?:(?:the|this|a)\s+)?projects?\b", lowered)
            or re.search(r"\b(?:what|which)\s+(?:are\s+)?(?:(?:the|my|these|those|this)\s+)?projects\b", lowered)
            or re.search(r"\blist\s+(?:the\s+)?projects\b", lowered)):
        return "project"
    if re.search(r"\bemail(?: address)?\b", lowered):
        return "email"
    if re.search(r"\b(phone|mobile|telephone|phone number)\b", lowered):
        return "phone"
    if re.search(r"\btechnical qualifications?\b", lowered):
        return "skills"
    if re.search(r"\b(qualification|qualifications|degree|degrees)\b", lowered):
        return "qualification"
    if re.search(r"\b(duration|timeline|project period)\b", lowered):
        return "duration"
    if re.search(r"\b(address|location|located|street address)\b", lowered):
        return "address"
    if re.search(r"\b(skill|skills|technologies|technical skills|expertise)\b", lowered):
        return "skills"
    if re.search(r"\b(experience|employment|professional experience)\b", lowered):
        return "experience"
    if re.search(r"\b(education|academic background)\b", lowered):
        return "education"
    if re.search(r"\b(find|search|where is|where are|all references|every mention)\b", lowered):
        return "search"
    return "question"

def load_chunks(uid, document_id=None):
    with db() as c:
        query = """SELECT chunks.id, chunks.chunk_no, chunks.content, chunks.page_no,
                            documents.filename, documents.id AS document_id
                            FROM chunks JOIN documents ON documents.id=chunks.document_id
                            WHERE chunks.owner_id=? AND documents.owner_id=?"""
        params = [uid, uid]
        if document_id is not None:
            query += " AND documents.id=?"
            params.append(document_id)
        query += " ORDER BY documents.id, chunks.chunk_no"
        return c.execute(query, params).fetchall()

def unique_rows(rows):
    unique = []
    seen = set()
    for row in rows:
        normalized = re.sub(r"\s+", " ", row["content"].lower()).strip()
        if not normalized or any(
            normalized == previous or (
                len(normalized) >= 80 and SequenceMatcher(None, normalized, previous).ratio() >= 0.86
            )
            for previous in seen
        ):
            continue
        seen.add(normalized)
        unique.append(row)
    return unique

def retrieve(uid, question, limit=8, document_id=None):
    intent = question_intent(question)
    rows = unique_rows(load_chunks(uid, document_id))
    if intent == "overview":
        return rows
    query_terms = set(words(question))
    if intent in INTENT_TERMS:
        query_terms.update(words(" ".join(INTENT_TERMS[intent])))
    if not query_terms:
        return []

    tokenized = [words(row["content"]) for row in rows]
    document_frequency = {}
    for terms in tokenized:
        for term in set(terms):
            document_frequency[term] = document_frequency.get(term, 0) + 1
    average_length = sum(len(terms) for terms in tokenized) / max(len(tokenized), 1)
    total = max(len(rows), 1)
    ranked = []
    for row, terms in zip(rows, tokenized):
        frequencies = {}
        for term in terms:
            frequencies[term] = frequencies.get(term, 0) + 1
        length_norm = 1.5 * (1 - 0.75 + 0.75 * len(terms) / max(average_length, 1))
        score = 0.0
        for term in query_terms:
            frequency = frequencies.get(term, 0)
            if not frequency:
                continue
            inverse_frequency = max(0.1, math.log(1 + (total - document_frequency.get(term, 0) + 0.5)
                                                  / (document_frequency.get(term, 0) + 0.5)))
            score += inverse_frequency * (frequency * 2.5 / (frequency + length_norm))
        if score >= 0.15:
            ranked.append((score, row))
    ranked.sort(key=lambda item: (-item[0], item[1]["document_id"], item[1]["chunk_no"]))
    return [row for _, row in ranked[:limit]]

def source_sentences(rows):
    sentences = []
    seen = set()
    for row in rows:
        parts = re.split(r"\n+|(?<=[.!?])\s+(?=[A-Z0-9#])", row["content"])
        for part in parts:
            sentence = re.sub(r"\s+", " ", part).strip(" \t-*#")
            normalized = re.sub(r"[^a-z0-9]+", " ", sentence.lower()).strip()
            if len(sentence) < 12 or not normalized or normalized in seen:
                continue
            if any(SequenceMatcher(None, normalized, prior).ratio() >= 0.9 for prior in seen if len(normalized) >= 80):
                continue
            seen.add(normalized)
            sentences.append((sentence, row))
    return sentences

def source_citations(rows, answer=""):
    citations = []
    indexes = {}
    answer_terms = set(words(answer))
    for row in rows:
        key = (row["document_id"], row["page_no"] or 1)
        options = source_sentences([row])
        if options and answer_terms:
            passage, _ = max(
                options,
                key=lambda item: len(set(words(item[0])) & answer_terms)
                                 / max(len(set(words(item[0]))), 1),
            )
        elif options:
            passage = options[0][0]
        else:
            passage = re.sub(r"\s+", " ", row["content"]).strip()[:240]
        if key not in indexes:
            indexes[key] = len(citations)
            citations.append({
                "document_id":row["document_id"], "filename":row["filename"],
                "chunk":row["chunk_no"], "page":row["page_no"] or 1,
                "excerpt":passage[:240],
            })
        else:
            citation = citations[indexes[key]]
            existing = citation["excerpt"]
            if passage and passage not in existing and len(existing) < 400:
                citation["excerpt"] = f"{existing}\n{passage}"[:400]
    return citations

def normalize_project_candidate(candidate):
    candidate = re.sub(r"\s+", " ", candidate).strip(" \t-*•")
    month_match = re.search(
        r"\b(?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|"
        r"Jul(?:y)?|Aug(?:ust)?|Sep(?:tember)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)\b",
        candidate,
        re.I,
    )
    if month_match:
        candidate = candidate[:month_match.start()].strip(" \t-*•")
    candidate = re.sub(r"\s+(?:from\s*)?\d{4}(?:\s*[-–—]\s*\d{4})?\s*$", "", candidate)
    candidate = re.sub(r"\s+(?:\d{1,2}[/-])+\d{2,4}\s*$", "", candidate)
    return candidate.strip(" \t-*•")

def extract_project_names(rows):
    candidates = []
    seen = set()
    active_document_id = None
    in_project_section = False
    for row in rows:
        if row["document_id"] != active_document_id:
            active_document_id = row["document_id"]
            in_project_section = False
        text = row["content"]
        matches = re.finditer(
            r"\bprojects?(?:\s+(?:name|title))?\s*[:\-–—|]\s*([^.!?;\n]+)",
            text, re.IGNORECASE,
        )
        for match in matches:
            candidate = match.group(1).strip(" \t-*#|:,-–—")
            candidate = re.sub(r"\s+(?:built|developed|implemented|created)\b.*$", "", candidate, flags=re.I)
            candidate = normalize_project_candidate(candidate)
            if 3 <= len(candidate) <= 180:
                key = candidate.casefold()
                if key not in seen:
                    candidates.append((candidate, row))
                    seen.add(key)
        flattened_heading = re.search(
            r"(?i:projects)\s+(?:(?i:include|includes|are|such as)\s+)?"
            r"([A-Z][A-Za-z0-9+#][^.!?;\n]{1,178})",
            text,
        )
        if flattened_heading:
            candidate = flattened_heading.group(1).strip(" \t-*#|:,-–—")
            candidate = normalize_project_candidate(candidate)
            key = candidate.casefold()
            if key not in seen:
                candidates.append((candidate, row))
                seen.add(key)

        lines = [line.strip(" \t-*#") for line in text.splitlines()]
        for line in lines:
            normalized = re.sub(r"[:#]+$", "", line).strip().lower()
            if normalized in {"project", "projects", "project experience"}:
                in_project_section = True
                continue
            if normalized in SECTION_HEADINGS and normalized not in {"project", "projects", "project experience"}:
                in_project_section = False
                continue
            if not in_project_section or not line or len(line) > 180:
                continue
            if re.search(r"[.!?]$", line) or re.match(
                r"^(?:developed|built|created|implemented|responsible|worked|"
                r"provides|providing|helps|enables|allows|supports)\b", line, re.I
            ):
                continue
            if re.match(r"^(?:[•*-]|\d+[.)])", line):
                continue
            if not re.search(r"[|–—:-]", line):
                continue
            candidate = re.sub(
                r"\s+(?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|"
                r"Jul(?:y)?|Aug(?:ust)?|Sep(?:tember)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?"
                r")(?:\.?)\s*\d{4}.*$",
                "",
                line,
                flags=re.I,
            )
            candidate = re.sub(
                r"\s+(?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|"
                r"Jul(?:y)?|Aug(?:ust)?|Sep(?:tember)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?"
                r")(?:\.?)(?:\s+\d{4})?(?:\s*[-–—]\s*(?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|"
                r"Apr(?:il)?|May|Jun(?:e)?|Jul(?:y)?|Aug(?:ust)?|Sep(?:tember)?|"
                r"Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)(?:\.?)(?:\s+\d{4})?)?\s*$",
                "",
                candidate,
                flags=re.I,
            )
            candidate = re.sub(r"\s+(?:Nov|Dec)\.?$", "", candidate, flags=re.I)
            candidate = re.sub(
                r"\s+(Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|"
                r"Jul(?:y)?|Aug(?:ust)?|Sep(?:tember)?|Oct(?:ober)?|Nov(?:ember)?|"
                r"Dec(?:ember)?)(?:\.?)\b.*$",
                "",
                candidate,
                flags=re.I,
            )
            month_match = re.search(
                r"\b(?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|"
                r"Jul(?:y)?|Aug(?:ust)?|Sep(?:tember)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)\b",
                candidate,
                re.I,
            )
            if month_match:
                candidate = candidate[:month_match.start()].strip()
            candidate = normalize_project_candidate(candidate)
            candidate = re.sub(r"\s+from\s+\d{4}.*$", "", candidate, flags=re.I)
            candidate = candidate.strip(" \t-*•")
            if not candidate or len(candidate) < 3:
                continue
            project_base = re.split(r"\s*[|–—:-]\s*", candidate, maxsplit=1)[0].strip().casefold()
            key = project_base
            if key not in seen:
                candidates.append((candidate, row))
                seen.add(key)
    deduplicated = []
    deduplicated_keys = set()
    for candidate, row in candidates:
        candidate = normalize_project_candidate(candidate)
        base = re.split(r"\s*[|–—:-]\s*", candidate, maxsplit=1)[0].strip().casefold()
        if not candidate or not base or base in deduplicated_keys:
            continue
        deduplicated_keys.add(base)
        deduplicated.append((candidate, row))
    return deduplicated

def extract_address_details(sentences):
    cues = re.compile(
        r"\b(address|located|location|street|road|avenue|lane|drive|boulevard|"
        r"apartment|suite|postal code|zip code|p\.?\s*o\.?\s*box)\b",
        re.IGNORECASE,
    )
    return [(sentence, row) for sentence, row in sentences if cues.search(sentence)]

def extract_skills(sentences, rows):
    skills = []
    seen = set()
    active_document_id = None
    in_skills = False
    for row in rows:
        if row["document_id"] != active_document_id:
            active_document_id = row["document_id"]
            in_skills = False
        lines = row["content"].splitlines()
        for line in lines:
            clean_line = line.strip(" \t-*#")
            normalized = re.sub(r"[:#]+$", "", clean_line).strip().lower()
            if normalized in {"skills", "technical skills", "technologies", "technical stack", "expertise"}:
                in_skills = True
                continue
            section_label = normalized.split(":", 1)[0].strip()
            if section_label in SECTION_HEADINGS and section_label not in {"skills", "technical skills"}:
                in_skills = False
            if in_skills and clean_line:
                key = clean_line.casefold()
                if key not in seen:
                    skills.append((clean_line, row))
                    seen.add(key)
        labeled = re.finditer(
            r"\b(?:technical\s+)?(?:skills|technologies|technical stack)\s*[:\-]?\s*([^.;\n]+)",
            row["content"], re.IGNORECASE,
        )
        for match in labeled:
            item = match.group(1).strip()
            item = re.split(
                r"\b(?:projects?|experience|education|certifications|address|summary)\b",
                item, maxsplit=1, flags=re.I,
            )[0].strip(" :-,")
            item = re.sub(r"^(?:include|includes|are)\s+", "", item, flags=re.I)
            if item and item.casefold() not in seen:
                skills.append((item, row))
                seen.add(item.casefold())

    for sentence, row in sentences:
        if re.search(r"\b(skills|technologies|proficient|expertise|experienced with)\b", sentence, re.I):
            key = sentence.casefold()
            if key not in seen and not any(item.casefold() in key for item in seen):
                skills.append((sentence, row))
                seen.add(key)
    return skills

SECTION_ALIASES = {
    "experience": {"experience", "work experience", "professional experience", "employment"},
    "education": {"education", "academic background", "qualifications"},
    "projects": {"projects", "project experience"},
    "skills": {"skills", "technical skills", "technologies", "technical stack"},
}

def extract_section_content(rows, section_name):
    aliases = SECTION_ALIASES[section_name]
    all_headings = set(SECTION_HEADINGS)
    all_headings.update(alias for values in SECTION_ALIASES.values() for alias in values)
    results = []
    seen = set()
    active_document_id = None
    in_section = False
    for row in rows:
        if row["document_id"] != active_document_id:
            active_document_id = row["document_id"]
            in_section = False
        for line in row["content"].splitlines():
            clean_line = line.strip(" \t-*#")
            normalized = re.sub(r"[:#]+$", "", clean_line).strip().lower()
            label, separator, remainder = clean_line.partition(":")
            normalized_label = label.strip().lower()
            if normalized in aliases or (separator and normalized_label in aliases):
                in_section = True
                clean_line = remainder.strip() if separator else ""
            elif normalized in all_headings or (separator and normalized_label in all_headings):
                in_section = False
                continue
            elif not in_section:
                continue
            if clean_line:
                key = re.sub(r"\s+", " ", clean_line).casefold()
                if key not in seen:
                    results.append((clean_line, row))
                    seen.add(key)

        alias_pattern = "|".join(re.escape(alias) for alias in sorted(aliases, key=len, reverse=True))
        next_section_pattern = "|".join(
            re.escape(alias) for alias in sorted(all_headings - aliases, key=len, reverse=True)
        )
        flattened = re.search(
            rf"\b(?:{alias_pattern})\b\s*[:\-]\s*(.+?)"
            rf"(?=\s+\b(?:{next_section_pattern})\b\s*[:\-]|\s*$)",
            row["content"], re.IGNORECASE,
        )
        if flattened:
            for item in re.split(r"(?<=[.!?])\s+|[•;]\s*", flattened.group(1).strip()):
                item = item.strip(" \t-*#")
                key = re.sub(r"\s+", " ", item).casefold()
                if len(item) > 8 and key not in seen:
                    results.append((item, row))
                    seen.add(key)
    return results

def extract_specific_values(rows, intent):
    results = []
    seen = set()
    for sentence, row in source_sentences(rows):
        values = []
        if intent == "email":
            values = re.findall(r"\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b", sentence, re.I)
        elif intent == "phone":
            values = [
                match.group(0).strip()
                for match in re.finditer(r"(?<!\w)\+?\d[\d\s().-]{5,}\d(?!\w)", sentence)
                if 7 <= len(re.sub(r"\D", "", match.group(0))) <= 15
            ]
        elif intent == "qualification" and re.search(
            r"\b(bachelor|master|ph\.?d|doctorate|diploma|degree|B\.?Sc|B\.?Tech|M\.?Sc|M\.?Tech)\b",
            sentence, re.I,
        ):
            values = [sentence]
        elif intent == "duration" and re.search(
            r"\b(duration|timeline|period|months?|years?|weeks?|days?)\b", sentence, re.I,
        ):
            values = [sentence]
        for value in values:
            key = value.casefold()
            if key not in seen:
                results.append((value, row))
                seen.add(key)
    return results

def summary_sentences(rows):
    sentences = source_sentences(rows)
    if not sentences:
        return []
    purpose_terms = {"objective", "purpose", "goal", "aim", "designed", "enables", "mission"}
    purpose = [(sentence, row) for sentence, row in sentences
               if set(words(sentence)) & purpose_terms]
    key_terms = {"result", "finding", "outcome", "conclusion", "provides", "supports"}
    key_details = [(sentence, row) for sentence, row in sentences
                   if set(words(sentence)) & key_terms and (sentence, row) not in purpose]
    frequencies = {}
    for sentence, _ in sentences:
        for term in set(words(sentence)):
            frequencies[term] = frequencies.get(term, 0) + 1
    central = [
        item for _, item in sorted(
            enumerate(sentences),
            key=lambda indexed: (
                -sum(min(frequencies.get(term, 0), 4) for term in set(words(indexed[1][0]))
                     if len(term) > 3) / max(len(words(indexed[1][0])) ** 0.5, 1),
                indexed[0],
            ),
        )
    ]
    selected = []
    selected.extend(purpose[:1])
    selected.extend(key_details[:2])
    selected.extend(item for item in central if item not in selected and len(selected) < 5)
    return selected[:5]

def document_headings(rows):
    headings = []
    seen = set()
    for row in rows:
        for line in row["content"].splitlines():
            text = line.strip()
            heading = text.lstrip("#").strip(" :-")
            normalized = heading.lower()
            is_heading = text.startswith("#") or normalized in SECTION_HEADINGS
            if is_heading and 2 <= len(heading) <= 70 and normalized not in seen:
                headings.append((heading, row))
                seen.add(normalized)
    return headings

def generate_answer(question, hits, not_found):
    if not hits:
        return not_found, []
    intent = question_intent(question)
    sentences = source_sentences(hits)

    if intent == "overview":
        summary = summary_sentences(hits)
        if not summary:
            return not_found, []
        purpose_terms = {"objective", "purpose", "goal", "aim", "designed", "enables", "mission"}
        purpose = [(sentence, row) for sentence, row in summary if set(words(sentence)) & purpose_terms]
        details = [item for item in summary if item not in purpose]
        selected = purpose + details
        sections = ["## Document Overview"]
        if purpose:
            sections.extend(["", "**Purpose**", *[f"- {sentence}" for sentence, _ in purpose[:2]]])
        headings = document_headings(hits)
        if headings:
            sections.extend(["", "**Important sections**",
                             *[f"- {heading}" for heading, _ in headings[:6]]])
        if details:
            sections.extend(["", "**Main topics and key details**",
                             *[f"- {sentence}" for sentence, _ in details[:4]]])
        used_rows = [row for _, row in selected[:5]] + [row for _, row in headings[:6]]
        return "\n".join(sections), used_rows

    if intent == "project":
        projects = extract_project_names(hits)
        if not projects:
            return not_found, []
        answer = "## Projects Identified\n\n" + "\n".join(
            f"{index}. {name}" for index, (name, _) in enumerate(projects, start=1)
        )
        return answer, [row for _, row in projects]

    if intent == "address":
        details = extract_address_details(sentences)
        if not details:
            return not_found, []
        return "## Address\n\n" + "\n".join(f"- {sentence}" for sentence, _ in details), [
            row for _, row in details
        ]

    if intent == "skills":
        skills = extract_skills(sentences, hits)
        if not skills:
            return not_found, []
        return "## Skills\n\n" + "\n".join(f"- {skill}" for skill, _ in skills), [
            row for _, row in skills
        ]

    section_name = intent.removeprefix("section_") if intent.startswith("section_") else intent
    if section_name in SECTION_ALIASES:
        section_items = extract_section_content(hits, section_name)
        if not section_items and section_name in {"experience", "education"}:
            cues = (r"\b(role|responsibilit|worked|employment|position)\b" if section_name == "experience"
                    else r"\b(degree|graduated|university|college|education|diploma)\b")
            section_items = [(sentence, row) for sentence, row in sentences if re.search(cues, sentence, re.I)]
        if not section_items:
            return not_found, []
        title = section_name.title()
        return f"## {title}\n\n" + "\n".join(f"- {item}" for item, _ in section_items), [
            row for _, row in section_items
        ]

    if intent in {"email", "phone", "qualification", "duration"}:
        values = extract_specific_values(hits, intent)
        if not values:
            return not_found, []
        label = {"email":"Email address", "phone":"Phone number",
                 "qualification":"Qualification", "duration":"Duration"}[intent]
        return f"**{label}:**\n\n" + "\n".join(f"- {value}" for value, _ in values), [
            row for _, row in values
        ]

    if intent == "search":
        query_terms = set(words(question))
        matches = [(sentence, row) for sentence, row in sentences
                   if query_terms & set(words(sentence))]
        if not matches:
            return not_found, []
        return "## Relevant passages\n\n" + "\n".join(
            f"- {sentence}" for sentence, _ in matches[:10]
        ), [row for _, row in matches[:10]]

    if intent == "comparison":
        query_terms = set(words(question))
        generic_terms = {"project", "technology", "technolog", "application", "system"}
        entities = query_terms - generic_terms
        if len(entities) < 2:
            return not_found, []
        groups = []
        used_rows = []
        for entity in sorted(entities):
            evidence = [(sentence, row) for sentence, row in sentences
                        if entity in set(words(sentence))]
            if evidence:
                groups.append(f"**{entity.title()}**\n" + "\n".join(
                    f"- {sentence}" for sentence, _ in evidence[:3]
                ))
                used_rows.extend(row for _, row in evidence[:3])
        if len(groups) < 2:
            return not_found, []
        return "## Comparison evidence\n\n" + "\n\n".join(groups), used_rows

    query_terms = set(words(question))
    ranked = []
    for sentence, row in sentences:
        sentence_terms = set(words(sentence))
        overlap = len(query_terms & sentence_terms)
        if overlap:
            ranked.append((overlap / max(len(query_terms), 1), sentence, row))
    ranked.sort(key=lambda item: (-item[0], len(item[1])))
    if not ranked:
        return not_found, []
    answer_items = ranked[:3]
    return "## Answer\n\n" + "\n".join(f"- {sentence}" for _, sentence, _ in answer_items), [
        row for _, _, row in answer_items
    ]

class RegisterBody(BaseModel):
    email: str
    password: str = Field(min_length=8, max_length=128)
class LoginBody(BaseModel):
    email: str
    password: str
class AskBody(BaseModel):
    question: str = Field(min_length=3, max_length=1000)
    document_id: Optional[int] = Field(default=None, gt=0)
class SummaryBody(BaseModel):
    document_id: int

@app.get("/", response_class=HTMLResponse)
def home():
    return (BASE_DIR / "static" / "index.html").read_text(encoding="utf-8")

@app.get("/health")
def health():
    return {"status":"ok", "service":"Your 10x Solution API"}

@app.post("/auth/register", status_code=201)
def register(body: RegisterBody):
    email = body.email.strip().lower()
    if not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", email):
        raise HTTPException(422, "Enter a valid email address")
    salt = secrets.token_hex(16)
    hashed = password_hash(body.password, salt)
    try:
        with db() as c:
            c.execute("INSERT INTO users(email,salt,password_hash) VALUES(?,?,?)", (email,salt,hashed))
            uid = c.execute("SELECT id FROM users WHERE email=?", (email,)).fetchone()["id"]
    except sqlite3.IntegrityError:
        raise HTTPException(409, "Email already registered")
    return {"message":"Account created", "user_id":uid}

@app.post("/auth/token")
def login(body: LoginBody):
    with db() as c:
        user = c.execute("SELECT * FROM users WHERE email=?", (body.email.strip().lower(),)).fetchone()
    if not user or not hmac.compare_digest(password_hash(body.password, user["salt"]), user["password_hash"]):
        raise HTTPException(401, "Incorrect email or password")
    return {"access_token":make_token(user["id"]), "token_type":"bearer", "expires_in":3600}

@app.post("/documents", status_code=201)
async def upload_document(file: UploadFile = File(...), uid: int = Depends(current_user)):
    started = time.time()
    filename = Path(file.filename or "document.txt").name
    if Path(filename).suffix.lower() not in {".txt", ".md", ".markdown", ".pdf", ".docx"}:
        raise HTTPException(422, "Supported files are TXT, Markdown, PDF, and Word (.docx)")
    raw = await file.read(MAX_FILE_BYTES + 1)
    if len(raw) > MAX_FILE_BYTES:
        raise HTTPException(413, "File is larger than 1 MB")
    info = extract_document_info(filename, raw)
    pieces = chunk_pages(info["pages"])
    if not pieces:
        if Path(filename).suffix.lower() == ".pdf":
            raise HTTPException(422, "No selectable text found in this PDF. Scanned PDFs need OCR.")
        raise HTTPException(422, "The document is empty")
    with db() as c:
        cur = c.execute("""INSERT INTO documents
                           (owner_id,filename,file_type,page_count,word_count,upload_status)
                           VALUES(?,?,?,?,?,?)""",
                         (uid,filename,info["file_type"],info["page_count"],info["word_count"],"Processed"))
        doc_id = cur.lastrowid
        c.executemany("INSERT INTO chunks(document_id,owner_id,chunk_no,content,page_no) VALUES(?,?,?,?,?)",
                      [(doc_id,uid,i+1,p,page_no) for i,(p,page_no) in enumerate(pieces, start=1)])
    record_usage(uid, "/documents", started)
    return {"document_id":doc_id, "filename":filename, "chunks_created":len(pieces),
            "file_type":info["file_type"], "page_count":info["page_count"],
            "word_count":info["word_count"], "upload_status":"Processed",
            "duplicate_chunks_removed":len(chunk_text(info["text"])) - len(pieces) if len(chunk_text(info["text"])) > len(pieces) else 0}

@app.get("/documents")
def list_documents(uid: int = Depends(current_user)):
    with db() as c:
        rows = c.execute("""SELECT d.id,d.filename,d.file_type,d.page_count,d.word_count,
                            d.upload_status,d.created_at,COUNT(ch.id) AS chunks
                            FROM documents d LEFT JOIN chunks ch ON ch.document_id=d.id
                            WHERE d.owner_id=? GROUP BY d.id ORDER BY d.id DESC""", (uid,)).fetchall()
    return {"documents":[dict(r) for r in rows]}

@app.delete("/documents/{document_id}", status_code=204)
def delete_document(document_id: int, uid: int = Depends(current_user)):
    with db() as c:
        row = c.execute("SELECT id FROM documents WHERE id=? AND owner_id=?", (document_id,uid)).fetchone()
        if not row:
            raise HTTPException(404, "Document not found")
        c.execute("DELETE FROM chunks WHERE document_id=? AND owner_id=?", (document_id,uid))
        c.execute("DELETE FROM documents WHERE id=? AND owner_id=?", (document_id,uid))

@app.post("/ask")
def ask(body: AskBody, uid: int = Depends(current_user)):
    started = time.time()
    rate_check(uid)
    selected_document_id = body.document_id
    if selected_document_id is None:
        with db() as c:
            latest = c.execute(
                "SELECT id FROM documents WHERE owner_id=? ORDER BY id DESC LIMIT 1", (uid,)
            ).fetchone()
        selected_document_id = latest["id"] if latest else None
    if selected_document_id is not None:
        with db() as c:
            document = c.execute("SELECT id FROM documents WHERE id=? AND owner_id=?",
                                 (selected_document_id, uid)).fetchone()
        if not document:
            raise HTTPException(404, "Document not found")

    intent = question_intent(body.question)
    if intent != "question":
        hits = unique_rows(load_chunks(uid, selected_document_id))
    else:
        hits = retrieve(uid, body.question, document_id=selected_document_id)
    not_found = ("I couldn't find sufficient information about this in the selected document."
                 if selected_document_id is not None else
                 "I couldn't find sufficient information about this in your uploaded documents.")
    answer, used_rows = generate_answer(body.question, hits, not_found)
    citations = source_citations(used_rows, answer)
    with db() as c:
        c.execute("INSERT INTO queries(owner_id,question,answer) VALUES(?,?,?)", (uid,body.question,answer))
    record_usage(uid, "/ask", started)
    return {"question":body.question, "document_id":selected_document_id,
            "answer":answer, "citations":citations,
            "mode":"source-grounded offline retrieval"}

@app.post("/summarize")
def summarize(body: SummaryBody, uid: int = Depends(current_user)):
    with db() as c:
        doc = c.execute("SELECT * FROM documents WHERE id=? AND owner_id=?", (body.document_id,uid)).fetchone()
        if not doc:
            raise HTTPException(404, "Document not found")
        rows = c.execute("""SELECT chunks.id,chunks.document_id,chunks.chunk_no,chunks.content,
                            chunks.page_no,documents.filename
                            FROM chunks JOIN documents ON documents.id=chunks.document_id
                            WHERE chunks.document_id=? AND chunks.owner_id=? ORDER BY chunks.chunk_no""",
                         (body.document_id,uid)).fetchall()
    summary, used_rows = generate_answer(
        "Summarize this document",
        rows,
        "I couldn't find this information in the selected document.",
    )
    return {"document_id":body.document_id, "filename":doc["filename"],
            "summary":summary, "citations":source_citations(used_rows, summary),
            "note":"Extracted from the uploaded document; no external information was added."}

@app.get("/usage")
def usage(uid: int = Depends(current_user)):
    with db() as c:
        total = c.execute("SELECT COUNT(*) AS n FROM usage_logs WHERE owner_id=?", (uid,)).fetchone()["n"]
        avg = c.execute("SELECT COALESCE(AVG(elapsed_ms),0) AS n FROM usage_logs WHERE owner_id=?", (uid,)).fetchone()["n"]
        queries = c.execute("SELECT COUNT(*) AS n FROM queries WHERE owner_id=?", (uid,)).fetchone()["n"]
    return {"recorded_requests":total, "questions_asked":queries, "average_latency_ms":round(avg,2)}
