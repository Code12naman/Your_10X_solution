
import os, tempfile
from io import BytesIO
from docx import Document
from fastapi.testclient import TestClient
import app

def setup_function():
    global client, token, headers
    app.DB_PATH = os.path.join(tempfile.mkdtemp(), "test.db")
    app.request_times.clear()
    app.init_db()
    client = TestClient(app.app)
    client.post("/auth/register", json={"email":"naman@example.com","password":"student123"})
    r = client.post("/auth/token", json={"email":"naman@example.com","password":"student123"})
    token = r.json()["access_token"]
    headers = {"Authorization":"Bearer "+token}

def test_health():
    assert client.get("/health").json()["status"] == "ok"
def test_home_and_static_assets():
    page = client.get("/")
    assert page.status_code == 200
    assert '/static/styles.css' in page.text
    assert '/static/app.js' in page.text
    assert client.get("/static/styles.css").status_code == 200
    assert client.get("/static/app.js").status_code == 200
def test_register_duplicate():
    assert client.post("/auth/register", json={"email":"naman@example.com","password":"student123"}).status_code == 409
def test_login_wrong_password():
    assert client.post("/auth/token", json={"email":"naman@example.com","password":"wrongpass"}).status_code == 401
def test_upload_and_list():
    r=client.post("/documents",headers=headers,files={"file":("notes.txt","Python is a programming language. FastAPI builds APIs.","text/plain")})
    assert r.status_code==201 and r.json()["chunks_created"]>=1
    assert len(client.get("/documents",headers=headers).json()["documents"])==1

def make_text_pdf(text):
    content = f"BT /F1 12 Tf 72 720 Td ({text}) Tj ET".encode("ascii")
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        b"<< /Length " + str(len(content)).encode("ascii") + b" >>\nstream\n" + content + b"\nendstream",
    ]
    output = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for number, body in enumerate(objects, start=1):
        offsets.append(len(output))
        output.extend(f"{number} 0 obj\n".encode("ascii") + body + b"\nendobj\n")
    xref_offset = len(output)
    output.extend(f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode("ascii"))
    for offset in offsets[1:]:
        output.extend(f"{offset:010d} 00000 n \n".encode("ascii"))
    output.extend(
        f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref_offset}\n%%EOF\n".encode("ascii")
    )
    return bytes(output)

def make_docx(paragraph):
    document = Document()
    document.add_paragraph(paragraph)
    file_data = BytesIO()
    document.save(file_data)
    return file_data.getvalue()

def test_upload_pdf_extracts_text():
    pdf = make_text_pdf("Python is useful for building reliable applications")
    response = client.post("/documents", headers=headers, files={"file": ("notes.pdf", pdf, "application/pdf")})
    assert response.status_code == 201
    assert response.json()["page_count"] == 1
    answer = client.post("/ask", headers=headers, json={"question": "What is Python useful for?"}).json()
    assert answer["citations"] and "Python is useful" in answer["answer"]

def test_upload_docx_extracts_text():
    docx = make_docx("Python is useful for building reliable applications")
    response = client.post("/documents", headers=headers, files={"file": ("notes.docx", docx, "application/vnd.openxmlformats-officedocument.wordprocessingml.document")})
    assert response.status_code == 201
    answer = client.post("/ask", headers=headers, json={"question": "What is Python useful for?"}).json()
    assert answer["citations"] and "Python is useful" in answer["answer"]

def test_upload_rejects_invalid_document_formats():
    bad_pdf = client.post("/documents", headers=headers, files={"file": ("broken.pdf", b"not a pdf", "application/pdf")})
    unsupported_word = client.post("/documents", headers=headers, files={"file": ("old-format.doc", b"not supported", "application/msword")})
    assert bad_pdf.status_code == 422
    assert "valid PDF" in bad_pdf.json()["detail"]
    assert unsupported_word.status_code == 422
def test_ask_with_citation():
    client.post("/documents",headers=headers,files={"file":("notes.txt","Python is a programming language used for backend development.","text/plain")})
    d=client.post("/ask",headers=headers,json={"question":"What is Python used for?"}).json()
    assert d["citations"] and "Python" in d["answer"]
def test_unknown_answer():
    client.post("/documents",headers=headers,files={"file":("notes.txt","Python is a programming language.","text/plain")})
    d=client.post("/ask",headers=headers,json={"question":"What is the capital of Mars?"}).json()
    assert not d["citations"] and d["answer"] == "I couldn't find sufficient information about this in the selected document."

