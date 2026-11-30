/* ── Helpers ─────────────────────────────────────────── */
const $ = s => document.querySelector(s);

let pollTimer = null;
let curRunId  = null;
let elapsedT0 = 0;

/* Files held per workflow field.  The native <input> is kept in sync but
   FormData is built from this store so drag/drop and click-pick behave
   identically. */
const FILES = {
    report_document: [],
    report_proposal: [],
    supporting_doc:  [],
    report_history:  [],
};

const DOCX_RE = /\.docx$/i;

/* ═══════════════════════════════════════════════════════
   1. Drop zones
   ═══════════════════════════════════════════════════════ */

document.querySelectorAll('.drop-zone').forEach(zone => {
    const field = zone.dataset.field;
    const input = zone.querySelector('input[type="file"]');
    const multiple = zone.dataset.multiple === 'true';

    // Click anywhere on the zone (except the input itself) opens the picker.
    zone.addEventListener('click', ev => {
        if (ev.target === input) return;
        input.click();
    });

    input.addEventListener('change', () => {
        setFiles(field, [...input.files], zone, multiple);
    });

    zone.addEventListener('dragover', ev => {
        ev.preventDefault();
        ev.stopPropagation();
        zone.classList.add('drag-over');
    });

    zone.addEventListener('dragleave', ev => {
        ev.preventDefault();
        if (!zone.contains(ev.relatedTarget)) {
            zone.classList.remove('drag-over');
        }
    });

    zone.addEventListener('drop', ev => {
        ev.preventDefault();
        ev.stopPropagation();
        zone.classList.remove('drag-over');

        const dropped = [...(ev.dataTransfer?.files || [])];
        setFiles(field, dropped, zone, multiple);
    });
});

function setFiles(field, files, zone, multiple) {
    const accepted = files.filter(f => DOCX_RE.test(f.name));
    if (accepted.length !== files.length) {
        alert('Only .docx files are accepted.');
    }

    let chosen = accepted;
    if (!multiple) {
        chosen = accepted.slice(0, 1);
        if (accepted.length > 1) {
            alert('This field accepts one file; using the first .docx.');
        }
    }

    FILES[field] = chosen;

    // Keep the native input in sync (used for form reset / accessibility).
    try {
        const dt = new DataTransfer();
        chosen.forEach(f => dt.items.add(f));
        const input = zone.querySelector('input[type="file"]');
        input.files = dt.files;
    } catch (_) { /* DataTransfer unavailable — FormData still uses FILES */ }

    renderZone(zone);
}

function renderZone(zone) {
    const field = zone.dataset.field;
    const files = FILES[field] || [];
    const chosen = zone.querySelector('.chosen');

    zone.classList.toggle('has-files', files.length > 0);
    chosen.innerHTML = '';
    files.forEach(f => {
        const row = document.createElement('div');
        row.className = 'file-item';
        row.textContent = f.name;
        chosen.appendChild(row);
    });
}

/* ═══════════════════════════════════════════════════════
   2. Submit  →  POST /api/runs  →  poll
   ═══════════════════════════════════════════════════════ */

$('#upload-form').addEventListener('submit', async ev => {
    ev.preventDefault();

    if (!FILES.report_document.length) {
        alert('Please add the Report Document.');
        return;
    }

    const fd = new FormData();
    for (const [field, files] of Object.entries(FILES)) {
        files.forEach(f => fd.append(field, f, f.name));
    }
    fd.append('output_mode', $('#select-mode').value);

    try {
        const resp = await fetch('/api/runs', {method: 'POST', body: fd});
        if (!resp.ok) {
            throw new Error(`HTTP ${resp.status}: ${(await resp.text()).slice(0, 400)}`);
        }
        const data = await resp.json();
        curRunId  = data.run_id;
        elapsedT0 = Date.now();

        $('#files-summary').innerHTML = Object.entries(FILES)
            .filter(([, files]) => files.length)
            .flatMap(([, files]) => files.map(f =>
                `<li>${esc(f.name)}</li>`))
            .join('');

        showSection('progress');
        poll();
        pollTimer = setInterval(poll, 2000);
    } catch (err) {
        alert('Submit failed: ' + err.message);
    }
});

/* ═══════════════════════════════════════════════════════
   3. Poll loop
   ═══════════════════════════════════════════════════════ */

