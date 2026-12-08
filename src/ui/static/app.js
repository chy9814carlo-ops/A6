import * as pdfjsLib from './vendor/pdfjs/pdf.min.mjs';

pdfjsLib.GlobalWorkerOptions.workerSrc = new URL(
  './vendor/pdfjs/pdf.worker.min.mjs',
  import.meta.url,
).href;

const PDF_OPTIONS = {
  cMapUrl: '/static/vendor/pdfjs/cmaps/',
  cMapPacked: true,
  standardFontDataUrl: '/static/vendor/pdfjs/standard_fonts/',
  wasmUrl: '/static/vendor/pdfjs/wasm/',
  iccUrl: '/static/vendor/pdfjs/iccs/',
};

const $ = (s, root = document) => root.querySelector(s);
const $$ = (s, root = document) => [...root.querySelectorAll(s)];

const FILES = {
  report_document: [],
  report_proposal: [],
  supporting_doc: [],
  report_history: [],
  result_file: [],
};

const DOC_FIELDS = ['report_document', 'report_proposal', 'supporting_doc', 'report_history'];

const state = {
  runId: null,
  mode: 'workflow',
  run: null,
  final: null,
  findings: [],
  documents: [],
  selected: null,
  selectedEvidenceIdx: 0,
  filter: 'all',
  activeDoc: null,
  activeView: 'document',
  images: null,
  mobileTab: 'document',
  preps: {},
  prepPromises: {},
  pdfs: {},
  pdfDoc: null,
  pdfKey: null,
  page: 1,
  pages: 0,
  renderTask: null,
  zoom: 'fit',
  highlight: null,
  runs: [],
  polling: null,
  elapsedT0: 0,
  thumbsVisible: window.innerWidth >= 1200,
  thumbObserver: null,
};

const DOC_LABELS = {
  report_final: 'Current report',
  supporting_doc: 'Supporting document',
  proposal: 'Proposal (reference)',
  history: 'Previous report',
};

const ROLE_BY_FILE = {
  report_final: 'report_final',
  report: 'report_final',
  current_report: 'report_final',
  supporting_doc: 'supporting_doc',
  supporting: 'supporting_doc',
  proposal: 'proposal',
  report_proposal: 'proposal',
  history: 'history',
  report_history: 'history',
};

/* ══════════════════════════════════════════════════════════
   Helpers
   ══════════════════════════════════════════════════════════ */

function esc(value) {
  const div = document.createElement('div');
  div.textContent = String(value ?? '');
  return div.innerHTML;
}

function fmtBytes(n) {
  n = Number(n) || 0;
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
  return `${(n / (1024 * 1024)).toFixed(1)} MB`;
}

function fmtSec(seconds) {
  seconds = Math.max(0, Number(seconds) || 0);
  if (seconds < 60) return `${Math.round(seconds)}s`;
  if (seconds < 3600) return `${Math.floor(seconds / 60)}m ${Math.round(seconds % 60)}s`;
  return `${Math.floor(seconds / 3600)}h ${Math.floor((seconds % 3600) / 60)}m`;
}

function fmtDateTime(epochSeconds) {
  if (!epochSeconds) return '';
  const d = new Date(epochSeconds * 1000);
  if (Number.isNaN(d.getTime())) return '';
  return d.toLocaleString(undefined, {
    day: '2-digit', month: 'short', year: 'numeric',
    hour: '2-digit', minute: '2-digit',
  });
}

function roleFromFile(file) {
  const key = String(file || '').trim().toLowerCase();
  if (ROLE_BY_FILE[key]) return ROLE_BY_FILE[key];
  const match = Object.keys(ROLE_BY_FILE).find((prefix) => key.startsWith(prefix));
  return match ? ROLE_BY_FILE[match] : key;
}

function docKey(role, index = 1) {
  return `${role}:${index}`;
}

function docForRole(role) {
  return state.documents.find((d) => d.role === role) || null;
}

function findingByIndex(index) {
  return state.findings.find((f) => f._index === index) || null;
}

function statusText(status) {
  const value = String(status || 'unknown').toLowerCase();
  return value.charAt(0).toUpperCase() + value.slice(1);
}

function showView(name) {
  $('#upload-view').classList.toggle('hidden', name !== 'upload');
  $('#progress-view').classList.toggle('hidden', name !== 'progress');
  $('#failure-view').classList.toggle('hidden', name !== 'failure');
  $('#result-view').classList.toggle('hidden', name !== 'result');
}

const MOBILE_BREAKPOINT = 1100;

function isMobile() {
  return window.innerWidth <= MOBILE_BREAKPOINT;
}

function setMobileTab(tab) {
  state.mobileTab = tab;
  updateMobileTabs();
}

function updateMobileTabs() {
  const mobile = isMobile();
  const tabs = $('#desk-tabs');
  if (!tabs) return;
  tabs.classList.toggle('hidden', !mobile);
  tabs.classList.toggle('desk-tabs', true);

  const panels = {
    document: $('.viewer'),
    findings: $('.index-panel'),
    detail: $('.evidence-panel'),
  };
  for (const [key, panel] of Object.entries(panels)) {
    if (!panel) continue;
    panel.classList.toggle('mobile-hidden', mobile && state.mobileTab !== key);
  }
  ['document', 'findings', 'detail'].forEach((key) => {
    const button = $(`#tab-${key}`);
    if (button) button.classList.toggle('is-active', state.mobileTab === key);
  });
}

$('#tab-document').addEventListener('click', () => setMobileTab('document'));
$('#tab-findings').addEventListener('click', () => setMobileTab('findings'));
$('#tab-detail').addEventListener('click', () => setMobileTab('detail'));

function showViewerStatus(message, sticky = false) {
  const el = $('#viewer-status');
  el.textContent = message || '';
  el.classList.toggle('hidden', !message);
  if (message && !sticky) {
    clearTimeout(showViewerStatus._timer);
    showViewerStatus._timer = setTimeout(() => el.classList.add('hidden'), 5000);
  }
}

/* ══════════════════════════════════════════════════════════
   Upload cards
   ══════════════════════════════════════════════════════════ */

$$('.doc-card').forEach((card) => {
  const field = card.dataset.field;
  const input = $('input[type="file"]', card);
  const multiple = card.dataset.multiple === 'true';

  card.addEventListener('click', (ev) => {
    if (ev.target.closest('.doc-remove')) return;
    input.click();
  });

  card.addEventListener('keydown', (ev) => {
    if (ev.key === 'Enter' || ev.key === ' ') {
      ev.preventDefault();
      input.click();
    }
  });

  input.addEventListener('change', () => setFiles(field, [...input.files], multiple));

  card.addEventListener('dragover', (ev) => {
    ev.preventDefault();
    card.classList.add('drag-over');
  });

  card.addEventListener('dragleave', (ev) => {
    ev.preventDefault();
    if (!card.contains(ev.relatedTarget)) card.classList.remove('drag-over');
  });

  card.addEventListener('drop', (ev) => {
    ev.preventDefault();
    card.classList.remove('drag-over');
    setFiles(field, [...(ev.dataTransfer?.files || [])], multiple);
  });

  $('.doc-remove', card).addEventListener('click', (ev) => {
    ev.stopPropagation();
    FILES[field] = [];
    input.value = '';
    renderCard(field);
  });

  renderCard(field);
});

function setFiles(field, files, multiple) {
  const isResult = field === 'result_file';
  const pattern = isResult ? /\.json$/i : /\.docx$/i;
  const message = isResult
    ? 'Only .json files are accepted for the workflow result.'
    : 'Only .docx files are accepted.';

  const accepted = files.filter((f) => pattern.test(f.name));
  if (accepted.length !== files.length) alert(message);
  const chosen = multiple ? accepted : accepted.slice(0, 1);
  FILES[field] = chosen;

  const card = $(`.doc-card[data-field="${field}"]`);
  const input = $('input[type="file"]', card);
  try {
    const dt = new DataTransfer();
    chosen.forEach((f) => dt.items.add(f));
    input.files = dt.files;
  } catch (_) { /* FormData is built from FILES */ }

  renderCard(field);
}

function renderCard(field) {
  const card = $(`.doc-card[data-field="${field}"]`);
  if (!card) return;
  const files = FILES[field] || [];
  const fileEl = $('.doc-file', card);
  const remove = $('.doc-remove', card);
  card.classList.toggle('has-files', files.length > 0);

  if (!files.length) {
    fileEl.textContent = card.dataset.placeholder || 'Drop .docx or choose a file';
    remove.classList.add('hidden');
    return;
  }

  remove.classList.remove('hidden');
  if (files.length === 1) {
    fileEl.textContent = `${files[0].name} · ${fmtBytes(files[0].size)}`;
    fileEl.title = files[0].name;
  } else {
    const size = files.reduce((sum, f) => sum + f.size, 0);
    fileEl.textContent = `${files.length} files · ${fmtBytes(size)}`;
    fileEl.title = files.map((f) => f.name).join('\n');
  }
}

