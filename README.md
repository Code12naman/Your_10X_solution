# Your 10x Solution — AI Knowledge Assistant API

A stronger, SIP-aligned mini project with a real Python backend, REST APIs, SQLite storage, login, document ownership, retrieval, citations, basic summaries, usage tracking, and a web interface.

## Run on Windows
1. Install Python 3.10 or newer.
2. Open PowerShell in this project folder.
3. Create a virtual environment:
   `python -m venv .venv`
4. Activate it:
   `.venv\\Scripts\\Activate.ps1`
5. Install packages:
   `pip install -r requirements.txt`
6. Start the app:
   `uvicorn app:app --reload`
7. Open `http://127.0.0.1:8000`

You can also open the interactive API documentation at `http://127.0.0.1:8000/docs`.

## First use
- Click Create account, then Login.
- Use `student@example.com` / `student123` if you prefer the prefilled demo values (create the account first).
- Upload `sample_documents/sip_project_overview.txt`.
- Ask: `What is the objective of the project?`
- Try an unsupported question: `What is the capital of Mars?`
- Select a document and click Summarize.

## API endpoints
- `POST /auth/register` — create account
- `POST /auth/token` — get a signed bearer token
- `POST /documents` — upload TXT, Markdown, PDF, or Word (`.docx`) and create chunks
- `GET /documents` — list only the signed-in user's documents
- `DELETE /documents/{id}` — delete an owned document
- `POST /ask` — answer from one owned document; pass `document_id` to choose it explicitly, otherwise the latest owned document is used
- `POST /summarize` — structured, source-grounded extractive summary
- `GET /usage` — usage counts and average recorded latency
- `GET /health` — health check

## Tests
Run `pytest -q`. The included tests cover registration, login, auth, upload, retrieval, citations, unsupported questions, deletion, summary, usage, and user isolation.

## Honest implementation scope (important for viva)
Implemented in this MVP:
- FastAPI REST backend and web UI, with HTML, CSS, and JavaScript kept in separate static files
- SQLite tables for users, documents, chunks, queries and usage logs
- Password hashing and signed expiring bearer tokens
- Per-user document filtering
- Text chunking with overlap
- Text extraction from TXT/Markdown, selectable-text PDFs, and Word `.docx` files
- BM25-style lexical ranking with query expansion for common project, skills, and address intents
- Document-wide, intent-aware extraction for summaries, section content, project names, skills, contact details, and addresses
- Selected-document filtering, deduplicated source citations, and page references
- Explicit fallback when the requested information is not found in the selected document
- Drag-and-drop upload, processing feedback, and cited source excerpts in the chat UI
- Extractive summaries and usage tracking; generated content stays grounded in uploaded text
- Basic per-user request rate limiting

Not implemented yet:
- Neural semantic embeddings, vector database, and hybrid retrieval
- LLM-generated answers, summaries, and action items (this build intentionally runs offline)
- OCR for scanned/image-only PDFs and support for legacy `.doc` Word files
- Production-grade deployment, refresh tokens, admin monitoring

These are future upgrades in line with the broader architecture in the SIP report. Do not claim they are already implemented.

For stable signed-in sessions across server restarts, set a private `TOKEN_SECRET` environment variable before launching the app. If it is unset, a random secret is generated at startup and existing tokens become invalid after a restart.

## SIP alignment
The presentation's capstone requirements include authentication, document upload/list/delete, cited Q&A, summaries, usage, grounding, user data isolation, input validation, and failure handling. This MVP implements a practical subset of those backend flows. The report's full design also includes embeddings, hybrid retrieval, a model call and citation validation; those are clearly marked as future work in this mini build.