def test_duplicate_text_and_document_metadata():
    text = "Submission ID: 12345\nPython is used for APIs.\nPython is used for APIs.\nDownloaded on: 2026-01-01"
    uploaded = client.post("/documents", headers=headers, files={"file":("notes.txt",text,"text/plain")}).json()
    assert uploaded["page_count"] == 1
    assert uploaded["word_count"] >= 5
    listed = client.get("/documents", headers=headers).json()["documents"][0]
    assert listed["file_type"] == "TXT"
    assert listed["upload_status"] == "Processed"

def test_intent_aware_answers_use_selected_document_and_citations():
    document_text = (
        "Purpose: FixIt is an AI-powered civic issue reporting platform for residents.\n"
        "Project objective: The project aims to route reports to city departments.\n"
        "Projects\n"
        "FixIt – AI-Powered Civic Issue Reporting Platform\n"
        "CampusCart – Student Marketplace Application\n"
        "Skills\n"
        "Python, FastAPI, React, SQL\n"
        "Address: 42 Example Road, Example City, CA 94000.\n"
        "The application routes reports to the relevant city departments."
    )
    uploaded = client.post(
        "/documents", headers=headers,
        files={"file":("portfolio.txt",document_text,"text/plain")},
    ).json()
    unrelated = client.post(
        "/documents", headers=headers,
        files={"file":("other.txt","Address: 900 Unrelated Street, Other City.","text/plain")},
    ).json()

    overview = client.post("/ask", headers=headers, json={
        "question":"What is in the file?", "document_id":uploaded["document_id"],
    }).json()
    assert "Document Overview" in overview["answer"]
    assert "civic issue reporting platform" in overview["answer"]
    assert all(citation["document_id"] == uploaded["document_id"] for citation in overview["citations"])

    objective = client.post("/ask", headers=headers, json={
        "question":"What is the project objective?", "document_id":uploaded["document_id"],
    }).json()
    assert "project aims to route reports" in objective["answer"]
    assert "Projects Identified" not in objective["answer"]

    projects = client.post("/ask", headers=headers, json={
        "question":"What are the names of the projects?", "document_id":uploaded["document_id"],
    }).json()
    assert "FixIt – AI-Powered Civic Issue Reporting Platform" in projects["answer"]
    assert "CampusCart – Student Marketplace Application" in projects["answer"]
    assert "Example Road" not in projects["answer"]
    assert all(citation["document_id"] == uploaded["document_id"] for citation in projects["citations"])
    assert any("FixIt" in citation["excerpt"] for citation in projects["citations"])

    address = client.post("/ask", headers=headers, json={
        "question":"What is the address?", "document_id":uploaded["document_id"],
    }).json()
    assert "42 Example Road, Example City, CA 94000" in address["answer"]
    assert all(citation["document_id"] == uploaded["document_id"] for citation in address["citations"])
    assert unrelated["document_id"] not in [citation["document_id"] for citation in address["citations"]]

    skills = client.post("/ask", headers=headers, json={
        "question":"What are the skills?", "document_id":uploaded["document_id"],
    }).json()
    assert "Python, FastAPI, React, SQL" in skills["answer"]
    assert "42 Example Road" not in skills["answer"]

def test_selected_document_missing_information_has_exact_fallback():
    uploaded = client.post(
        "/documents", headers=headers,
        files={"file":("no-address.txt","The project builds a useful software platform.","text/plain")},
    ).json()
    response = client.post("/ask", headers=headers, json={
        "question":"What is the address?", "document_id":uploaded["document_id"],
    }).json()
    assert response["answer"] == "I couldn't find sufficient information about this in the selected document."
    assert response["citations"] == []

def test_intent_extraction_supports_legacy_flattened_chunks():
    uploaded = client.post(
        "/documents", headers=headers,
        files={"file":(
            "legacy.txt",
            "Projects FixIt \u2013 AI-Powered Civic Issue Reporting Platform. Skills Python, FastAPI, React.",
            "text/plain",
        )},
    ).json()
    project_answer = client.post("/ask", headers=headers, json={
        "question":"What are the names of the projects?", "document_id":uploaded["document_id"],
    }).json()["answer"]
    skills_answer = client.post("/ask", headers=headers, json={
        "question":"What are the skills?", "document_id":uploaded["document_id"],
    }).json()["answer"]
    assert "FixIt \u2013 AI-Powered Civic Issue Reporting Platform" in project_answer
    assert "Python, FastAPI, React" in skills_answer