async function poll() {
    if (!curRunId) return;
    try {
        const resp = await fetch(`/api/runs/${curRunId}`);
        if (!resp.ok) {
            if (resp.status === 404) stopPoll();
            return;
        }
        const data = await resp.json();
        renderProgress(data);

        const st = (data.status || '').toLowerCase();
        if (['completed', 'failed', 'cancelled'].includes(st)) {
            stopPoll();
            renderResults(data);
        }
    } catch (_) { /* keep polling on transient network errors */ }
}

function stopPoll() {
    clearInterval(pollTimer);
    pollTimer = null;
}

/* ═══════════════════════════════════════════════════════
   4. Progress panel
   ═══════════════════════════════════════════════════════ */

function renderProgress(data) {
    const st = (data.status || '').toLowerCase();
    const badgeClass = {
        pending:   'badge-blue',
        uploading: 'badge-blue',
        running:   'badge-yellow',
        parsing:   'badge-blue',
        completed: 'badge-green',
        failed:    'badge-red',
        cancelled: 'badge-red',
    }[st] || 'badge-blue';

    $('#phase-badge').textContent = st.charAt(0).toUpperCase() + st.slice(1);
    $('#phase-badge').className   = 'badge ' + badgeClass;

    const elapsed = data.elapsed_sec ?? (Date.now() - elapsedT0) / 1000;
    $('#elapsed-text').textContent = '~' + fmtSec(elapsed);
    $('#status-text').textContent  = data.hint || '';

    $('#stop-btn').classList.toggle(
        'hidden',
        !['pending', 'uploading', 'running'].includes(st),
    );
}

/* ═══════════════════════════════════════════════════════
   5. Results panel
   ═══════════════════════════════════════════════════════ */

function renderResults(data) {
    const st = (data.status || '').toLowerCase();

    if (st === 'completed') {
        $('#result-content').innerHTML = renderCompleted(data);
        fillRawResponse();
    } else if (st === 'failed') {
        $('#result-content').innerHTML =
            '<span class="badge badge-red">Failed</span>' +
            `<p style="margin-top:.6rem">${esc(data.detail || 'Run failed — check the log for details.')}</p>`;
    } else {
        $('#result-content').innerHTML =
            '<span class="badge badge-yellow">Cancelled</span>' +
            '<p style="margin-top:.6rem">This run was cancelled.</p>';
    }

    showSection('result');
}

function renderCompleted(data) {
    const res  = data.result || {};
    const body = data._workflow || {};
    let h = '';

    if (body.status === 'succeeded') {
        h += '<span class="badge badge-green">Completed</span>';
    } else if (body.status === 'partial-succeeded') {
        h += '<span class="badge badge-yellow">Partial</span>';
    } else {
        h += `<span class="badge badge-red">${esc(body.status || 'unknown')}</span>`;
    }
    if (body.elapsed_time != null) {
        h += ` <small style="color:#9ca3af">(${fmtSec(body.elapsed_time)})</small>`;
    }

    h += `<p style="margin-top:.8rem">Findings: <strong>${res.findings || 0}</strong></p>`;

    if (res.overall && Object.keys(res.overall).length) {
        h += '<div class="flex-center" style="margin:.6rem 0">';
        for (const [k, v] of Object.entries(res.overall)) {
            h += `<span><code>${esc(k)}</code> → <strong>${esc(String(v))}</strong></span>`;
        }
        h += '</div>';
    }

    if (res.not_verified?.length) {
        h += '<details class="toggle-details">';
        h += `<summary>Not Verified (${res.not_verified.length})</summary><ul>`;
        h += res.not_verified.map(v => `<li>${esc(String(v))}</li>`).join('');
        h += '</ul></details>';
    }

    h += '<details class="toggle-details">';
    h += '<summary>Full Response (response.json)</summary>';
    h += '<pre><code id="raw-response">Loading…</code></pre></details>';

    return h;
}

async function fillRawResponse() {
    const el = $('#raw-response');
    if (!el || !curRunId) return;
    try {
        const resp = await fetch(`/api/runs/${curRunId}/download?artifact=response.json`);
        if (!resp.ok) { el.textContent = '(response.json not available)'; return; }
        const obj = await resp.json();
        el.textContent = JSON.stringify(obj, null, 2);
    } catch (_) {
        el.textContent = '(could not load response.json)';
    }
}

/* ═══════════════════════════════════════════════════════
   6. Sidebar
   ═══════════════════════════════════════════════════════ */

