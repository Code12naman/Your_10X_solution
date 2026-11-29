'use strict';

let token = '';
let selectedDoc = null;
let pendingUploadFile = null;

const $ = (id) => document.getElementById(id);
const authHeaders = () => ({ Authorization: `Bearer ${token}` });

async function request(url, options = {}) {
  const response = await fetch(url, options);
  if (response.status === 204) return {};
  let data = {};
  try {
    data = await response.json();
  } catch (error) {
    if (response.ok) throw new Error('The server returned an invalid response.');
  }
  if (!response.ok) {
    const detail = data.detail || data.message;
    throw new Error(detail || `Request failed (${response.status}). Please try again.`);
  }
  return data;
}

function showError(target, error) {
  $(target).textContent = error.message || 'Request failed. Please try again.';
  $(target).classList.add('error');
}

function setUploadStatus(message, state = 'info') {
  const status = $('uploadStatus');
  status.textContent = message;
  status.dataset.state = state;
}

function escapeHtml(value) {
  return String(value)
    .replaceAll('&', '&amp;')
    .replaceAll('<', '&lt;')
    .replaceAll('>', '&gt;')
    .replaceAll('"', '&quot;')
    .replaceAll("'", '&#039;');
}

function inlineMarkdown(value) {
  let html = escapeHtml(value);
  html = html.replace(/\*\*([^*]+)\*\*/g, '<strong>$1</strong>');
  html = html.replace(/`([^`]+)`/g, '<code>$1</code>');
  return html;
}

function renderMarkdown(markdown) {
  const lines = String(markdown || '').replace(/\r/g, '').split('\n');
  const output = [];
  let listType = null;
  let codeLines = null;

  const closeList = () => {
    if (listType) output.push(`</${listType}>`);
    listType = null;
  };

  lines.forEach((line) => {
    if (line.trim().startsWith('```')) {
      closeList();
      if (codeLines) {
        output.push(`<pre><code>${escapeHtml(codeLines.join('\n'))}</code></pre>`);
        codeLines = null;
      } else {
        codeLines = [];
      }
      return;
    }
    if (codeLines) {
      codeLines.push(line);
      return;
    }
    if (!line.trim()) {
      closeList();
      return;
    }
    const heading = line.match(/^(#{1,3})\s+(.+)$/);
    if (heading) {
      closeList();
      const level = heading[1].length;
      output.push(`<h${level}>${inlineMarkdown(heading[2])}</h${level}>`);
      return;
    }
    const bullet = line.match(/^[-*]\s+(.+)$/);
    if (bullet) {
      if (listType !== 'ul') {
        closeList();
        output.push('<ul>');
        listType = 'ul';
      }
      output.push(`<li>${inlineMarkdown(bullet[1])}</li>`);
      return;
    }
    const numbered = line.match(/^(\d+)\.\s+(.+)$/);
    if (numbered) {
      if (listType !== 'ol') {
        closeList();
        output.push('<ol>');
        listType = 'ol';
      }
      output.push(`<li>${inlineMarkdown(numbered[2])}</li>`);
      return;
    }
    closeList();
    output.push(`<p>${inlineMarkdown(line)}</p>`);
  });
  closeList();
  if (codeLines) output.push(`<pre><code>${escapeHtml(codeLines.join('\n'))}</code></pre>`);
  return output.join('');
}

async function authenticate(mode) {
  const target = $('authMsg');
  target.textContent = 'Please wait…';
  try {
    const data = await request(mode === 'register' ? '/auth/register' : '/auth/token', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ email: $('email').value, password: $('password').value }),
    });
    if (mode === 'login') {
      token = data.access_token;
      $('state').textContent = 'Signed in';
      target.textContent = 'Login successful. You can now manage and search your documents.';
      await loadDocs();
    } else {
      target.textContent = 'Account created. Now click Login.';
    }
  } catch (error) {
    showError('authMsg', error);
  }
}