def test_project_names_are_deduplicated_and_dates_removed():
    text = (
        "Projects\n"
        "FixIt | AI Powered Civic Issue Reporting Platform Nov. 2024 - Jan. 2025\n"
        "FixIt | AI Powered Civic Issue Reporting Platform Nov\n"
        "React.js, Node.js, Firebase\n"
        "• Built a full-stack web app for citizens.\n"
        "IdeaForge | Multi-Agent AI Idea Generation System Jan 2026 - Mar 2026"
    )
    projects = app.extract_project_names([{"document_id":1,"content":text}])
    names = [name for name, _ in projects]
    assert names.count(next(name for name in names if name.startswith("FixIt"))) == 1
    assert any(name.startswith("IdeaForge") for name in names)
    assert all("Nov" not in name for name in names)
    assert all("Built" not in name for name in names)

def test_document_switching_never_mixes_document_content():
    resume = client.post(
        "/documents", headers=headers,
        files={"file":("resume.txt","Projects\nFixIt - Civic Issue Reporting Platform.\nSkills\nPython and React.","text/plain")},
    ).json()
    cover = client.post(
        "/documents", headers=headers,
        files={"file":("cover-letter.txt","Dear Hiring Team. I am applying for the analyst role and bring four years of experience.","text/plain")},
    ).json()

    cover_overview = client.post("/ask", headers=headers, json={
        "question":"What is in the file?", "document_id":cover["document_id"],
    }).json()
    assert "Hiring Team" in cover_overview["answer"]
    assert "FixIt" not in cover_overview["answer"]
    assert all(citation["document_id"] == cover["document_id"] for citation in cover_overview["citations"])

    no_cover_projects = client.post("/ask", headers=headers, json={
        "question":"What are my projects?", "document_id":cover["document_id"],
    }).json()
    assert no_cover_projects["answer"] == "I couldn't find sufficient information about this in the selected document."
    resume_projects = client.post("/ask", headers=headers, json={
        "question":"What are my projects?", "document_id":resume["document_id"],
    }).json()
    assert "FixIt - Civic Issue Reporting Platform" in resume_projects["answer"]
    assert all(citation["document_id"] == resume["document_id"] for citation in resume_projects["citations"])

def test_ask_without_document_id_defaults_to_latest_owned_document():
    client.post(
        "/documents", headers=headers,
        files={"file":("older.txt","Address: 10 Old Street, Old City.","text/plain")},
    )
    latest = client.post(
        "/documents", headers=headers,
        files={"file":("latest.txt","The selected report describes project milestones.","text/plain")},
    ).json()
    response = client.post("/ask", headers=headers, json={"question":"What is the address?"}).json()
    assert response["document_id"] == latest["document_id"]
    assert response["answer"] == "I couldn't find sufficient information about this in the selected document."
    assert response["citations"] == []

def test_sections_contact_values_and_search_are_document_scoped():
    document = (
        "Contact\nEmail: intern@example.com\nPhone: +1 (555) 123-4567\n"
        "Experience\nSoftware Engineer at Example Corp from 2021 to 2024.\n"
        "Built React applications for internal teams.\n"
        "Project duration: 12 months.\n"
        "Education\nBachelor of Science in Computer Science.\n"
        "Technical Skills\nPython, FastAPI, React."
    )
    uploaded = client.post(
        "/documents", headers=headers,
        files={"file":("profile.txt",document,"text/plain")},
    ).json()
    email = client.post("/ask", headers=headers, json={
        "question":"What is the email address?", "document_id":uploaded["document_id"],
    }).json()
    assert "intern@example.com" in email["answer"]
    assert email["citations"][0]["document_id"] == uploaded["document_id"]

    experience = client.post("/ask", headers=headers, json={
        "question":"What is in the experience section?", "document_id":uploaded["document_id"],
    }).json()
    assert "Software Engineer" in experience["answer"]
    assert "Bachelor of Science" not in experience["answer"]

    education = client.post("/ask", headers=headers, json={
        "question":"Explain the education section.", "document_id":uploaded["document_id"],
    }).json()
    assert "Bachelor of Science" in education["answer"]
    assert "Software Engineer" not in education["answer"]

    phone = client.post("/ask", headers=headers, json={
        "question":"What is the phone number?", "document_id":uploaded["document_id"],
    }).json()
    assert "+1 (555) 123-4567" in phone["answer"]
    duration = client.post("/ask", headers=headers, json={
        "question":"What is the project duration?", "document_id":uploaded["document_id"],
    }).json()
    assert "12 months" in duration["answer"]
    qualification = client.post("/ask", headers=headers, json={
        "question":"What is the candidate's qualification?", "document_id":uploaded["document_id"],
    }).json()
    assert "Bachelor of Science" in qualification["answer"]

    search = client.post("/ask", headers=headers, json={
        "question":"Find all references to React.", "document_id":uploaded["document_id"],
    }).json()
    assert search["answer"].count("React") >= 2
    assert len(search["citations"]) == 1