function setMode(mode) {
  state.mode = mode;
  const isImport = mode === 'import';

  $('#mode-workflow').classList.toggle('is-active', !isImport);
  $('#mode-import').classList.toggle('is-active', isImport);
  $('#mode-workflow').setAttribute('aria-selected', String(!isImport));
  $('#mode-import').setAttribute('aria-selected', String(isImport));

  $('#import-row').classList.toggle('hidden', !isImport);
  $('#output-wrap').classList.toggle('hidden', isImport);
  $('#submit-btn').textContent = isImport ? 'Import result →' : 'Submit for review →';
  $('#intake-description').textContent = isImport
    ? 'Load a saved final.json or Dify response.json with the documents you want to inspect. Dify will not run.'
    : 'One current report is required. Proposal, previous reports and supporting documents help the review.';

  const flag = $('#report-flag');
  flag.textContent = isImport ? 'Optional' : 'Required';
  flag.classList.toggle('optional-flag', isImport);

  const reportCard = $('.doc-card[data-field="report_document"]');
  if (reportCard) reportCard.classList.toggle('intake-current', !isImport);
}

$('#mode-workflow').addEventListener('click', () => setMode('workflow'));
$('#mode-import').addEventListener('click', () => setMode('import'));

$('#upload-form').addEventListener('submit', async (ev) => {
  ev.preventDefault();

  if (state.mode === 'workflow' && !FILES.report_document.length) {
    alert('Please add the Current Report.');
    return;
  }

  const hasMatch = (field, re) => (FILES[field] || []).some((f) => re.test(f.name));
  const warnings = [];
  if (hasMatch('report_history', /support|evidence|photo/i)) {
    warnings.push('Previous reports contains a file that looks like a supporting document.');
  }
  if (hasMatch('supporting_doc', /operational report|previous|history/i)) {
    warnings.push('Supporting document contains a file that looks like an operational report.');
  }
  if (hasMatch('report_document', /support|evidence|proposal|agreement/i)) {
    warnings.push('Current report contains a file that looks like a supporting document or proposal.');
  }
  if (warnings.length && !confirm(`${warnings.join('\n')}\n\nSubmit anyway?`)) {
    return;
  }

  if (state.mode === 'import') {
    if (!FILES.result_file.length) {
      alert('Please add final.json or response.json.');
      return;
    }
    const fd = new FormData();
    DOC_FIELDS.forEach((field) => {
      (FILES[field] || []).forEach((f) => fd.append(field, f, f.name));
    });
    const resultFile = FILES.result_file[0];
    fd.append('result_file', resultFile, resultFile.name);

    try {
      const resp = await fetch('/api/runs/import', {method: 'POST', body: fd});
      if (!resp.ok) throw new Error(await resp.text());
      const data = await resp.json();
      state.runId = data.run_id;
      await openRun(data.run_id);
      loadRuns();
    } catch (err) {
      alert(`Import failed: ${err.message}`);
    }
    return;
  }

  const fd = new FormData();
  DOC_FIELDS.forEach((field) => {
    (FILES[field] || []).forEach((f) => fd.append(field, f, f.name));
  });
  fd.append('output_mode', $('#output-mode').value);

  try {
    const resp = await fetch('/api/runs', {method: 'POST', body: fd});
    if (!resp.ok) throw new Error(await resp.text());
    const data = await resp.json();
    state.runId = data.run_id;
    state.elapsedT0 = Date.now();
    $('#files-summary').innerHTML = DOC_FIELDS
      .flatMap((field) => FILES[field])
      .map((f) => `<li>${esc(f.name)}</li>`)
      .join('');
    showView('progress');
    startPolling();
    loadRuns();
  } catch (err) {
    alert(`Submit failed: ${err.message}`);
  }
});

/* ══════════════════════════════════════════════════════════
   Progress / polling
   ══════════════════════════════════════════════════════════ */

function startPolling() {
  stopPolling();
  pollRun();
  state.polling = setInterval(pollRun, 2000);
}

function stopPolling() {
  clearInterval(state.polling);
  state.polling = null;
}

async function pollRun() {
  if (!state.runId) return;
  try {
    const resp = await fetch(`/api/runs/${state.runId}`);
    if (!resp.ok) {
      if (resp.status === 404) stopPolling();
      return;
    }
    const data = await resp.json();
    state.run = data;
    renderProgress(data);
    if (['completed', 'failed', 'cancelled'].includes(data.status)) {
      stopPolling();
      openRun(state.runId);
    }
  } catch (_) { /* keep polling */ }
}

function renderProgress(data) {
  const st = String(data.status || 'pending').toLowerCase();
  const badge = $('#phase-badge');
  badge.textContent = statusText(st);
  badge.className = `phase phase-${st}`;

  const elapsed = data.elapsed_sec ?? (Date.now() - state.elapsedT0) / 1000;
  $('#elapsed-text').textContent = fmtSec(elapsed);
  $('#status-text').textContent = data.hint || '';
  $('#stop-btn').classList.toggle('hidden', !['pending', 'uploading', 'running', 'parsing'].includes(st));
}

$('#stop-btn').addEventListener('click', async () => {
  if (!state.runId) return;
  await fetch(`/api/runs/${state.runId}/cancel`, {method: 'POST'}).catch(() => {});
  stopPolling();
});

$('#progress-back').addEventListener('click', () => {
  stopPolling();
  showView('upload');
  loadRuns();
});

$('#failure-back').addEventListener('click', () => {
  stopPolling();
  showView('upload');
  loadRuns();
});

$('#failure-runs').addEventListener('click', openDrawer);

/* ══════════════════════════════════════════════════════════
   Run history
   ══════════════════════════════════════════════════════════ */

async function loadRuns() {
  try {
    const resp = await fetch('/api/history?limit=40');
    if (!resp.ok) return;
    const data = await resp.json();
    state.runs = data.runs || [];
    renderRuns();
  } catch (_) { /* ignore */ }
}

function renderRuns() {
  renderRunsInto($('#runs-list'));
  renderRunsInto($('#drawer-runs-list'));
}

function renderRunsInto(list) {
  if (!list) return;
  if (!state.runs.length) {
    list.innerHTML = '<li class="empty-state">No runs yet.</li>';
    return;
  }
  list.innerHTML = state.runs.map((r) => {
    const active = r.run_id === state.runId ? ' is-active' : '';
    const findings = Number(r.finding_count || 0) || 0;
    const docs = Number(r.doc_count ?? 0) || 0;
    const status = String(r.status || 'unknown').toLowerCase();
    const imported = r.source === 'import';
    const busy = ['pending', 'uploading', 'running', 'parsing'].includes(status);
    const statusLabel = imported ? 'Imported' : statusText(status);
    const statusClass = imported ? 'status-completed' : `status-${status}`;
    const attempt = Math.max(1, Number(r.attempt) || 1);
    const requestUuid = String(r.request_uuid || '');
    const shortUuid = requestUuid.slice(0, 8);
    const d = new Date((r.created_at || 0) * 1000);
    const date = Number.isNaN(d.getTime())
      ? '—'
      : d.toLocaleDateString(undefined, {day: '2-digit', month: 'short', year: 'numeric'});
    const time = Number.isNaN(d.getTime())
      ? ''
      : d.toLocaleTimeString(undefined, {hour: '2-digit', minute: '2-digit'});
    const uuidMeta = requestUuid
      ? ` · <span class="run-uuid" title="${esc(requestUuid)}">UUID ${esc(shortUuid)}</span>`
      : '';
    const attemptMeta = attempt > 1 ? ` · attempt ${attempt}` : '';
    const requeueTitle = imported
      ? 'Imported results cannot be requeued'
      : busy
        ? 'This attempt is still running'
        : docs === 0
          ? 'No stored documents to requeue'
          : 'Requeue request';
    const requeueButton = imported
      ? '<span class="run-action-spacer"></span>'
      : `<button type="button" class="run-requeue" data-requeue="${esc(r.run_id)}" title="${esc(requeueTitle)}" aria-label="Requeue request"${busy || docs === 0 ? ' disabled' : ''}>&#8635;</button>`;
    return `<li class="run-item${active}" data-run="${esc(r.run_id)}">
      <button type="button" class="run-open" data-run="${esc(r.run_id)}">
        <span class="run-date mono">${esc(date)}, ${esc(time)}</span>
        <span class="run-line">
          <span class="run-status ${esc(statusClass)}">${esc(statusLabel)}</span>
          <span class="run-count">${findings} finding${findings === 1 ? '' : 's'}</span>
        </span>
        <span class="run-meta">${docs} document${docs === 1 ? '' : 's'}${uuidMeta}${attemptMeta}</span>
      </button>
      ${requeueButton}
      <button type="button" class="run-delete" data-delete="${esc(r.run_id)}" title="Delete run">×</button>
    </li>`;
  }).join('');
}

