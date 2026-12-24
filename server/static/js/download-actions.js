import { apiError, copyText, showToast, withDisabled } from './ui.js';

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

// A second click on the same spot soon after a move repeats that move on the same task,
// whatever is under the pointer by then. Once the card moves away, another task's card
// can sit there (always so when the page cannot scroll to follow the card): without this a
// double-click on "Move up" would move the neighbour back past it, or hit its Cancel button.
const REPEAT_MOVE_MS = 1000;
const REPEAT_MOVE_PX = 4;

export function initDownloadActions({ refresh: fetchQueue, openMapModal, setFilter, anchorTask }) {
  const formDownload = document.getElementById('form-download');
  const inputUrl = document.getElementById('input-url');
  const btnSubmitDownload = document.getElementById('btn-submit-download');
  const selectQuality = document.getElementById('select-quality');
  const selectFormat = document.getElementById('select-format');

  const downloadAgain = document.getElementById('download-again');
  const downloadAgainText = document.getElementById('download-again-text');
  const btnDownloadAgain = document.getElementById('btn-download-again');

  const tasksContainer = document.getElementById('tasks-container');
  let lastMove = null;
  const btnClearCompleted = document.getElementById('btn-clear-completed');
  const btnOpenFolder = document.getElementById('btn-open-folder');

  // Preselect the saved default quality/format. On load a choice the user already
  // changed wins; after a settings save (force) the new defaults always apply.
  function applyDefaults(settings, { force = false } = {}) {
    if (force) downloadAgain.hidden = true;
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

  // Posts a card button's action. The button is disabled meanwhile, which drops its focus;
  // it gets focus back unless a render replaced it (tasks-view.js restores focus then).
  async function runAction(btn, action, id, to, messages) {
    if (action === 'move' && anchorTask) anchorTask(id);
    const hadFocus = btn && document.activeElement === btn;
    if (btn) {
      btn.disabled = true;
      btn.dataset.busy = '1';
    }
    try {
      const query = to ? `?to=${encodeURIComponent(to)}` : '';
      const done = await postAction(`/api/${action}/${encodeURIComponent(id)}${query}`, messages);
      if (action === 'move' && !done && anchorTask) anchorTask(null);
    } finally {
      if (btn) {
        btn.disabled = false;
        delete btn.dataset.busy;
        if (hadFocus && btn.isConnected && (!document.activeElement || document.activeElement === document.body)) {
          btn.focus({ preventScroll: true });
        }
      }
    }
  }

  // detail is 0 for a keyboard press, which always means the focused button.
  function rememberMove(event, id, to) {
    lastMove = event.detail > 0 ? { id, to, x: event.clientX, y: event.clientY, at: Date.now() } : null;
  }

  function repeatedMove(event) {
    if (!lastMove || event.detail === 0) return null;
    if (Date.now() - lastMove.at > REPEAT_MOVE_MS) return null;
    if (Math.hypot(event.clientX - lastMove.x, event.clientY - lastMove.y) > REPEAT_MOVE_PX) return null;
    return lastMove;
  }

  // Captured, so a repeated move click never reaches whatever now sits under the pointer.
  tasksContainer.addEventListener('click', (e) => {
    const repeat = repeatedMove(e);
    if (!repeat) return;
    e.stopPropagation();
    e.preventDefault();
    repeat.at = Date.now();
    runAction(null, 'move', repeat.id, repeat.to, TASK_ACTIONS.find(a => a.action === 'move'));
  }, true);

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
      const { id, to } = btn.dataset;
      if (action === 'move') rememberMove(e, id, to);
      await runAction(btn, action, id, to, messages);
      return;
    }

    const mapBtn = e.target.closest('.btn-map-provider');
    if (mapBtn) {
      e.stopPropagation();
      openMapModal(mapBtn.dataset.domain);
      return;
    }
  });

  // Queues what the form holds. With `warn`, the server refuses a download that has already
  // finished and is still on disk, and the notice under the form offers to download it again.
  async function submitDownload({ warn }) {
    const url = inputUrl.value.trim();
    if (!url) return;

    const payload = {
      url: url,
      quality: selectQuality.value,
      format: selectFormat.value,
      warn_if_downloaded: warn
    };

    await withDisabled([btnSubmitDownload, btnDownloadAgain], async () => {
      let res;
      try {
        res = await fetch('/api/download', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(payload)
        });
      } catch (err) {
        showToast('Error connecting to server', 'error');
        return;
      }
      // An unhandled server error answers in plain text, not JSON.
      const data = await res.json().catch(() => null);
      if (data?.already_downloaded) {
        downloadAgainText.textContent = apiError(data, 'You already downloaded this');
        downloadAgain.hidden = false;
        return;
      }
      downloadAgain.hidden = true;
      if (!res.ok || !data?.success) {
        showToast(apiError(data, 'Failed to queue download'), 'error');
        return;
      }
      showToast('Download queued successfully!', 'success');
      inputUrl.value = '';
      fetchQueue();
    });
  }

  // Add Download Form
  formDownload.addEventListener('submit', (e) => {
    e.preventDefault();
    submitDownload({ warn: true });
  });
  btnDownloadAgain.addEventListener('click', async () => {
    await submitDownload({ warn: false });
    // The button is hidden now unless the server could not be reached.
    if (downloadAgain.hidden) inputUrl.focus({ preventScroll: true });
  });
  // The notice is about the link, quality and format that were sent, not about edited ones.
  formDownload.addEventListener('input', () => { downloadAgain.hidden = true; });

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