def test_upload_markdown_and_reject_empty_or_corrupt_documents():
    markdown = client.post(
        "/documents", headers=headers,
        files={"file":("notes.md","# Overview\n\nA useful project summary.","text/markdown")},
    )
    empty = client.post("/documents", headers=headers, files={"file":("empty.txt",b"","text/plain")})
    broken_docx = client.post(
        "/documents", headers=headers,
        files={"file":("broken.docx",b"not a Word file","application/vnd.openxmlformats-officedocument.wordprocessingml.document")},
    )
    assert markdown.status_code == 201
    assert empty.status_code == 422
    assert "empty" in empty.json()["detail"].lower()
    assert broken_docx.status_code == 422

def test_comparison_returns_only_evidence_for_both_named_technologies():
    uploaded = client.post(
        "/documents", headers=headers,
        files={"file":(
            "comparison.txt",
            "React supports interactive dashboards. Vue is used for lightweight forms.",
            "text/plain",
        )},
    ).json()
    comparison = client.post("/ask", headers=headers, json={
        "question":"Compare React and Vue.", "document_id":uploaded["document_id"],
    }).json()
    assert "interactive dashboards" in comparison["answer"]
    assert "lightweight forms" in comparison["answer"]
    unsupported = client.post("/ask", headers=headers, json={
        "question":"Compare React and Angular.", "document_id":uploaded["document_id"],
    }).json()
    assert unsupported["answer"] == "I couldn't find sufficient information about this in the selected document."

def test_selected_document_id_cannot_be_used_by_another_user():
    uploaded = client.post(
        "/documents", headers=headers,
        files={"file":("private.txt","A private project document.","text/plain")},
    ).json()
    client.post("/auth/register", json={"email":"other@example.com","password":"student123"})
    other_token = client.post(
        "/auth/token", json={"email":"other@example.com","password":"student123"},
    ).json()["access_token"]
    response = client.post(
        "/ask",
        headers={"Authorization":"Bearer "+other_token},
        json={"question":"What is in the file?","document_id":uploaded["document_id"]},
    )
    assert response.status_code == 404

def test_document_cleaning_removes_metadata_but_keeps_content():
    text = (
        "Submission ID: 12345\n"
        "Downloaded on: 2026-01-01\n"
        "File size: 2.4 MB\n"
        "Turnitin Similarity Report\n"
        "Purpose: The report analyzes project outcomes.\n"
        "Purpose: The report analyzes project outcomes."
    )
    cleaned = app.clean_document_text(text)
    assert "Submission ID" not in cleaned
    assert "Downloaded on" not in cleaned
    assert "2.4 MB" not in cleaned
    assert "Turnitin" not in cleaned
    assert cleaned.count("Purpose: The report analyzes project outcomes.") == 1

def test_no_token_rejected():
    assert client.get("/documents").status_code==401
def test_delete_document():
    d=client.post("/documents",headers=headers,files={"file":("notes.txt","Some document content.","text/plain")}).json()
    assert client.delete(f"/documents/{d['document_id']}",headers=headers).status_code==204
    assert client.get("/documents",headers=headers).json()["documents"] == []
def test_summary():
    d=client.post("/documents",headers=headers,files={"file":("notes.txt","This is the first sentence. This is the second sentence.","text/plain")}).json()
    s=client.post("/summarize",headers=headers,json={"document_id":d["document_id"]})
    assert s.status_code==200 and s.json()["summary"]
def test_usage():
    client.post("/documents",headers=headers,files={"file":("notes.txt","A short document about APIs.","text/plain")})
    client.post("/ask",headers=headers,json={"question":"What is this about?"})
    u=client.get("/usage",headers=headers).json()
    assert u["questions_asked"]==1
def test_other_user_cannot_see_docs():
    client.post("/documents",headers=headers,files={"file":("private.txt","Private user document.","text/plain")})
    client.post("/auth/register",json={"email":"other@example.com","password":"student123"})
    t=client.post("/auth/token",json={"email":"other@example.com","password":"student123"}).json()["access_token"]
    other=client.get("/documents",headers={"Authorization":"Bearer "+t}).json()
    assert other["documents"]==[]