document.addEventListener('click', (ev) => {
  const open = ev.target.closest('.run-open');
  if (open && open.dataset.run) {
    openRun(open.dataset.run);
    return;
  }
  const requeue = ev.target.closest('.run-requeue');
  if (requeue && requeue.dataset.requeue) {
    requeueRun(requeue.dataset.requeue, requeue);
    return;
  }
  const del = ev.target.closest('.run-delete');
  if (del && del.dataset.delete) {
    deleteRun(del.dataset.delete);
  }
});

async function requeueRun(runId, btn) {
  if (!confirm(
    `Requeue request ${runId}?\n\nA new attempt will start. The current result will stay available.`,
  )) return;

  if (btn) btn.disabled = true;
  try {
    const resp = await fetch(`/api/runs/${runId}/requeue`, {method: 'POST'});
    if (!resp.ok) {
      alert(await resp.text());
      return;
    }
    const data = await resp.json();
    await loadRuns();
    await openRun(data.run_id);
  } finally {
    if (btn && btn.isConnected) btn.disabled = false;
  }
}

async function deleteRun(runId) {
  if (!confirm(`Delete run ${runId} and all its stored documents?`)) return;
  const resp = await fetch(`/api/runs/${runId}`, {method: 'DELETE'});
  if (!resp.ok) { alert(await resp.text()); return; }
  if (state.runId === runId) resetToUpload();
  await loadRuns();
}

async function clearRuns() {
  if (!confirm('Delete all runs and all stored documents?')) return;
  const resp = await fetch('/api/history', {method: 'DELETE'});
  if (!resp.ok) { alert(await resp.text()); return; }
  resetToUpload();
  await loadRuns();
}

$('#refresh-runs').addEventListener('click', loadRuns);
$('#clear-runs').addEventListener('click', clearRuns);
$('#drawer-clear-runs').addEventListener('click', clearRuns);
$('#runs-toggle').addEventListener('click', openDrawer);
$('#drawer-close').addEventListener('click', closeDrawer);
$('#drawer-backdrop').addEventListener('click', closeDrawer);

function openDrawer() {
  $('#runs-drawer').classList.remove('hidden');
}
function closeDrawer() {
  $('#runs-drawer').classList.add('hidden');
}

/* ══════════════════════════════════════════════════════════
   Open run / result rendering
   ══════════════════════════════════════════════════════════ */

async function openRun(runId, findingIndex = null) {
  state.runId = runId;
  closeDrawer();

  const resp = await fetch(`/api/runs/${runId}`);
  if (!resp.ok) { alert(await resp.text()); return; }
  const data = await resp.json();
  state.run = data;
  state.final = data.final || null;
  state.documents = data.documents || [];
  state.findings = (state.final?.findings || [])
    .filter((f) => f && typeof f === 'object')
    .map((f, i) => ({...f, _index: i}));
  state.preps = {};
  state.prepPromises = {};
  state.pdfs = {};
  state.pdfDoc = null;
  state.pdfKey = null;
  state.page = 1;
  state.pages = 0;
  state.selected = null;
  state.selectedEvidenceIdx = 0;
  state.highlight = null;
  state.activeDoc = null;
  state.activeView = 'document';
  state.images = null;
  state.mobileTab = 'document';

  renderRuns();
  updateMobileTabs();

  if (['pending', 'uploading', 'running', 'parsing'].includes(data.status)) {
    state.elapsedT0 = Date.now() - (Number(data.elapsed_sec) || 0) * 1000;
    showView('progress');
    renderProgress(data);
    startPolling();
    return;
  }

  if (!data.final) {
    showView('failure');
    renderFailure(data);
    return;
  }

  showView('result');
  renderResultHeader(data);
  renderSummary(data);
  renderDocTabs();
  renderFindings();
  prefetchFindingPreps();
  updateThumbsVisibility();
  updateMobileTabs();
  loadImages();

  if (state.findings.length) {
    const wanted = findingIndex == null ? null : Number(findingIndex);
    const first = (wanted != null && findingByIndex(wanted)) ||
      state.findings.find((f) => f.severity === 'error') || state.findings[0];
    selectFinding(first._index);
  } else {
    $('#finding-detail').innerHTML = '<div class="empty-state">No findings in this run.</div>';
    if (state.documents.length) {
      const doc = state.documents[0];
      openDocument(doc.role, doc.index || 1, 1);
    } else {
      showViewerStatus('No stored documents for this run.', true);
    }
  }
}

function renderFailure(data) {
  const workflow = data._workflow || {};
  const result = data.result || {};
  const meta = data.meta || {};
  const runStatus = String(data.status || workflow.status || 'failed').toLowerCase();
  const cancelled = runStatus === 'cancelled';
  const errorValue = (
    workflow.error
    || data.workflow_error
    || result.workflow_error
    || result.parse_error
    || meta.error
    || data.detail
    || data.error
    || ''
  );
  const errorText = typeof errorValue === 'string'
    ? errorValue.trim()
    : (errorValue == null ? '' : JSON.stringify(errorValue, null, 2));

  $('#failure-title').textContent = cancelled
    ? 'Request cancelled before a result was produced'
    : 'Workflow could not process this request';

  let message = 'The workflow returned no usable result.';
  const errorLines = errorText
    .split(/\r?\n/)
    .map((line) => line.trim())
    .filter(Boolean);
  const errorSummary = (
    errorLines.filter((line) => /(?:Error|Exception):/.test(line)).slice(-1)[0]
    || errorLines[errorLines.length - 1]
    || ''
  );
  if (cancelled) {
    message = 'The run was cancelled before the workflow returned a usable result.';
  } else if (errorSummary && errorSummary.length <= 260) {
    message = errorSummary;
  } else if (errorText) {
    message = 'The workflow ended with an error. See the technical details below.';
  }
  $('#failure-message').textContent = message;

  const details = $('#failure-details');
  const trace = $('#failure-trace');
  trace.textContent = errorText;
  details.open = false;
  details.classList.toggle('hidden', !errorText);

  const docs = data.documents || [];
  const requestUuid = String(data.request_uuid || '');
  const attempt = Math.max(1, Number(data.attempt) || 1);
  const metaRows = [
    ['Run ID', data.run_id || '—', true],
    ['Request UUID', requestUuid || '—', true],
    ['Attempt', String(attempt), false],
    ['Status', cancelled ? 'Cancelled' : 'Failed', false],
    ['Started', fmtDateTime(data.created_at), false],
    ['Documents', String(docs.length), false],
  ];
  $('#failure-meta').innerHTML = metaRows.map(([label, value, mono]) => (
    `<div><dt>${esc(label)}</dt><dd${mono ? ' class="mono"' : ''}>${esc(value)}</dd></div>`
  )).join('');

  $('#failure-response').href =
    `/api/runs/${encodeURIComponent(data.run_id)}/download?artifact=response.json`;
  $('#failure-response').classList.toggle('hidden', data.has_response === false);

  const docList = $('#failure-docs');
  if (!docs.length) {
    docList.innerHTML = '<p class="muted">No original documents are stored for this run.</p>';
  } else {
    docList.innerHTML = `<h3>Uploaded documents</h3><ul>${docs.map((doc) => {
      const role = String(doc.role || 'document');
      const index = Number(doc.index || 1);
      const label = role === 'history'
        ? `${DOC_LABELS.history} ${index}`
        : (DOC_LABELS[role] || role);
      const name = doc.filename || label;
      return `<li>
        <span class="failure-doc-name">${esc(name)} <span class="failure-doc-role">${esc(label)}</span></span>
        <a class="text-action" href="/api/runs/${encodeURIComponent(data.run_id)}/documents/${encodeURIComponent(role)}/original?index=${index}" download>Download</a>
      </li>`;
    }).join('')}</ul>`;
  }

  const btn = $('#failure-requeue');
  const imported = data.source === 'import';
  const busy = ['pending', 'uploading', 'running', 'parsing'].includes(runStatus);
  btn.disabled = imported || busy || docs.length === 0;
  btn.title = imported
    ? 'Imported results cannot be requeued'
    : busy
      ? 'This attempt is still running'
      : docs.length === 0
        ? 'No stored documents to requeue'
        : '';
  btn.onclick = () => requeueRun(data.run_id, btn);
}

function renderResultHeader(data) {
  const when = fmtDateTime(data.created_at);
  const run = state.final?.report_id || data.run_id;
  $('#case-kicker').textContent = data.source === 'import'
    ? 'Imported workflow result (debug)'
    : 'Operational report review';
  $('#result-title').innerHTML =
    `<span class="case-id">${esc(run)}</span>` +
    `<span class="case-when">${esc(when)}</span>`;

  const meta = [];
  meta.push(`<span>${state.findings.length} finding${state.findings.length === 1 ? '' : 's'}</span>`);
  if (state.documents.length) {
    meta.push(`<span>${state.documents.length} document${state.documents.length === 1 ? '' : 's'}</span>`);
  }
  const requestUuid = String(data.request_uuid || '');
  if (requestUuid) {
    meta.push(`<span class="mono" title="${esc(requestUuid)}">UUID ${esc(requestUuid.slice(0, 8))}</span>`);
  }
  const attempt = Math.max(1, Number(data.attempt) || 1);
  if (attempt > 1) {
    meta.push(`<span>Attempt ${attempt}</span>`);
  }

  $('#overall-badges').innerHTML =
    `<div class="case-meta">${meta.join('')}</div>`;
}