async function uploadDocument() {
  const file = pendingUploadFile || $('file').files[0];
  if (!token) {
    setUploadStatus('Please log in before uploading a document.', 'error');
    return;
  }
  if (!file) {
    setUploadStatus('Choose a TXT, Markdown, PDF, or Word document first.', 'error');
    return;
  }
  if (file.size > 1_000_000) {
    setUploadStatus('The selected document is larger than the 1 MB upload limit.', 'error');
    return;
  }
  const button = $('uploadButton');
  button.disabled = true;
  button.textContent = 'Processing…';
  setUploadStatus(`Uploading and processing ${file.name}…`, 'loading');
  $('notice').textContent = 'Extracting text and preparing document…';
  const formData = new FormData();
  formData.append('file', file);
  try {
    const data = await request('/documents', {
      method: 'POST',
      headers: authHeaders(),
      body: formData,
    });
    selectedDoc = data.document_id;
    const successMessage = `Uploaded ${data.filename} · ${data.chunks_created} relevant chunks created.`;
    setUploadStatus(successMessage, 'success');
    $('notice').textContent = successMessage;
    pendingUploadFile = null;
    $('file').value = '';
    await loadDocs();
  } catch (error) {
    showError('notice', error);
    setUploadStatus(error.message || 'Upload failed. Please try again.', 'error');
  } finally {
    button.disabled = false;
    button.textContent = 'Upload document';
  }
}

$('file').addEventListener('change', () => {
  const file = $('file').files[0];
  pendingUploadFile = file || null;
  if (!file) {
    setUploadStatus('Sign in and choose a document to get started.');
    return;
  }
  const size = `${(file.size / 1024).toFixed(0)} KB`;
  setUploadStatus(`${file.name} selected · ${size}`, file.size > 1_000_000 ? 'error' : 'info');
});

const uploadDropzone = $('uploadDropzone');
uploadDropzone.addEventListener('dragover', (event) => {
  event.preventDefault();
  uploadDropzone.classList.add('is-dragover');
});
uploadDropzone.addEventListener('dragleave', (event) => {
  if (!uploadDropzone.contains(event.relatedTarget)) {
    uploadDropzone.classList.remove('is-dragover');
  }
});
uploadDropzone.addEventListener('drop', (event) => {
  event.preventDefault();
  uploadDropzone.classList.remove('is-dragover');
  const file = event.dataTransfer.files[0];
  if (!file) return;
  pendingUploadFile = file;
  $('file').value = '';
  const size = `${(file.size / 1024).toFixed(0)} KB`;
  setUploadStatus(`${file.name} selected · ${size}`, file.size > 1_000_000 ? 'error' : 'info');
});

function renderDocumentInfo(document) {
  const card = $('documentInfo');
  if (!document) {
    card.hidden = true;
    card.replaceChildren();
    return;
  }
  card.hidden = false;
  card.innerHTML = `
    <div class="document-info-icon" aria-hidden="true">${escapeHtml(document.file_type || 'FILE')}</div>
    <div class="document-info-details">
      <strong>${escapeHtml(document.filename)}</strong>
      <div>
        <span>${escapeHtml(document.file_type || 'Unknown')} file</span>
        <span>${Number(document.page_count || 1)} page${Number(document.page_count || 1) === 1 ? '' : 's'}</span>
        <span>${Number(document.word_count || 0).toLocaleString()} words</span>
        <span class="status-ready">${escapeHtml(document.upload_status || 'Processed')}</span>
      </div>
    </div>`;
}

async function loadDocs() {
  if (!token) {
    $('notice').textContent = 'Please log in to view your documents.';
    return;
  }
  try {
    const data = await request('/documents', { headers: authHeaders() });
    const documents = data.documents || [];
    const container = $('docs');
    container.replaceChildren();
    if (!selectedDoc && documents.length) selectedDoc = documents[0].id;

    documents.forEach((document) => {
      const row = documentElement('div', 'doc');
      const name = documentElement('span', 'doc-name');
      name.textContent = `${document.filename} · ${document.chunks} chunks`;

      const actions = documentElement('div', 'doc-actions');
      const select = documentElement('button', 'btn alt');
      select.type = 'button';
      select.textContent = selectedDoc === document.id ? 'Selected' : 'Select';
      select.setAttribute('aria-pressed', String(selectedDoc === document.id));
      select.addEventListener('click', () => {
        selectedDoc = document.id;
        renderDocumentInfo(document);
        $('docStatus').textContent = document.filename;
        loadDocs();
      });

      const remove = documentElement('button', 'btn alt');
      remove.type = 'button';
      remove.textContent = 'Delete';
      remove.setAttribute('aria-label', `Delete ${document.filename}`);
      remove.addEventListener('click', () => deleteDocument(document.id));
      actions.append(select, remove);
      row.append(name, actions);
      container.append(row);
    });

    if (selectedDoc && !documents.some((document) => document.id === selectedDoc)) selectedDoc = null;
    const selected = documents.find((document) => document.id === selectedDoc);
    if (selected) {
      $('docStatus').textContent = selected.filename;
      renderDocumentInfo(selected);
    } else {
      $('docStatus').textContent = documents.length
        ? `${documents.length} document(s) · select one to summarize`
        : 'Waiting for document';
      renderDocumentInfo(null);
    }
  } catch (error) {
    showError('notice', error);
  }
}

