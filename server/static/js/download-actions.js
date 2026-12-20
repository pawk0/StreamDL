import { apiError, copyText, showToast } from './ui.js';

// Task card buttons and the endpoint each posts to; `ok` is the toast on success.
const TASK_ACTIONS = [
  { selector: '.btn-clear-task', action: 'clear', ok: 'Task cleared', fail: 'Failed to clear task' },
  { selector: '.btn-pause', action: 'pause', ok: 'Pause requested', fail: 'Failed to pause download' },
  { selector: '.btn-resume', action: 'resume', ok: 'Resume requested', fail: 'Failed to resume download' },
  { selector: '.btn-start', action: 'start', ok: 'Download started', fail: 'Failed to start download' },
  // No success toast: the card moving is the feedback. The button's data-to picks the position.
  { selector: '.btn-move', action: 'move', fail: 'Failed to move download' },
  { selector: '.btn-retry', action: 'retry', ok: 'Download re-queued', fail: 'Failed to retry download' },
  { selector: '.btn-cancel', action: 'cancel', ok: 'Download cancelled', fail: 'Failed to cancel task' },
  { selector: '.btn-open-file', action: 'open-file', fail: 'Could not open file', refresh: false },
];

export function initDownloadActions({ refresh: fetchQueue, openMapModal, setFilter }) {
  const formDownload = document.getElementById('form-download');
  const inputUrl = document.getElementById('input-url');
  const selectQuality = document.getElementById('select-quality');
  const selectFormat = document.getElementById('select-format');

  const tasksContainer = document.getElementById('tasks-container');
  const btnClearCompleted = document.getElementById('btn-clear-completed');
  const btnOpenFolder = document.getElementById('btn-open-folder');

  // Preselect the saved default quality/format. On load a choice the user already
  // changed wins; after a settings save (force) the new defaults always apply.
  function applyDefaults(settings, { force = false } = {}) {
    [[selectQuality, settings?.default_quality], [selectFormat, settings?.default_format]].forEach(([select, value]) => {
      if (!select || typeof value !== 'string') return;
      if (!force && select.dataset.userChanged) return;
      if ([...select.options].some(opt => opt.value === value)) select.value = value;
      if (force) delete select.dataset.userChanged;
    });
  }
  [selectQuality, selectFormat].forEach(select => {
    if (select) select.addEventListener('change', () => { select.dataset.userChanged = '1'; });
  });
  // The server renders the saved defaults into the form, so no extra request is needed.
  applyDefaults({
    default_quality: formDownload.dataset.defaultQuality,
    default_format: formDownload.dataset.defaultFormat,
  });

  // POSTs an action, then toasts `ok` and refreshes the queue, or toasts the server's
  // error (else `fail`). Resolves to whether the server reported success.
  async function postAction(url, { ok, fail, refresh = true }) {
    let res;
    let body = null;
    try {
      res = await fetch(url, { method: 'POST' });
      body = await res.json().catch(() => null);
    } catch (err) {
      showToast(fail, 'error');
      return false;
    }
    if (!res.ok || !body || !body.success) {
      showToast(apiError(body, fail), 'error');
      return false;
    }
    if (ok) showToast(ok, 'info');
    if (refresh) fetchQueue();
    return true;
  }

  // Delegated event listener for task cards (clear, pause/resume, retry, cancel, open file,
  // copy URL, map provider)
  tasksContainer.addEventListener('click', async (e) => {
    const copyBtn = e.target.closest('.btn-copy');
    if (copyBtn) {
      const copied = await copyText(copyBtn.dataset.copy || '');
      showToast(copied ? `${copyBtn.dataset.what} copied` : 'Could not copy to the clipboard', copied ? 'info' : 'error');
      return;
    }

    for (const { selector, action, ...messages } of TASK_ACTIONS) {
      const btn = e.target.closest(selector);
      if (!btn) continue;
      btn.disabled = true;
      try {
        const query = btn.dataset.to ? `?to=${encodeURIComponent(btn.dataset.to)}` : '';
        await postAction(`/api/${action}/${encodeURIComponent(btn.dataset.id)}${query}`, messages);
      } finally {
        btn.disabled = false;
      }
      return;
    }

    const mapBtn = e.target.closest('.btn-map-provider');
    if (mapBtn) {
      e.stopPropagation();
      openMapModal(mapBtn.dataset.domain);
      return;
    }
  });

  // Add Download Form
  formDownload.addEventListener('submit', async (e) => {
    e.preventDefault();
    const url = inputUrl.value.trim();
    if (!url) return;

    const payload = {
      url: url,
      quality: selectQuality.value,
      format: selectFormat.value
    };

    try {
      const res = await fetch('/api/download', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload)
      });
      const data = await res.json();
      if (data.success) {
        showToast('Download queued successfully!', 'success');
        inputUrl.value = '';
        fetchQueue();
      } else {
        showToast(apiError(data, 'Failed to queue download'), 'error');
      }
    } catch (err) {
      showToast('Error connecting to server', 'error');
    }
  });

  // Open Downloads Folder Button
  btnOpenFolder.addEventListener('click', () => {
    postAction('/api/open-folder', { ok: 'Opened downloads folder', fail: 'Could not open folder', refresh: false });
  });

  // Clear Finished Button
  // The view re-enables the button while completed or cancelled tasks remain; disabling it
  // here also stops a double click from sending a second request.
  btnClearCompleted.addEventListener('click', async () => {
    btnClearCompleted.disabled = true;
    if (!await postAction('/api/clear', { ok: 'Cleared finished tasks', fail: 'Error clearing tasks' })) {
      btnClearCompleted.disabled = false;
    }
  });

  // Filter Tabs
  document.querySelectorAll('.tab-btn').forEach(btn => {
    btn.addEventListener('click', () => setFilter(btn.dataset.filter));
  });

  return { applyDefaults };
}