async function loadRuns() {
    try {
        const resp = await fetch('/api/history?limit=30');
        if (!resp.ok) return;
        const data = await resp.json();
        const list = $('#runs-list');

        if (!data.runs?.length) {
            list.innerHTML = '<li style="padding:.5rem;color:#9ca3af">No runs yet.</li>';
            return;
        }

        list.innerHTML = data.runs.map(r => {
            const d = new Date((r.created_at || 0) * 1000);
            const ts   = isNaN(d.getTime()) ? '–' : d.toLocaleTimeString();
            const date = isNaN(d.getTime()) ? '' : d.toLocaleDateString();
            return `<li><a href="#" class="run-link" data-run="${esc(r.run_id || '')}" title="${date} ${ts}">` +
                   `<span class="badge badge-${rbadge((r.status || '').toLowerCase())}">${esc(r.status || '?')}</span> ` +
                   `<span>${date} ${ts}</span></a></li>`;
        }).join('');
    } catch (_) {
        $('#runs-list').innerHTML = '<li style="padding:.5rem;color:#b91c1c">Load error.</li>';
    }
}

$('#runs-list').addEventListener('click', ev => {
    const link = ev.target.closest('.run-link');
    if (!link) return;
    ev.preventDefault();
    if (link.dataset.run) loadAndShowRun(link.dataset.run);
});

async function loadAndShowRun(runId) {
    try {
        const resp = await fetch(`/api/runs/${runId}`);
        if (!resp.ok) return;
        const data = await resp.json();
        curRunId = runId;

        const st = (data.status || '').toLowerCase();
        if (['completed', 'failed', 'cancelled'].includes(st)) {
            renderResults(data);
        } else {
            showSection('progress');
            stopPoll();
            poll();
            pollTimer = setInterval(poll, 2000);
        }
    } catch (_) { /* ignore */ }
}

function rbadge(st) {
    return {
        pending: 'blue', uploading: 'blue', running: 'yellow', parsing: 'blue',
        completed: 'green', failed: 'red', cancelled: 'red',
    }[st] || 'blue';
}

/* ═══════════════════════════════════════════════════════
   7. Navigation & buttons
   ═══════════════════════════════════════════════════════ */

function showSection(name) {
    $('#upload-section').classList.toggle('hidden', name !== 'upload');
    $('#progress-section').classList.toggle('hidden', name !== 'progress');
    $('#result-section').classList.toggle('hidden', name !== 'result');
}

function resetForm() {
    curRunId = null;
    stopPoll();

    for (const key of Object.keys(FILES)) FILES[key] = [];
    document.querySelectorAll('.drop-zone').forEach(renderZone);
    $('#upload-form').reset();
    $('#files-summary').innerHTML = '';
    $('#result-content').innerHTML = '';

    showSection('upload');
    loadRuns();
}

$('#new-run-btn').addEventListener('click', resetForm);

$('#download-all-btn').addEventListener('click', () => {
    if (!curRunId) return;
    window.location.href = `/api/runs/${curRunId}/download?artifact=response.json`;
});

$('#stop-btn').addEventListener('click', async () => {
    if (!curRunId) return;
    try {
        await fetch(`/api/runs/${curRunId}/cancel`, {method: 'POST'});
    } catch (_) { /* ignore */ }
    stopPoll();
});

$('#health-btn').addEventListener('click', async () => {
    try {
        const r = await fetch('/api/health');
        const d = await r.json();
        if (d.status === 'ok') {
            alert('Dify OK: ' + d.app_name + ' (' + d.workflow_mode + ')');
        } else {
            alert('Dify UNAVAILABLE');
        }
    } catch (_) {
        alert('Health check failed.');
    }
});

$('#refresh-runs').addEventListener('click', ev => {
    ev.preventDefault();
    loadRuns();
});

/* ═══════════════════════════════════════════════════════
   8. Init
   ═══════════════════════════════════════════════════════ */

document.addEventListener('DOMContentLoaded', loadRuns);

/* ── Formatting helpers ─────────────────────────────── */

function fmtSec(s) {
    s = Number(s) || 0;
    if (s < 60) return Math.round(s) + 's';
    if (s < 3600) return Math.floor(s / 60) + 'm ' + Math.round(s % 60) + 's';
    return Math.floor(s / 3600) + 'h ' + Math.floor((s % 3600) / 60) + 'm';
}

function esc(s) {
    const d = document.createElement('div');
    d.textContent = String(s);
    return d.innerHTML;
}