function documentElement(tag, className) {
  const element = document.createElement(tag);
  element.className = className;
  return element;
}

async function deleteDocument(documentId) {
  try {
    await request(`/documents/${documentId}`, { method: 'DELETE', headers: authHeaders() });
    if (selectedDoc === documentId) selectedDoc = null;
    $('notice').textContent = 'Document deleted.';
    await loadDocs();
  } catch (error) {
    showError('notice', error);
  }
}

function addMessage(text, who, citations = []) {
  const message = document.createElement('div');
  message.className = `msg ${who}`;
  if (who === 'bot') {
    const body = document.createElement('div');
    body.className = 'message-markdown';
    body.innerHTML = renderMarkdown(text);
    message.append(body);
  } else {
    message.textContent = text;
  }
  if (citations.length) {
    const sources = document.createElement('div');
    sources.className = 'source-cards';
    sources.innerHTML = '<div class="source-heading">Sources</div>';
    citations.forEach((item) => {
      const card = document.createElement('div');
      card.className = 'source-card';
      card.innerHTML = `<span>Document</span><strong>${escapeHtml(item.filename)}</strong><small>Page ${Number(item.page || 1)}</small>`;
      if (item.excerpt) {
        const excerpt = document.createElement('p');
        excerpt.className = 'source-excerpt';
        excerpt.textContent = item.excerpt;
        card.append(excerpt);
      }
      sources.append(card);
    });
    message.append(sources);
  }
  $('messages').append(message);
  $('messages').scrollTop = $('messages').scrollHeight;
  return message;
}

async function askQuestion(question) {
  const query = question.trim();
  if (!query) return;
  if (!token) {
    addMessage('Please log in before asking a question.', 'bot');
    return;
  }
  $('messages').querySelector('.welcome')?.remove();
  addMessage(query, 'user');
  $('question').value = '';
  const loading = addMessage('**Searching your documents…**', 'bot');
  const askButton = $('askButton');
  askButton.disabled = true;
  $('question').disabled = true;
  try {
    const data = await request('/ask', {
      method: 'POST',
      headers: { ...authHeaders(), 'Content-Type': 'application/json' },
      body: JSON.stringify({ question: query, document_id: selectedDoc }),
    });
    loading.remove();
    addMessage(data.answer, 'bot', data.citations);
  } catch (error) {
    loading.remove();
    addMessage(error.message, 'bot');
  } finally {
    askButton.disabled = false;
    $('question').disabled = false;
    $('question').focus();
  }
}

async function summarizeDocument() {
  if (!token || !selectedDoc) {
    addMessage('Please log in and select a document first.', 'bot');
    return;
  }
  $('messages').querySelector('.welcome')?.remove();
  const loading = addMessage('**Preparing document summary…**', 'bot');
  const summarizeButton = $('summarizeButton');
  summarizeButton.disabled = true;
  try {
    const data = await request('/summarize', {
      method: 'POST',
      headers: { ...authHeaders(), 'Content-Type': 'application/json' },
      body: JSON.stringify({ document_id: selectedDoc }),
    });
    loading.remove();
    addMessage(data.summary, 'bot', data.citations);
  } catch (error) {
    loading.remove();
    addMessage(error.message, 'bot');
  } finally {
    summarizeButton.disabled = false;
  }
}

async function loadUsage() {
  if (!token) {
    $('notice').textContent = 'Please log in to view your usage.';
    return;
  }
  try {
    const data = await request('/usage', { headers: authHeaders() });
    $('notice').textContent = `Usage: ${data.questions_asked} questions · ${data.recorded_requests} recorded requests · ${data.average_latency_ms} ms average latency.`;
  } catch (error) {
    showError('notice', error);
  }
}

$('registerButton').addEventListener('click', () => authenticate('register'));
$('loginButton').addEventListener('click', () => authenticate('login'));
$('uploadButton').addEventListener('click', uploadDocument);
$('refreshButton').addEventListener('click', loadDocs);
$('usageButton').addEventListener('click', loadUsage);
$('summarizeButton').addEventListener('click', summarizeDocument);
$('questionForm').addEventListener('submit', (event) => {
  event.preventDefault();
  askQuestion($('question').value);
});