function renderSummary(data) {
  const final = state.final;
  const iso = final?.data?.iso_output?.value || final?.iso_output?.value || '';

  if (iso) {
    $('#iso-output').innerHTML = renderMarkdown(iso);
  } else if (final) {
    const lines = (final.summary_lines || []).map((l) => `<li>${esc(l)}</li>`).join('');
    $('#iso-output').innerHTML = lines
      ? `<ul class="plain-list">${lines}</ul>`
      : '<p class="muted">No ISO summary in this output.</p>';
  } else {
    $('#iso-output').innerHTML = '<p class="muted">Loading raw output…</p>';
    fetch(`/api/runs/${state.runId}/download?artifact=output.txt`)
      .then((r) => (r.ok ? r.text() : ''))
      .then((text) => {
        $('#iso-output').innerHTML = text
          ? `<pre class="raw-output">${esc(text)}</pre>`
          : '<p class="muted">No readable output was stored for this run.</p>';
      })
      .catch(() => {});
  }

  const kpis = final?.kpi_results || [];
  $('#kpi-summary').innerHTML = kpis.length
    ? `<table class="cover-table"><tbody>${kpis.map((k) => `<tr>
        <td><span class="mono">${esc(k.kpi_id)}</span> ${esc(k.label || '')}</td>
        <td class="num">${esc(k.target ?? '–')} → ${esc(k.actual ?? '–')}</td>
        <td>${esc(k.achievement || '')}</td>
      </tr>`).join('')}</tbody></table>`
    : '<p class="muted">No KPI data.</p>';

  const milestones = final?.milestone_results || [];
  $('#milestone-summary').innerHTML = milestones.length
    ? `<table class="cover-table"><tbody>${milestones.map((m) => `<tr>
        <td class="mono">#${esc(m.milestone_no)}</td>
        <td>${esc(m.activity || '')}</td>
        <td>${esc(m.result || m.status || '')}</td>
      </tr>`).join('')}</tbody></table>`
    : '<p class="muted">No milestone data.</p>';

  const nv = final?.coverage?.not_verified || [];
  $('#not-verified').innerHTML = nv.length
    ? `<ul class="plain-list">${nv.map((v) => `<li>${esc(v)}</li>`).join('')}</ul>`
    : '<p class="muted">None.</p>';

  if (!final && data.status === 'failed') {
    $('#iso-output').innerHTML = `<p class="muted">${esc(data.detail || 'The run failed before a result was produced.')}</p>`;
  }
}

function renderMarkdown(md) {
  const lines = String(md || '').split(/\r?\n/);
  let html = '';
  let inList = false;
  const closeList = () => { if (inList) { html += '</ul>'; inList = false; } };
  const inline = (text) =>
    esc(text)
      .replace(/\*\*(.+?)\*\*/g, '<strong>$1</strong>')
      .replace(/`([^`]+)`/g, '<code>$1</code>');

  for (const raw of lines) {
    const line = raw.trim();
    if (!line) { closeList(); continue; }
    if (/^-{3,}$/.test(line)) { closeList(); html += '<hr>'; continue; }
    if (line.startsWith('- ')) {
      if (!inList) { html += '<ul>'; inList = true; }
      html += `<li>${inline(line.slice(2))}</li>`;
      continue;
    }
    closeList();
    if (/^\*\*.+\*\*$/.test(line)) {
      html += `<h4>${inline(line.slice(2, -2))}</h4>`;
      continue;
    }
    html += `<p>${inline(line)}</p>`;
  }
  closeList();
  return html;
}

/* ══════════════════════════════════════════════════════════
   Findings
   ══════════════════════════════════════════════════════════ */

function locKind(loc) {
  if (!loc?.page) return 'not located';
  const mode = loc.highlight_mode || (loc.match_status === 'section' ? 'section' : 'line');
  const status = loc.match_status || loc.status || '';
  if (mode === 'sentence') {
    const base = (loc.value_rects || []).length ? 'sentence + value' : 'sentence';
    if (status && status !== 'exact') return `${base} · ${status}`;
    return base;
  }
  if (mode === 'value') return 'exact value';
  if (mode === 'cell') return 'cell';
  if (status === 'section') return 'section';
  if (status === 'approximate') return 'approx';
  if (status === 'fuzzy') return 'fuzzy';
  if (status === 'token') return 'token';
  if (status === 'compact') return 'compact';
  if (status === 'exact') return 'exact';
  return 'line';
}

function locLabel(loc) {
  if (!loc?.page) return 'not located';
  const extra = loc.multi_page ? ' · multi-page' : (loc.split_across_cells ? ' · cross-cell' : '');
  return `p. ${loc.page} · ${locKind(loc)}${extra}`;
}

function primaryRoleForFinding(f) {
  return roleFromFile((f?.evidence || [])[0]?.file) || 'other';
}

function sectionLabelForFinding(f) {
  const ev = (f?.evidence || [])[0];
  return String(ev?.section || f?.subject || f?.kpi_id || '').trim();
}

function buildRuleGroups(findings) {
  const byDoc = new Map();
  for (const f of findings) {
    const role = primaryRoleForFinding(f);
    if (!byDoc.has(role)) byDoc.set(role, new Map());
    const byCheck = byDoc.get(role);
    const checkKey = String(f.check || '—').trim().toUpperCase();
    if (!byCheck.has(checkKey)) {
      byCheck.set(checkKey, {
        role,
        check: f.check || '—',
        checkKey,
        severity: f.severity || 'warning',
        items: [],
      });
    }
    const grp = byCheck.get(checkKey);
    if (f.severity === 'error') grp.severity = 'error';
    grp.items.push(f);
  }
  return byDoc;
}

function groupForFinding(finding) {
  if (!finding) return null;
  const role = primaryRoleForFinding(finding);
  const checkKey = String(finding.check || '—').trim().toUpperCase();
  const visible = state.findings.filter((f) =>
    state.filter === 'all' ? true : f.severity === state.filter,
  );
  const items = visible.filter(
    (f) =>
      primaryRoleForFinding(f) === role &&
      String(f.check || '—').trim().toUpperCase() === checkKey,
  );
  if (!items.length) return {role, check: finding.check || '—', checkKey, severity: finding.severity || 'warning', items: [finding]};
  return {
    role,
    check: finding.check || '—',
    checkKey,
    severity: items.some((x) => x.severity === 'error') ? 'error' : (finding.severity || 'warning'),
    items,
  };
}

function renderFindings() {
  const list = $('#findings-list');
  if (!list) return;
  const visible = state.findings.filter((f) =>
    state.filter === 'all' ? true : f.severity === state.filter,
  );

  if (!visible.length) {
    list.innerHTML = '<li class="empty-state">No findings for this filter.</li>';
    return;
  }

  const byDoc = buildRuleGroups(visible);
  const order = ['report_final', 'supporting_doc', 'proposal', 'history', 'other'];
  let html = '';
  let seq = 0;
  for (const role of order) {
    const byCheck = byDoc.get(role);
    if (!byCheck?.size) continue;
    html += `<li class="finding-group">${esc(DOC_LABELS[role] || 'Other')}</li>`;
    for (const grp of byCheck.values()) {
      const primary = grp.items[0];
      const count = grp.items.length;
      const active = grp.items.some((item) => item._index === state.selected) ? ' is-active' : '';
      const sev = `sev-${esc(grp.severity || 'warning')}`;
      const sevLabel = grp.severity === 'error' ? 'Error' : 'Warning';
      const countBadge = count > 1
        ? `<span class="finding-count mono">${count} sections</span>`
        : '';
      const sectionNames = count > 1
        ? [...new Set(grp.items.map(sectionLabelForFinding).filter(Boolean))]
        : [];
      const preview = sectionNames.length
        ? `<span class="finding-sections">${esc(sectionNames.join(' · '))}</span>`
        : '';
      html += `<li>
        <button type="button" class="finding-item ${sev}${active}" data-finding="${primary._index}">
          <span class="finding-no mono">${String(++seq).padStart(2, '0')}</span>
          <span class="finding-main">
            <span class="finding-top">
              <span class="finding-check-wrap">
                <span class="finding-check">${esc(grp.check)}</span>
                ${countBadge}
              </span>
              <span class="finding-sev">${esc(sevLabel)}</span>
            </span>
            <span class="finding-msg">${esc(primary.message || '')}</span>
            ${preview}
          </span>
        </button>
      </li>`;
    }
  }
  list.innerHTML = html;
}

$('#findings-list').addEventListener('click', (ev) => {
  const btn = ev.target.closest('.finding-item');
  if (btn) selectFinding(Number(btn.dataset.finding));
});

$('#finding-filter').addEventListener('change', () => {
  state.filter = $('#finding-filter').value;
  renderFindings();
});

function locationFor(finding) {
  if (!finding) return null;
  const ev = (finding.evidence || [])[0];
  return locationForRole(finding, roleFromFile(ev?.file));
}

function locationForRole(finding, role, evidenceIdx = null) {
  if (!finding || !role) return null;
  const doc = docForRole(role);
  if (!doc) return null;
  const prep = state.preps[docKey(role, doc.index || 1)];
  const loc = (prep?.findings || []).find((x) => x.finding_index === finding._index) || null;
  if (!loc) return null;
  if (evidenceIdx != null && Array.isArray(loc.evidence_locations)) {
    const exact = loc.evidence_locations.find((x) => x.evidence_index === evidenceIdx);
    if (exact) return exact;
  }
  return loc;
}

function prepKeyForFinding(finding) {
  const ev = (finding.evidence || [])[0];
  const role = roleFromFile(ev?.file);
  const doc = docForRole(role);
  return doc ? docKey(role, doc.index || 1) : null;
}

function prefetchFindingPreps() {
  const seen = new Set();
  for (const finding of state.findings) {
    for (const ev of finding.evidence || []) {
      const role = roleFromFile(ev?.file);
      if (!role || role === 'proposal' || seen.has(role)) continue;
      const doc = docForRole(role);
      if (!doc) continue;
      seen.add(role);
      ensurePrep(role, doc.index || 1);
    }
  }
}

async function ensurePrep(role, index = 1) {
  const key = docKey(role, index);
  if (state.preps[key] && !state.preps[key].error) return state.preps[key];
  if (state.prepPromises[key]) return state.prepPromises[key];

  state.prepPromises[key] = (async () => {
    try {
      const resp = await fetch(`/api/runs/${state.runId}/documents/${role}/prep?index=${index}`);
      if (!resp.ok) throw new Error((await resp.text()).slice(0, 300));
      state.preps[key] = await resp.json();
    } catch (err) {
      state.preps[key] = {role, index, pages: 0, findings: [], headings: [], error: String(err.message || err)};
    }
    renderFindings();
    if (state.activeDoc && docKey(role, index) === docKey(state.activeDoc.role, state.activeDoc.index)) {
      buildThumbnails();
    }
    if (state.selected != null) {
      const current = findingByIndex(state.selected);
      if (current) renderDetail(current, locationFor(current));
    }
    return state.preps[key];
  })();

  try {
    return await state.prepPromises[key];
  } finally {
    delete state.prepPromises[key];
  }
}

async function selectFinding(index) {
  state.selected = index;
  state.selectedEvidenceIdx = 0;
  renderFindings();
  if (isMobile()) setMobileTab('document');
  const finding = findingByIndex(index);
  if (!finding) return;

  const ev = (finding.evidence || [])[0];
  const role = roleFromFile(ev?.file);
  const doc = docForRole(role);

  if (role === 'proposal') {
    showDocumentView();
    renderDetail(finding, null, 'Proposal page hidden');
    showViewerStatus('Proposal pages are hidden; this finding comes from the contract reference.', true);
    return;
  }

  if (!doc) {
    showDocumentView();
    renderDetail(finding, null, 'No stored document');
    showViewerStatus('Original document is not stored for this run.', true);
    return;
  }

  renderDetail(finding, null, 'Locating…');
  await openDocument(role, doc.index || 1);
  await ensurePrep(role, doc.index || 1);
  const loc = locationForRole(finding, role, 0);
  renderDetail(finding, loc);

  if (loc?.page) {
    state.highlight = {
      page: loc.page,
      rects: loc.rects || [],
      valueRects: loc.value_rects || [],
      status: loc.status,
      matchedBy: loc.matched_by,
      matchStatus: loc.match_status,
      highlightMode: loc.highlight_mode,
    };
    await goToPage(loc.page);
    showViewerStatus('');
  } else {
    state.highlight = null;
    drawHighlights();
    showViewerStatus('');
  }
}

function friendlyStatus(value) {
  if (!value) return '';
  const map = {
    unavailable_plugin_only: 'page inferred',
    mapped: 'section mapped',
  };
  return map[value] || String(value).replace(/_/g, ' ');
}

function renderDetail(finding, loc, loadingText) {
  const el = $('#finding-detail');
  if (!finding) {
    el.innerHTML = '<div class="empty-state">Choose a finding to read its evidence.</div>';
    return;
  }

  const role = roleFromFile((finding.evidence || [])[0]?.file);
  const inferred = (finding.evidence || [])[0]?.page == null;
  const sev = finding.severity === 'error' ? 'sev-error' : 'sev-warning';
  const sevLabel = finding.severity === 'error' ? 'Error' : 'Warning';

  let pageText = role === 'proposal' ? 'proposal page hidden' : 'not located';
  if (loadingText && !loc) {
    pageText = loadingText;
  } else if (loc?.page) {
    pageText = `${locLabel(loc)}${inferred ? ' — inferred' : ''}`;
  }

  const grp = groupForFinding(finding);
  const isGrouped = Boolean(grp && grp.items.length > 1);
  const activePos = isGrouped ? Math.max(0, grp.items.findIndex((x) => x._index === finding._index)) : 0;

  let evidenceBlockHtml = '';
  if (isGrouped) {
    const prevIdx = activePos > 0 ? grp.items[activePos - 1]._index : grp.items[grp.items.length - 1]._index;
    const nextIdx = activePos < grp.items.length - 1 ? grp.items[activePos + 1]._index : grp.items[0]._index;
    const cards = grp.items.map((item, idx) => {
      const ev0 = (item.evidence || [])[0] || {};
      const itemRole = roleFromFile(ev0.file);
      const itemLoc = locationForRole(item, itemRole, 0);
      const itemPage = itemRole === 'proposal'
        ? 'page hidden'
        : (itemLoc?.page ? `p. ${itemLoc.page}` : 'page not located');
      const itemKind = itemLoc?.page ? locKind(itemLoc) : '';
      const itemText = String(itemLoc?.matched_text || '').trim();
      const itemTextShort = itemText.length > 120 ? `${itemText.slice(0, 117)}…` : itemText;
      const isCurrent = item._index === finding._index;
      return `<button type="button" class="citation${isCurrent ? ' is-active' : ''}"
        data-group-finding="${item._index}">
        <span class="citation-top-row">
          <span class="citation-file">${esc(ev0.section || item.subject || `Section ${idx + 1}`)}</span>
          <span class="citation-page mono">${esc(itemPage)}</span>
        </span>
        ${item.found ? `<span class="citation-found">${esc(item.found)}</span>` : ''}
        <span class="citation-status">${esc(DOC_LABELS[itemRole] || ev0.file || 'Document')}${itemKind ? ` · ${esc(itemKind)}` : ''}</span>
        ${itemTextShort ? `<span class="citation-text">${esc(itemTextShort)}</span>` : ''}
      </button>`;
    }).join('');
    evidenceBlockHtml = `
      <div class="evidence-cite">
        <div class="affected-head">
          <h4>Affected sections (${grp.items.length})</h4>
          <div class="affected-stepper">
            <button type="button" class="stepper-btn" data-step-finding="${prevIdx}" aria-label="Previous affected section">‹</button>
            <span class="stepper-pos mono">${activePos + 1} / ${grp.items.length}</span>
            <button type="button" class="stepper-btn" data-step-finding="${nextIdx}" aria-label="Next affected section">›</button>
          </div>
        </div>
        ${cards}
      </div>`;
  } else {
    const evidence = (finding.evidence || []).map((ev, i) => {
      const evRole = roleFromFile(ev.file);
      const doc = docForRole(evRole);
      const evIndex = doc?.index || 1;
      const evLoc = locationForRole(finding, evRole, i);
      const page = evRole === 'proposal'
        ? 'page hidden'
        : (evLoc?.page ? `p. ${evLoc.page}` : 'page not located');
      const pageStatus = friendlyStatus(ev.page_status);
      const sectionStatus = friendlyStatus(ev.section_status);
      const evKind = evLoc?.page ? locKind(evLoc) : '';
      const evText = String(evLoc?.matched_text || '').trim();
      const evTextShort = evText.length > 160 ? `${evText.slice(0, 157)}…` : evText;
      const isCurrent = i === state.selectedEvidenceIdx;
      return `<button type="button" class="citation${isCurrent ? ' is-active' : ''}"
        data-evidence-role="${esc(evRole)}" data-evidence-index="${evIndex}" data-evidence-pos="${i}">
        <span class="citation-file">${esc(DOC_LABELS[evRole] || ev.file || 'Document')}</span>
        <span class="citation-section">${esc(ev.section || 'Section not specified')}</span>
        <span class="citation-status">${esc(page)}${evKind ? ` · ${esc(evKind)}` : ''} · ${esc(pageStatus)}${pageStatus && sectionStatus ? ' / ' : ''}${esc(sectionStatus)}</span>
        ${evTextShort ? `<span class="citation-text">${esc(evTextShort)}</span>` : ''}
      </button>`;
    }).join('');
    evidenceBlockHtml = `
      <div class="evidence-cite">
        <h4>Evidence</h4>
        ${evidence || '<p class="muted">No evidence recorded for this finding.</p>'}
      </div>`;
  }

  const assessment = (
    finding.assessment && typeof finding.assessment === 'object'
      ? Object.entries(finding.assessment)
      : []
  ).map(([key, value]) => `<tr><td>${esc(String(key).replace(/_/g, ' '))}</td><td>${esc(String(value))}</td></tr>`).join('');

  const quote = finding.quote || finding.comparison_quote || '';
  const action = finding.action || '';
  const corrective = finding.corrective_action || '';
  const actions = [];
  if (loc?.page) {
    actions.push(`<button type="button" class="text-action" data-open-page="${loc.page}">Open page</button>`);
  }
  if (role && docForRole(role)) {
    const idx = docForRole(role).index || 1;
    actions.push(`<a class="text-action" href="/api/runs/${state.runId}/documents/${role}/original?index=${idx}" download>Download document</a>`);
  }

  el.innerHTML = `
    <div class="evidence-top">
      <span class="evidence-check">${esc(finding.check || '—')}</span>
      <span class="evidence-sev ${sev}">${esc(sevLabel)}</span>
      ${isGrouped ? `<span class="finding-count mono">${grp.items.length} sections</span>` : ''}
      <span class="evidence-page">${esc(pageText)}</span>
    </div>

    <div class="failure-reason">
      <div class="failure-label">Failed reason</div>
      <div class="failure-text">${esc(finding.message || '—')}</div>
    </div>

    <dl class="evidence-fields">
      <div><dt>Expected</dt><dd>${esc(finding.expected || '—')}</dd></div>
      <div><dt>Found</dt><dd>${esc(finding.found || '—')}</dd></div>
      ${finding.period ? `<div><dt>Period</dt><dd>${esc(finding.period)}</dd></div>` : ''}
      ${finding.subject ? `<div><dt>Subject</dt><dd>${esc(finding.subject)}</dd></div>` : ''}
    </dl>

    ${assessment ? `<div class="evidence-cite"><h4>Assessment</h4><table class="assessment-table"><tbody>${assessment}</tbody></table></div>` : ''}
    ${quote ? `<blockquote class="quote-block">${esc(quote)}</blockquote>` : ''}

    ${(action || corrective) ? `<div class="action-block">
      <div class="label">Action</div>
      <div class="value">${esc(action || corrective)}</div>
      ${corrective && corrective !== action ? `<div class="value" style="margin-top:6px">${esc(corrective)}</div>` : ''}
    </div>` : ''}

    ${evidenceBlockHtml}

    ${actions.length ? `<div class="evidence-actions">${actions.join('')}</div>` : ''}
  `;

  el.querySelector('[data-open-page]')?.addEventListener('click', (ev) => {
    goToPage(Number(ev.currentTarget.dataset.openPage));
  });
  el.querySelectorAll('[data-group-finding]').forEach((button) => {
    button.addEventListener('click', () => {
      selectFinding(Number(button.dataset.groupFinding));
    });
  });
  el.querySelectorAll('[data-step-finding]').forEach((button) => {
    button.addEventListener('click', () => {
      selectFinding(Number(button.dataset.stepFinding));
    });
  });
  el.querySelectorAll('.citation[data-evidence-role]').forEach((button) => {
    button.addEventListener('click', () => {
      jumpToEvidence(
        finding,
        button.dataset.evidenceRole,
        Number(button.dataset.evidenceIndex) || 1,
        Number(button.dataset.evidencePos) || 0,
      );
    });
  });
}

async function jumpToEvidence(finding, role, index, evidencePos = 0) {
  state.selectedEvidenceIdx = evidencePos;
  if (role === 'proposal') {
    showDocumentView();
    showViewerStatus('Proposal pages are hidden; this finding comes from the contract reference.', true);
    return;
  }
  const doc = docForRole(role);
  if (!doc) {
    showDocumentView();
    showViewerStatus('That document is not stored for this run.', true);
    return;
  }
  if (isMobile()) setMobileTab('document');
  await openDocument(role, index);
  await ensurePrep(role, index);
  const loc = locationForRole(finding, role, evidencePos);
  if (loc?.page) {
    state.highlight = {
      page: loc.page,
      rects: loc.rects || [],
      valueRects: loc.value_rects || [],
      status: loc.status,
      matchedBy: loc.matched_by,
      matchStatus: loc.match_status,
      highlightMode: loc.highlight_mode,
    };
    await goToPage(loc.page);
    showViewerStatus('');
  } else {
    state.highlight = null;
    drawHighlights();
    showViewerStatus('');
  }
  renderDetail(finding, loc);
}

/* ══════════════════════════════════════════════════════════
   Document tabs / viewer
   ══════════════════════════════════════════════════════════ */

function visibleDocuments() {
  return state.documents.filter((doc) => doc.role !== 'proposal');
}

function imagePhotos() {
  return state.images?.photos || [];
}

function imageInvalid(photo) {
  const match = String(photo.image_match || '').toLowerCase();
  return photo.image_valid === false
    || photo.image_valid === 'false'
    || match === 'no';
}

function renderDocTabs() {
  const tabs = $('#doc-tabs');
  const docs = visibleDocuments();
  const photos = imagePhotos();

  if (!docs.length && !photos.length) {
    tabs.innerHTML = '<span class="empty-state">No stored documents.</span>';
    return;
  }

  let html = '';
  for (const doc of docs) {
    const active = state.activeView === 'document' &&
      state.activeDoc &&
      state.activeDoc.role === doc.role &&
      state.activeDoc.index === (doc.index || 1);
    const label = doc.role === 'history'
      ? `${DOC_LABELS.history} ${doc.index || 1}`
      : (DOC_LABELS[doc.role] || doc.role);
    html += `<button type="button" class="doc-tab${active ? ' is-active' : ''}"
      data-role="${esc(doc.role)}" data-index="${doc.index || 1}">${esc(label)}</button>`;
  }
  if (photos.length) {
    const active = state.activeView === 'images';
    html += `<button type="button" class="doc-tab${active ? ' is-active' : ''}"
      data-view="images">Image evidence ${photos.length}</button>`;
  }
  tabs.innerHTML = html;
}

$('#doc-tabs').addEventListener('click', (ev) => {
  const tab = ev.target.closest('.doc-tab');
  if (!tab) return;
  if (tab.dataset.view === 'images') {
    showImageEvidence();
    return;
  }
  showDocumentView();
  openDocument(tab.dataset.role, Number(tab.dataset.index) || 1);
});

async function loadImages() {
  if (!state.runId) return;
  try {
    const resp = await fetch(`/api/runs/${state.runId}/images`);
    if (!resp.ok) throw new Error(await resp.text());
    state.images = await resp.json();
  } catch (_) {
    state.images = {photos: []};
  }
  renderDocTabs();
  if (state.activeView === 'images') renderImages();
}

function showImageEvidence() {
  state.activeView = 'images';
  $('#folio').classList.add('hidden');
  $('#document-view').classList.add('hidden');
  $('#image-evidence').classList.remove('hidden');
  renderDocTabs();
  renderImages();
  if (isMobile()) setMobileTab('document');
}

function showDocumentView() {
  state.activeView = 'document';
  $('#image-evidence').classList.add('hidden');
  $('#folio').classList.remove('hidden');
  $('#document-view').classList.remove('hidden');
  renderDocTabs();
}

function renderImages() {
  const list = $('#image-list');
  const summary = $('#image-summary');
  if (!list) return;
  const photos = imagePhotos();
  const excluded = state.images?.excluded || [];
  const validityKnown = photos.some(
    (p) => p.image_valid !== undefined || p.image_match != null,
  );
  const invalid = photos.filter(imageInvalid).length;
  const unmapped = photos.filter(
    (p) => p.kpi_no == null && p.milestone_no == null,
  ).length;

  const summaryParts = [`${photos.length} image${photos.length === 1 ? '' : 's'}`];
  if (validityKnown) {
    summaryParts.push(`${photos.length - invalid} valid`);
    if (invalid) summaryParts.push(`${invalid} not event evidence`);
  } else {
    summaryParts.push(`${photos.filter((p) => p.is_unrelated).length} unrelated`);
  }
  if (unmapped) summaryParts.push(`${unmapped} unmapped`);
  if (excluded.length) summaryParts.push(`${excluded.length} excluded`);

  summary.textContent = photos.length
    ? summaryParts.join(' · ')
    : 'No image evidence in this result.';

  if (!photos.length) {
    list.innerHTML = '<div class="empty-state">No image evidence in this result.</div>';
    return;
  }

  list.innerHTML = photos.map((photo, i) => {
    const source = String(photo.source || 'support');
    const sourceLabel = DOC_LABELS[{
      support: 'supporting_doc',
      report: 'report_final',
      history: 'history',
    }[source]] || source;
    const idx = Number(photo.source_index || photo.index || i + 1);
    const kpi = photo.kpi_no != null
      ? `KPI ${photo.kpi_no}${photo.kpi ? ` — ${esc(photo.kpi)}` : ''}`
      : 'No KPI match';
    const milestone = photo.milestone_no != null
      ? `Milestone ${photo.milestone_no}${photo.milestone_activity ? ` — ${esc(photo.milestone_activity)}` : ''}`
      : 'No milestone match';
    const human = (value) => String(value)
      .replace(/_/g, ' ')
      .replace(/\b\w/g, (char) => char.toUpperCase());
    const bothUnmapped = photo.kpi_no == null && photo.milestone_no == null;
    const invalidEvidence = imageInvalid(photo);
    const reason = String(photo.image_match_reason || '').trim();
    const photoType = String(photo.photo_type || '').replace(/_/g, ' ').trim();
    let notice = '';
    if (invalidEvidence) {
      const nonEvidenceType = ['banner', 'poster', 'logo', 'graphic', 'icon']
        .some((word) => photoType.toLowerCase().includes(word));
      const title = photoType && nonEvidenceType
        ? `Not event evidence — ${human(photoType)}`
        : 'Not valid event evidence';
      notice = `<div class="image-unrelated">
        <div class="image-unrelated-title">${esc(title)}</div>
        ${reason ? `<div class="image-unrelated-reason">${esc(reason)}</div>` : ''}
      </div>`;
    } else if (bothUnmapped) {
      notice = `<div class="image-unrelated">
        <div class="image-unrelated-title">Unrelated image — no KPI or milestone match</div>
        ${reason ? `<div class="image-unrelated-reason">${esc(reason)}</div>` : ''}
      </div>`;
    } else if (photo.is_unrelated) {
      notice = `<div class="image-unrelated">
        <div class="image-unrelated-title">Unrelated image</div>
        ${reason ? `<div class="image-unrelated-reason">${esc(reason)}</div>` : ''}
      </div>`;
    }
    const imageUrl = photo.url || '';
    const frame = imageUrl
      ? `<img loading="lazy" decoding="async" src="${esc(imageUrl)}" alt="Evidence image ${idx}">`
      : `<div class="image-fallback">Image not extracted<br>${esc(photo.file_id || 'file unavailable')}</div>`;
    const visible = [
      ...(photo.visible_dates || []).map((v) => `Date: ${v}`),
      ...(photo.visible_times || []).map((v) => `Time: ${v}`),
      ...(photo.visible_locations || []).map((v) => `Location: ${v}`),
    ];
    const kpiMatch = photo.kpi_no == null ? 'not mapped' : human(photo.match || '—');
    const milestoneMatch = photo.milestone_no == null ? 'not mapped' : human(photo.milestone_match || '—');
    const metaRows = [
      `<div><dt>KPI match</dt><dd>${esc(kpiMatch)}</dd></div>`,
      `<div><dt>Milestone match</dt><dd>${esc(milestoneMatch)}</dd></div>`,
    ];
    if (photo.photo_type) {
      metaRows.push(`<div><dt>Photo type</dt><dd>${esc(human(photo.photo_type))}</dd></div>`);
    }
    if (photo.image_valid !== undefined && photo.image_valid !== null) {
      metaRows.push(`<div><dt>Image valid</dt><dd>${photo.image_valid ? 'Yes' : 'No'}</dd></div>`);
    }
    if (photo.image_match) {
      metaRows.push(`<div><dt>Image match</dt><dd>${esc(human(photo.image_match))}</dd></div>`);
    }
    if (photo.caption_match) {
      metaRows.push(`<div><dt>Caption match</dt><dd>${esc(human(photo.caption_match))}</dd></div>`);
    }
    metaRows.push(`<div><dt>Caption</dt><dd>${esc(photo.caption || '—')}</dd></div>`);
    metaRows.push(`<div><dt>Section</dt><dd>${esc(photo.section || '—')}</dd></div>`);
    const mapping = photo.order_status || photo.mapping_reason;
    if (mapping) {
      metaRows.push(`<div><dt>Mapping</dt><dd>${esc(human(mapping))}</dd></div>`);
    }
    metaRows.push(`<div><dt>Extraction</dt><dd>${esc(photo.extract_status || '—')}</dd></div>`);
    if (visible.length) {
      metaRows.push(`<div><dt>Visible on image</dt><dd>${esc(visible.join('; '))}</dd></div>`);
    }
    return `<article class="image-row">
      <figure class="image-frame">
        ${frame}
        <figcaption class="image-no">Image ${idx} of ${photo.image_total || photos.length} · ${esc(sourceLabel)}</figcaption>
      </figure>
      <div class="image-desc">
        <div class="image-kicker">${esc(photo.source_file_name || source)} · source order ${idx}</div>
        <h3>${kpi}</h3>
        <h4>${milestone}</h4>
        ${notice}
        <p class="image-shows">${esc(photo.shows || photo.description || 'No description.')}</p>
        <dl class="image-meta">${metaRows.join('')}</dl>
      </div>
    </article>`;
  }).join('');

  if (excluded.length) {
    list.insertAdjacentHTML(
      'beforeend',
      `<div class="image-excluded">${excluded.length} excluded image(s), not mapped as evidence.</div>`,
    );
  }

  $$('#image-list img').forEach((img) => {
    img.addEventListener('error', () => {
      const frame = img.parentElement;
      img.remove();
      const fallback = document.createElement('div');
      fallback.className = 'image-fallback';
      fallback.textContent = 'Image file unavailable';
      frame.prepend(fallback);
    });
  });
}

async function openDocument(role, index = 1, targetPage = null) {
  const key = docKey(role, index);
  state.activeDoc = {role, index};
  showDocumentView();

  if (state.pdfKey !== key) {
    showViewerStatus('Preparing document…', true);
    $('#viewer-empty').classList.add('hidden');
    try {
      const pdf = await loadPdf(role, index);
      state.pdfDoc = pdf;
      state.pdfKey = key;
      state.pages = pdf.numPages;
      state.page = targetPage || 1;
      buildThumbnails();
      await renderPage(state.page);
      showViewerStatus('');
    } catch (err) {
      showViewerStatus(`Could not load document: ${err.message || err}`, true);
    }
  } else if (targetPage) {
    await goToPage(targetPage);
  }
}

async function loadPdf(role, index = 1) {
  const key = docKey(role, index);
  if (state.pdfs[key]) return state.pdfs[key];
  const url = `/api/runs/${state.runId}/documents/${role}/pdf?index=${index}`;
  const task = pdfjsLib.getDocument({url, ...PDF_OPTIONS});
  const pdf = await task.promise;
  state.pdfs[key] = pdf;
  return pdf;
}

async function renderPage(num) {
  if (!state.pdfDoc) return;
  const pageNumber = Math.max(1, Math.min(state.pages, Number(num) || 1));
  state.page = pageNumber;

  const page = await state.pdfDoc.getPage(pageNumber);
  const base = page.getViewport({scale: 1});
  let scale;
  if (state.zoom === 'fit') {
    const stage = $('#pdf-stage');
    const available = Math.max(320, stage.clientWidth - 40);
    scale = Math.min(2.5, Math.max(0.4, available / base.width));
  } else {
    scale = Number(state.zoom) || 1;
  }

  const viewport = page.getViewport({scale});
  const dpr = Math.min(window.devicePixelRatio || 1, 2);
  const canvas = $('#pdf-canvas');
  const ctx = canvas.getContext('2d');
  canvas.width = Math.floor(viewport.width * dpr);
  canvas.height = Math.floor(viewport.height * dpr);
  canvas.style.width = `${viewport.width}px`;
  canvas.style.height = `${viewport.height}px`;

  if (state.renderTask) {
    try { state.renderTask.cancel(); } catch (_) {}
    try { await state.renderTask.promise; } catch (_) {}
  }
  state.renderTask = page.render({
    canvasContext: ctx,
    viewport,
    transform: dpr !== 1 ? [dpr, 0, 0, dpr, 0, 0] : undefined,
  });
  try {
    await state.renderTask.promise;
  } catch (err) {
    if (err?.name !== 'RenderingCancelledException') throw err;
  }

  $('#pdf-page-wrap').classList.remove('hidden');
  $('#page-input').value = pageNumber;
  $('#page-total').textContent = `/ ${state.pages}`;
  drawHighlights();
  updateThumbCurrent();
}

async function goToPage(num) {
  await renderPage(num);
  const stage = $('#pdf-stage');
  if (!stage) return;
  const firstHl = $('#highlight-layer .hl');
  if (firstHl && state.highlight && state.highlight.page === state.page) {
    const stageRect = stage.getBoundingClientRect();
    const hlRect = firstHl.getBoundingClientRect();
    const offset = stage.scrollTop + (hlRect.top - stageRect.top) - Math.max(48, stage.clientHeight * 0.35);
    stage.scrollTop = Math.max(0, offset);
  } else {
    stage.scrollTop = 0;
  }
}

function drawHighlights() {
  const layer = $('#highlight-layer');
  layer.innerHTML = '';
  const hl = state.highlight;
  if (!hl || hl.page !== state.page) return;

  function drawRect(rect, extra) {
    const div = document.createElement('div');
    div.className = 'hl' + (extra ? ` ${extra}` : '');
    div.style.left = `${rect[0] * 100}%`;
    div.style.top = `${rect[1] * 100}%`;
    div.style.width = `${Math.max(0.2, (rect[2] - rect[0]) * 100)}%`;
    div.style.height = `${Math.max(0.2, (rect[3] - rect[1]) * 100)}%`;
    layer.appendChild(div);
  }

  const baseClass = [
    hl.highlightMode || 'line',
    hl.status === 'approximate' ? 'approx' : '',
    hl.matchedBy === 'images' ? 'info' : '',
  ].filter(Boolean).join(' ');
  for (const rect of hl.rects || []) {
    drawRect(rect, baseClass);
  }
  for (const rect of hl.valueRects || []) {
    drawRect(rect, 'value');
  }
}

$('#prev-page').addEventListener('click', () => goToPage(state.page - 1));
$('#next-page').addEventListener('click', () => goToPage(state.page + 1));
$('#page-input').addEventListener('change', () => goToPage(Number($('#page-input').value)));
$('#page-input').addEventListener('keydown', (ev) => {
  if (ev.key === 'Enter') { ev.preventDefault(); goToPage(Number($('#page-input').value)); }
});
$('#zoom-select').addEventListener('change', async () => {
  state.zoom = $('#zoom-select').value;
  if (state.pdfDoc) await renderPage(state.page);
});
$('#toggle-thumbs').addEventListener('click', () => {
  state.thumbsVisible = !state.thumbsVisible;
  updateThumbsVisibility();
});

function updateThumbsVisibility() {
  $('.viewer-body').classList.toggle('thumbs-hidden', !state.thumbsVisible);
}

/* ── Thumbnails ────────────────────────────────────────── */

function buildThumbnails() {
  const strip = $('#thumb-strip');
  if (!strip) return;
  strip.innerHTML = '';
  if (!state.pdfDoc || !state.activeDoc) return;

  const role = state.activeDoc.role;
  const index = state.activeDoc.index || 1;
  const prep = state.preps[docKey(role, index)] || null;
  const findingPages = new Map();
  for (const loc of prep?.findings || []) {
    if (!loc.page) continue;
    const prev = findingPages.get(loc.page) || {count: 0, warning: true};
    prev.count += 1;
    if (loc.severity === 'error') prev.warning = false;
    findingPages.set(loc.page, prev);
  }

  for (let n = 1; n <= state.pages; n += 1) {
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'thumb-btn';
    btn.dataset.page = String(n);

    const img = document.createElement('img');
    img.loading = 'lazy';
    img.decoding = 'async';
    img.src = `/api/runs/${state.runId}/documents/${role}/thumbnails/${n}?index=${index}`;
    img.addEventListener('error', () => {
      if (!img.isConnected) return;
      img.remove();
      const canvas = document.createElement('canvas');
      btn.prepend(canvas);
      renderThumb(btn);
    });
    btn.appendChild(img);

    const num = document.createElement('span');
    num.className = 'thumb-num';
    num.textContent = String(n);
    btn.appendChild(num);
    const marker = findingPages.get(n);
    if (marker) {
      const dot = document.createElement('span');
      dot.className = 'thumb-dot' + (marker.warning ? ' warning' : '');
      dot.textContent = String(marker.count);
      btn.appendChild(dot);
    }
    btn.addEventListener('click', () => goToPage(n));
    strip.appendChild(btn);
  }
  updateThumbCurrent();
}

async function renderThumb(btn) {
  if (!state.pdfDoc || btn.dataset.rendered) return;
  btn.dataset.rendered = '1';
  const n = Number(btn.dataset.page);
  try {
    const page = await state.pdfDoc.getPage(n);
    const base = page.getViewport({scale: 1});
    const scale = 84 / base.width;
    const viewport = page.getViewport({scale});
    const dpr = Math.min(window.devicePixelRatio || 1, 2);
    const canvas = $('canvas', btn);
    canvas.width = Math.floor(viewport.width * dpr);
    canvas.height = Math.floor(viewport.height * dpr);
    canvas.style.width = `${viewport.width}px`;
    canvas.style.height = `${viewport.height}px`;
    await page.render({
      canvasContext: canvas.getContext('2d'),
      viewport,
      transform: dpr !== 1 ? [dpr, 0, 0, dpr, 0, 0] : undefined,
    }).promise;
  } catch (_) { /* ignore thumbnail errors */ }
}

function updateThumbCurrent() {
  $$('.thumb-btn').forEach((btn) => {
    btn.classList.toggle('is-current', Number(btn.dataset.page) === state.page);
  });
}

/* ══════════════════════════════════════════════════════════
   Navigation / misc
   ══════════════════════════════════════════════════════════ */

$('#new-analysis').addEventListener('click', resetToUpload);

function resetToUpload() {
  stopPolling();
  state.runId = null;
  state.run = null;
  state.final = null;
  state.findings = [];
  state.documents = [];
  state.selected = null;
  state.selectedEvidenceIdx = 0;
  state.preps = {};
  state.prepPromises = {};
  state.pdfs = {};
  state.pdfDoc = null;
  state.pdfKey = null;
  state.highlight = null;
  state.page = 1;
  state.pages = 0;
  state.activeView = 'document';
  state.images = null;
  state.mobileTab = 'document';

  for (const key of Object.keys(FILES)) FILES[key] = [];
  Object.keys(FILES).forEach(renderCard);
  $('#upload-form').reset();
  $('#files-summary').innerHTML = '';
  $('#findings-list').innerHTML = '';
  $('#finding-detail').innerHTML = '<div class="empty-state">Choose a finding to read its evidence.</div>';
  $('#iso-output').innerHTML = '';
  $('#kpi-summary').innerHTML = '';
  $('#milestone-summary').innerHTML = '';
  $('#not-verified').innerHTML = '';
  $('#overall-badges').innerHTML = '';
  $('#doc-tabs').innerHTML = '';
  $('#thumb-strip').innerHTML = '';
  $('#pdf-page-wrap').classList.add('hidden');
  $('#viewer-empty').classList.remove('hidden');
  setMode('workflow');
  showView('upload');
  loadRuns();
}

async function refreshDifyStatus() {
  const dot = $('#dify-dot');
  if (!dot) return;
  try {
    const d = await (await fetch('/api/health')).json();
    dot.classList.toggle('is-ok', d.status === 'ok');
    dot.classList.toggle('is-down', d.status !== 'ok');
  } catch (_) {
    dot.classList.add('is-down');
  }
}

$('#health-btn').addEventListener('click', async () => {
  try {
    const r = await fetch('/api/health');
    const d = await r.json();
    await refreshDifyStatus();
    alert(d.status === 'ok'
      ? `Dify OK: ${d.app_name} (${d.workflow_mode})\nStatic files: ${d.style_exists ? 'OK' : 'MISSING'}`
      : 'Dify UNAVAILABLE');
  } catch (_) {
    alert('Health check failed.');
  }
});

document.addEventListener('keydown', (ev) => {
  if ($('#result-view').classList.contains('hidden')) return;
  const tag = (ev.target.tagName || '').toLowerCase();
  if (['input', 'select', 'textarea'].includes(tag)) return;
  if (ev.key === 'ArrowLeft') goToPage(state.page - 1);
  if (ev.key === 'ArrowRight') goToPage(state.page + 1);
});

let resizeTimer = null;
window.addEventListener('resize', () => {
  clearTimeout(resizeTimer);
  resizeTimer = setTimeout(() => {
    updateMobileTabs();
    if (!$('#result-view').classList.contains('hidden') && state.pdfDoc && state.zoom === 'fit') {
      renderPage(state.page);
    }
  }, 180);
});

/* ══════════════════════════════════════════════════════════
   Init
   ══════════════════════════════════════════════════════════ */

function checkStylesheet() {
  const loaded = [...document.styleSheets].some((sheet) =>
    String(sheet.href || '').includes('/static/style.css'),
  );
  if (loaded) return;

  const banner = document.createElement('div');
  banner.style.cssText = [
    'position:fixed', 'inset:0 0 auto 0', 'z-index:9999',
    'padding:12px 16px', 'background:#fef3f2', 'color:#b42318',
    'font:14px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif',
    'border-bottom:1px solid #fecdca',
  ].join(';');
  banner.textContent =
    'Stylesheet did not load. Open ' +
    new URL('/static/style.css', location.href).href +
    ' directly. Make sure the portal is opened at http://127.0.0.1:8000/ (not as a file).';
  document.body.prepend(banner);
}

checkStylesheet();
refreshDifyStatus();
updateThumbsVisibility();
updateMobileTabs();
setMode('workflow');
loadRuns().then(() => {
  const params = new URLSearchParams(window.location.search);
  const deepRun = params.get('run');
  if (deepRun) openRun(deepRun, params.get('finding'));
});
