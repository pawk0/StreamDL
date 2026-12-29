import { escapeHtml, httpUrl, sanitizeMediaUrl } from './ui.js';

// Line icon in the text's colour; decorative, since the words beside it say the same.
function icon(shapes) {
  return `<svg class="inline-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${shapes}</svg>`;
}

const ICONS = {
  bolt: icon('<polygon points="13 2 3 14 12 14 11 22 21 10 12 10 13 2"></polygon>'),
  layers: icon('<polygon points="12 2 2 7 12 12 22 7 12 2"></polygon><polyline points="2 17 12 22 22 17"></polyline><polyline points="2 12 12 17 22 12"></polyline>'),
  hourglass: icon('<path d="M5 2h14M5 22h14M7 2v4a5 5 0 0 0 10 0V2M7 22v-4a5 5 0 0 1 10 0v4"></path>'),
  clock: icon('<circle cx="12" cy="12" r="10"></circle><polyline points="12 6 12 12 16 14"></polyline>'),
  check: icon('<polyline points="20 6 9 17 4 12"></polyline>'),
  // The hard drive of the "Free Space" card in index.html.
  drive: icon('<path d="M22 12H2M5.45 5.11L2 12v6a2 2 0 0 0 2 2h16a2 2 0 0 0 2-2v-6l-3.45-6.89A2 2 0 0 0 16.76 4H7.24a2 2 0 0 0-1.79 1.11zM6 16h.01M10 16h.01"></path>'),
  film: icon('<rect x="2" y="3" width="20" height="18" rx="2"></rect><path d="M7 3v18M17 3v18M2 12h20M2 7.5h5M2 16.5h5M17 7.5h5M17 16.5h5"></path>'),
  warning: icon('<path d="M10.3 3.9 1.8 18a2 2 0 0 0 1.7 3h17a2 2 0 0 0 1.7-3L13.7 3.9a2 2 0 0 0-3.4 0z"></path><path d="M12 9v4M12 17h.01"></path>'),
  globe: icon('<circle cx="12" cy="12" r="10"></circle><path d="M2 12h20M12 2a15 15 0 0 1 0 20M12 2a15 15 0 0 0 0 20"></path>'),
};

// Every *_STATUSES list mirrors the set of the same name in server/task.py
// (tests/server/test_dashboard_statuses.py checks them).
const ACTIVE_STATUSES = ['downloading', 'processing', 'pausing', 'resuming'];
const LIVE_STATUSES = ['queued', 'paused', ...ACTIVE_STATUSES];
const FINAL_STATUSES = ['completed', 'failed', 'cancelled'];
// Tasks the Pause button shows for (see canPause).
const PAUSABLE_STATUSES = ['queued', 'downloading', 'processing'];

// Queue reordering buttons; `to` is the position sent to /api/move/{id}?to=...
const MOVE_BUTTONS = [
  { to: 'top', label: 'Move to top of queue', path: 'M5 4h14M12 20V9M6 14l6-6 6 6' },
  { to: 'up', label: 'Move up in queue', path: 'M12 19V5M6 11l6-6 6 6' },
  { to: 'down', label: 'Move down in queue', path: 'M12 5v14M6 13l6 6 6-6' },
  { to: 'bottom', label: 'Move to bottom of queue', path: 'M5 20h14M12 4v11M6 10l6 6 6-6' },
];

// Move buttons for the queued task at `position` (1-based) of `queuedCount`; the ends are disabled.
function moveButtonsHtml(taskId, position, queuedCount) {
  if (queuedCount < 2) return '';
  const buttons = MOVE_BUTTONS.map(({ to, label, path }) => {
    const atEnd = (to === 'top' || to === 'up') ? position === 1 : position === queuedCount;
    return `<button class="btn btn-ghost btn-sm btn-move" data-id="${escapeHtml(taskId)}" data-to="${to}" title="${label}" aria-label="${label}"${atEnd ? ' disabled' : ''}>`
      + `<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="${path}"></path></svg>`
      + '</button>';
  });
  return `<span class="queue-moves" role="group" aria-label="Queue position">${buttons.join('')}</span>`;
}

const COPY_ICON = '<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="9" y="9" width="13" height="13" rx="2"></rect><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"></path></svg>';

// One labelled URL line with a copy button. `href` turns the URL into a link that opens in
// a new tab without sending a Referer.
function urlRowHtml(kind, label, url, href = '') {
  const text = escapeHtml(url);
  const value = href
    ? `<a class="task-url-text" href="${escapeHtml(href)}" target="_blank" rel="noopener noreferrer" title="${text}">${text}</a>`
    : `<span class="task-url-text" title="${text}">${text}</span>`;
  const what = `${label} URL`;
  return `<div class="task-url task-url-${kind}"><span class="task-url-label">${label}</span>${value}`
    + `<button type="button" class="btn-copy" data-copy="${text}" data-what="${what}" title="Copy ${what.toLowerCase()}" aria-label="Copy ${what.toLowerCase()}">${COPY_ICON}</button></div>`;
}

// The page line, when the task knows a webpage other than the stream itself, then the stream line.
function urlRowsHtml(task) {
  const pageUrl = httpUrl(task.page_url);
  const pageRow = pageUrl && pageUrl !== task.url ? urlRowHtml('page', 'Page', pageUrl, pageUrl) : '';
  return pageRow + urlRowHtml('stream', 'Stream', task.url || '');
}

// Where a size estimate came from (estimate_kind in server/diskspace.py), and whether it is exact.
const ESTIMATE_KINDS = {
  exact: { exact: true, title: 'Download size reported by the source' },
  measured: { exact: true, title: 'Download size measured from the server response' },
  approx: { exact: false, title: 'Approximate download size reported by the source' },
  bitrate: { exact: false, title: 'Download size estimated from bitrate and duration' },
  hint: { exact: false, title: 'Size the browser saw; the download may pick another version' },
  stated: { exact: false, title: 'Size the page states for this file; rounded, and the download may pick another version' },
};
const ROUGH_ESTIMATE = { exact: false, title: 'Estimated download size' };

// A queued task's estimated download size, once one is known or the lookup has finished.
function sizeEstimateHtml(task) {
  if (task.estimated_str) {
    const kind = ESTIMATE_KINDS[task.estimate_kind] || ROUGH_ESTIMATE;
    const text = (kind.exact ? '' : '≈ ') + task.estimated_str;
    return `<span class="task-size-estimate" title="${escapeHtml(kind.title)}">${escapeHtml(text)}</span>`;
  }
  // A resumed or retried task keeps the size its earlier run reported (yt-dlp's total, which
  // may itself be an estimate); remaining_bytes in server/task.py falls back to it the same way.
  if (task.total_bytes > 0 && task.total_str) {
    return `<span class="task-size-estimate" title="Download size reported when this download last ran">≈ ${escapeHtml(task.total_str)}</span>`;
  }
  if (task.size_checked) {
    return '<span class="task-size-estimate task-size-unknown" title="The source does not report its size">Size unknown</span>';
  }
  return '';
}

// Fragment requests a fragmented (HLS/DASH) download has in flight, as the server measures them;
// nothing for downloads without fragments.
function fragmentsHtml(task) {
  const n = task.active_fragments;
  if (!Number.isInteger(n) || n < 1) return '';
  const label = `${n} parallel fragment${n === 1 ? '' : 's'}`;
  return `<span class="task-fragments" title="Fragment requests in flight right now">${ICONS.layers}${label}</span>`;
}

// How a download is delivered (stream_type in server/streams.py); unknown types show no badge.
const STREAM_TYPES = {
  hls: { label: 'HLS', title: 'HLS stream: fragments, sped up by Parallel Fragments per Download' },
  dash: { label: 'DASH', title: 'DASH stream: fragments, sped up by Parallel Fragments per Download' },
  direct: { label: 'File', title: 'Direct file: one download, no fragments' },
};

function streamTypeHtml(task) {
  if (!Object.hasOwn(STREAM_TYPES, task.stream_type)) return '';
  const type = STREAM_TYPES[task.stream_type];
  return `<span class="badge badge-stream badge-stream-${task.stream_type}" title="${type.title}">${type.label}</span>`;
}

// Why a queued task is still waiting, as far as the snapshot shows: every download slot
// is busy, or its provider has reached its own limit. `busy` comes from slotUsage().
function queueWaitText(task, busy) {
  if (busy.global >= busy.maxConcurrent) {
    // A force-started or stopping task can take the count past the limit, so no "4/3".
    return `Waiting for a free download slot (all ${busy.maxConcurrent} in use)`;
  }
  const limit = task.provider_limit;
  const inUse = busy.providers.get(task.provider_id || '') || 0;
  if (Number.isInteger(limit) && limit > 0 && inUse >= limit) {
    return `Waiting for ${task.provider || 'this provider'} (limit ${limit} at a time)`;
  }
  return 'Waiting in queue for next available slot...';
}

// Slots running tasks hold, overall and per provider ID.
function slotUsage(tasks, maxConcurrent) {
  const providers = new Map();
  let global = 0;
  tasks.forEach(t => {
    if (!ACTIVE_STATUSES.includes(t.status)) return;
    global++;
    // A processing task has handed its provider slot on (DownloadTask.post_processing in
    // server/task.py) but still holds a global one.
    if (['downloading', 'pausing', 'resuming'].includes(t.status)) {
      const id = t.provider_id || '';
      providers.set(id, (providers.get(id) || 0) + 1);
    }
  });
  return { global, providers, maxConcurrent };
}

// Whether a finished download is being decoded to find damaged data; the bar then shows that.
function isVerifying(task) {
  return task.status === 'processing' && task.verifying === true;
}

// Whether every stream is downloaded and only finishing the file is left. The bar then shows
// how far the running step is, not the download.
function isPostProcessing(task) {
  return isVerifying(task) || (task.status === 'processing' && task.post_processing === true);
}

// The percentage the bar shows; not a number while a step cannot tell how far it is.
function shownProgress(task) {
  if (isVerifying(task)) return task.verify_progress;
  return isPostProcessing(task) ? task.processing_progress : task.progress;
}

// What a finished download is going through.
const PROCESSING_TEXTS = {
  merging: 'Merging audio and video',
  converting: 'Converting to MP3',
  remuxing: 'Converting to MKV',
};

function processingText(task) {
  if (isVerifying(task)) return 'Checking for damaged data';
  return PROCESSING_TEXTS[task.processing_step] || 'Finalizing & muxing audio/video';
}

// A running download whose size is still unknown, or a step after it that cannot tell how far
// it is: the bar has nothing to fill to.
function isIndeterminate(task) {
  if (isPostProcessing(task)) return typeof shownProgress(task) !== 'number';
  return task.status === 'downloading' && !(task.progress > 0) && !(task.total_bytes > 0);
}

// Controls a re-render may replace; after one, focus returns to the same control in the
// same card. `alt` is the control that takes a control's place (Pause turns into Resume).
const FOCUS_TARGETS = [
  { selector: '.btn-move', attr: 'to' },
  { selector: '.btn-pause', alt: '.btn-resume' },
  { selector: '.btn-resume', alt: '.btn-pause' },
  { selector: '.btn-start' },
  { selector: '.btn-cancel' },
  { selector: '.btn-retry' },
  { selector: '.btn-clear-task' },
  { selector: '.btn-open-file' },
  { selector: '.btn-copy', attr: 'what' },
  { selector: '.btn-map-provider' },
  { selector: 'a.task-url-text' },
];

// Where `el` sits inside a task card, so renderTasks can put focus back; null when it is elsewhere.
function focusSpot(container, el) {
  const card = el && el !== document.body && container.contains(el) ? el.closest('.task-item') : null;
  if (!card) return null;
  const target = FOCUS_TARGETS.find(({ selector }) => el.matches(selector));
  if (!target) return { id: card.dataset.id };
  const selector = target.attr && el.dataset[target.attr]
    ? `${target.selector}[data-${target.attr}="${CSS.escape(el.dataset[target.attr])}"]`
    : target.selector;
  return { id: card.dataset.id, selector, alt: target.alt };
}

// Puts focus back after a render dropped it: on the same control when it is still there and
// usable, else on its counterpart, else on the card itself, so the next Tab continues from
// there. Never on an unrelated control: a task moved up to the top must not leave focus on
// "Move down", where the next Enter would undo the move.
function restoreFocus(card, spot) {
  const usable = selector => {
    const el = selector && card.querySelector(selector);
    return el && !el.disabled ? el : null;
  };
  const target = usable(spot.selector) || usable(spot.alt);
  if (target) {
    target.focus({ preventScroll: true });
    return;
  }
  card.tabIndex = -1;
  card.focus({ preventScroll: true });
}

// Whether a finished download may be damaged or lack part of the video.
function hasWarning(task) {
  return task.status === 'completed' && Boolean(task.warning);
}

// Which tasks each filter tab shows, and what its empty list says.
const FILTERS = {
  all: {
    matches: () => true,
    title: 'No active downloads',
    text: 'Paste a video URL above or click the StreamDL browser extension icon while browsing any video website.',
  },
  active: {
    matches: t => LIVE_STATUSES.includes(t.status),
    title: 'Nothing downloading or queued',
    text: 'Running, queued and paused downloads appear here.',
  },
  completed: {
    matches: t => t.status === 'completed',
    title: 'No completed downloads',
    text: 'Finished downloads appear here, ready to play.',
  },
  // These stay in the Completed tab too.
  warnings: {
    matches: hasWarning,
    title: 'No downloads with warnings',
    text: 'Finished downloads that may be damaged or incomplete appear here.',
  },
  failed: {
    matches: t => t.status === 'failed',
    title: 'No failed downloads',
    text: 'Downloads that fail appear here so you can retry them.',
  },
  cancelled: {
    matches: t => t.status === 'cancelled',
    title: 'No cancelled downloads',
    text: 'Downloads you cancel appear here until you clear them.',
  },
};

// Tasks "Clear Finished" removes: failed tasks stay so they can be retried.
const CLEARABLE_STATUSES = ['completed', 'cancelled'];

// Second footer of the "Free Space" card: the extra disk space unfinished tasks (queued,
// running, paused) still need. Empty when nothing is unfinished.
function pendingNoteText(remainingSizeStr, unknownCount) {
  if (remainingSizeStr) {
    return `≈ ${remainingSizeStr} more needed${unknownCount > 0 ? ` + ${unknownCount} unknown` : ''}`;
  }
  if (!unknownCount) return '';
  return unknownCount === 1
    ? '1 unfinished download of unknown size'
    : `${unknownCount} unfinished downloads of unknown size`;
}

const THUMB_FALLBACK = '<svg width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><polygon points="5 3 19 12 5 21 5 3"></polygon></svg>';

function thumbHtml(task) {
  const src = sanitizeMediaUrl(task.thumbnail);
  return src ? `<img loading="lazy" referrerpolicy="no-referrer" src="${src}" alt="Thumbnail">` : THUMB_FALLBACK;
}

function statusLabel(task, queuePosition) {
  if (task.status === 'queued') return `Queued #${queuePosition}`;
  return task.status.charAt(0).toUpperCase() + task.status.slice(1);
}

// The host badge, with a "+" button when the host belongs to no configured provider.
function providerBadgeHtml(task, providers) {
  const id = (task.provider_id || '').toLowerCase();
  const isConfigured = providers.some(p => (p.id || '').toLowerCase() === id);
  const isDirect = !id || id === 'direct';
  const domain = escapeHtml(task.provider_id || task.provider);
  const mapButton = isConfigured || isDirect
    ? ''
    : `<button type="button" class="btn-map-provider" data-domain="${domain}" title="Map ${domain} to a provider" aria-label="Map ${domain} to a provider">+</button>`;
  return `<span class="badge badge-provider" title="Streaming Provider / Host"><span>${ICONS.globe}${escapeHtml(task.provider || 'Direct')}</span>${mapButton}</span>`;
}

// The class that styles the progress bar for the task's state; '' for a plain running bar.
function progressFillClass(task) {
  if (FINAL_STATUSES.includes(task.status)) return task.status;
  if (['paused', 'pausing', 'resuming'].includes(task.status)) return 'paused';
  return isIndeterminate(task) ? 'indeterminate' : '';
}

function progressHtml(task, label) {
  const width = task.status === 'completed' ? 100 : (shownProgress(task) || 0);
  const value = Math.round(Math.min(100, Math.max(0, Number(width) || 0)));
  // Without aria-valuenow a progressbar is indeterminate.
  const aria = isIndeterminate(task)
    ? `aria-valuetext="${isPostProcessing(task) ? escapeHtml(processingText(task)) : 'Size unknown'}"`
    : `aria-valuenow="${value}" aria-valuetext="${value}% ${isVerifying(task) ? 'checked for damaged data' : escapeHtml(label.toLowerCase())}"`;
  return `
    <div class="progress-bar-wrap" role="progressbar" aria-label="Download progress" aria-valuemin="0" aria-valuemax="100" ${aria}>
      <div class="progress-bar-fill ${progressFillClass(task)}" style="width: ${width}%;"></div>
    </div>
  `;
}

function downloadingMetricsHtml(task) {
  const eta = task.rate_limited === true
    ? `<span class="task-retry" title="The site asked for a pause (HTTP 429); requests resume when this reaches zero">${ICONS.hourglass}Retrying in ${escapeHtml(task.eta)}</span>`
    : `<span>${ICONS.clock}ETA: ${escapeHtml(task.eta)}</span>`;
  const percent = isIndeterminate(task)
    ? ''
    : `<span>${typeof task.progress === 'number' ? task.progress.toFixed(1) : '0.0'}%</span>`;
  return `
    <span>${escapeHtml(task.downloaded_str)} / ${escapeHtml(task.total_str)}</span>
    <span>${ICONS.bolt}${escapeHtml(task.speed)}</span>
    ${fragmentsHtml(task)}
    ${eta}
    ${percent}
  `;
}

// The line under the progress bar: what the task is doing, or why it is not. Failed and
// cancelled tasks have none. `busy` comes from slotUsage().
function metricsHtml(task, busy) {
  if (task.status === 'downloading') return downloadingMetricsHtml(task);
  if (task.status === 'processing') {
    const percent = isPostProcessing(task) && !isIndeterminate(task) ? `<span>${shownProgress(task).toFixed(1)}%</span>` : '';
    return `<span>${ICONS.film}${escapeHtml(processingText(task))}...</span>${percent}`;
  }
  if (task.status === 'pausing') return '<span>Stopping download safely...</span>';
  if (task.status === 'resuming') return '<span>Returning to the queue once the previous worker stops...</span>';
  if (task.status === 'paused') {
    // A task paused while still queued has nothing on disk, unless an earlier run left a partial file.
    return task.downloaded_bytes > 0
      ? '<span>Paused - partial download saved</span>'
      : '<span>Paused - not started yet</span>';
  }
  if (task.status === 'queued') {
    return `<span class="task-wait">${escapeHtml(queueWaitText(task, busy))}</span>${sizeEstimateHtml(task)}`;
  }
  if (task.status === 'completed') {
    const size = task.file_size_str
      ? `<span class="task-file-size" title="File size on disk">${ICONS.drive}${escapeHtml(task.file_size_str)}</span>`
      : '';
    return `<span>${ICONS.check}${escapeHtml(task.filename || 'Downloaded successfully')}</span>${size}`;
  }
  return '';
}

// Whether the server accepts a pause. A "processing" task may still have a stream to download;
// once it is post-processing, only finishing the file is left.
function canPause(task) {
  return PAUSABLE_STATUSES.includes(task.status) && !(task.status === 'processing' && task.post_processing);
}

// The card's buttons, in the order they appear; download-actions.js handles their clicks.
function actionsHtml(task, queuePosition, queuedCount) {
  const id = escapeHtml(task.id);
  const buttons = [];
  if (task.status === 'queued') {
    buttons.push(
      moveButtonsHtml(task.id, queuePosition, queuedCount),
      `<button class="btn btn-secondary btn-sm btn-start" data-id="${id}" title="Start now, ignoring concurrency limits" aria-label="Start download now">Start now</button>`,
    );
  }
  if (canPause(task)) {
    buttons.push(`<button class="btn btn-secondary btn-sm btn-pause" data-id="${id}" aria-label="Pause download">Pause</button>`);
  } else if (['paused', 'pausing'].includes(task.status)) {
    buttons.push(`<button class="btn btn-secondary btn-sm btn-resume" data-id="${id}" aria-label="Resume download">Resume</button>`);
  }
  if (LIVE_STATUSES.includes(task.status)) {
    buttons.push(`
      <button class="btn btn-danger btn-sm btn-cancel" data-id="${id}" title="Cancel download" aria-label="Cancel download">
        <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5"><line x1="18" y1="6" x2="6" y2="18"></line><line x1="6" y1="6" x2="18" y2="18"></line></svg>
        <span>Cancel</span>
      </button>
    `);
  }
  if (task.status === 'completed') {
    buttons.push(`
      <button class="btn btn-secondary btn-sm btn-open-file" data-id="${id}" title="Open Video File" aria-label="Open Video File">
        <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><polygon points="5 3 19 12 5 21 5 3"></polygon></svg>
        <span>Play</span>
      </button>
    `);
  }
  if (task.status === 'failed') {
    buttons.push(`<button class="btn btn-secondary btn-sm btn-retry" data-id="${id}" title="Retry download" aria-label="Retry download">Retry</button>`);
  }
  if (FINAL_STATUSES.includes(task.status)) {
    buttons.push(`<button class="btn btn-ghost btn-sm btn-clear-task" data-id="${id}" title="Clear task from list" aria-label="Clear task">Clear</button>`);
  }
  return buttons.join('');
}

// Why a task failed, or why a completed one may be damaged or lack part of the video.
function messageHtml(task) {
  if (task.status === 'failed' && task.error_message) {
    return `<div class="task-message task-error-text">${ICONS.warning}${escapeHtml(task.error_message)}</div>`;
  }
  if (hasWarning(task)) {
    return `<div class="task-message task-warning-text">${ICONS.warning}${escapeHtml(task.warning)}</div>`;
  }
  return '';
}

// A task card's markup. `queuePosition` is 1-based and only set for queued tasks; `busy`
// comes from slotUsage(). updateTaskCard finds the sections it updates by their classes.
function cardHtml(task, { queuePosition, queuedCount, busy, providers }) {
  const label = statusLabel(task, queuePosition);
  const badgeClass = `badge-${escapeHtml(task.status)}`;
  return `
    <div class="task-top">
      <div class="task-info">
        <div class="task-thumb">${thumbHtml(task)}</div>
        <div class="task-details">
          <div class="task-title" title="${escapeHtml(task.title)}">${escapeHtml(task.title)}</div>
          ${urlRowsHtml(task)}
        </div>
      </div>
      <div class="task-badges">
        ${providerBadgeHtml(task, providers)}
        ${streamTypeHtml(task)}
        <span class="badge badge-quality">${escapeHtml((task.quality || '').toUpperCase())} • ${escapeHtml((task.format || '').toUpperCase())}</span>
        <span class="badge ${badgeClass}">${escapeHtml(label)}</span>
      </div>
    </div>
    ${progressHtml(task, label)}
    <div class="task-bottom">
      <div class="task-metrics">${metricsHtml(task, busy)}</div>
      <div class="task-actions">${actionsHtml(task, queuePosition, queuedCount)}</div>
    </div>
    ${messageHtml(task)}
  `;
}

// Owns task rendering, filtering, and DOM reconciliation.
export function createTasksView() {
  // DOM Elements
  const statActive = document.getElementById('stat-active');
  const statActiveSpeed = document.getElementById('stat-active-speed');
  const statQueued = document.getElementById('stat-queued');
  const statCompleted = document.getElementById('stat-completed');
  const statConcurrency = document.getElementById('stat-concurrency');
  const diskCard = document.getElementById('stat-disk-card');
  const diskFree = document.getElementById('stat-disk-free');
  const diskMeter = document.getElementById('stat-disk-meter');
  const diskFill = document.getElementById('stat-disk-fill');
  const diskNote = document.getElementById('stat-disk-note');
  const diskPending = document.getElementById('stat-disk-pending');

  const countAll = document.getElementById('count-all');
  const countActive = document.getElementById('count-active');
  const countCompleted = document.getElementById('count-completed');
  const countWarnings = document.getElementById('count-warnings');
  const countFailed = document.getElementById('count-failed');
  const countCancelled = document.getElementById('count-cancelled');

  const tabBtns = document.querySelectorAll('.tab-btn');
  const btnClearFinished = document.getElementById('btn-clear-completed');

  const tasksContainer = document.getElementById('tasks-container');
  const emptyState = document.getElementById('empty-state');
  const emptyTitle = document.getElementById('empty-state-title');
  const emptyText = document.getElementById('empty-state-text');
  let currentFilter = 'all';
  let currentProviders = [];
  let currentTasks = [];
  let currentMaxConcurrent = 3;
  // A card to keep still on screen while it moves in the queue; see anchorTask().
  let anchor = null;
  // The control that lost focus by being disabled while its request runs. The browser drops
  // focus to the page then, before the render that replaces the control; renderTasks puts it
  // back. Any other focus change or click forgets it.
  let blurredSpot = null;
  // A thumbnail that fails to load gives way to the play icon. Image errors do not bubble, hence capture.
  tasksContainer.addEventListener('error', event => {
    const thumb = event.target.closest('.task-thumb');
    if (thumb) thumb.innerHTML = THUMB_FALLBACK;
  }, true);

  tasksContainer.addEventListener('focusout', event => {
    blurredSpot = event.target.disabled && !event.relatedTarget ? focusSpot(tasksContainer, event.target) : null;
  });
  document.addEventListener('focusin', () => { blurredSpot = null; });
  document.addEventListener('pointerdown', event => {
    if (!event.target.closest || !event.target.closest('.task-item button')) blurredSpot = null;
  });

  // The card of a task, or null when it is not shown.
  function cardFor(taskId) {
    return tasksContainer.querySelector(`.task-item[data-id="${CSS.escape(String(taskId))}"]`);
  }

  function updateUI(data) {
    currentProviders = data.providers || [];
    const tasks = data.tasks || [];
    currentTasks = tasks;
    const maxConcurrent = data.max_concurrent || 3;
    currentMaxConcurrent = maxConcurrent;

    // Calculate metrics
    let totalSpeedRaw = 0;
    let activeTasks = 0;
    let queuedTasks = 0;
    let completedTasks = 0;
    let failedTasks = 0;
    let cancelledTasks = 0;

    tasks.forEach(t => {
      if (ACTIVE_STATUSES.includes(t.status)) {
        activeTasks++;
        totalSpeedRaw += (t.speed_raw || 0);
      } else if (t.status === 'queued') {
        queuedTasks++;
      } else if (t.status === 'completed') {
        completedTasks++;
      } else if (t.status === 'failed') {
        failedTasks++;
      } else if (t.status === 'cancelled') {
        cancelledTasks++;
      }
    });

    // Update Stats
    statActive.textContent = activeTasks;
    statQueued.textContent = queuedTasks;
    statCompleted.textContent = completedTasks;
    statConcurrency.textContent = maxConcurrent;

    updateDisk(data.disk);
    updatePending(data);

    statActiveSpeed.textContent = totalSpeedRaw > 0
      ? `${formatSpeed(totalSpeedRaw)} total speed`
      : '0 B/s total speed';

    // Tab counts
    countAll.textContent = tasks.length;
    countActive.textContent = tasks.filter(t => LIVE_STATUSES.includes(t.status)).length;
    countCompleted.textContent = completedTasks;
    countWarnings.textContent = tasks.filter(hasWarning).length;
    countFailed.textContent = failedTasks;
    countCancelled.textContent = cancelledTasks;

    const clearable = tasks.filter(t => CLEARABLE_STATUSES.includes(t.status)).length;
    if (btnClearFinished) btnClearFinished.disabled = clearable === 0;

    renderFiltered();
  }

  function renderFiltered() {
    const filter = FILTERS[currentFilter] || FILTERS.all;
    if (emptyTitle) emptyTitle.textContent = filter.title;
    if (emptyText) emptyText.textContent = filter.text;
    renderTasks(currentTasks.filter(filter.matches));
  }

  // Switches the visible tab and re-renders from the last snapshot, so the list follows the
  // click at once, even while the server is unreachable.
  function setFilter(filter) {
    currentFilter = Object.hasOwn(FILTERS, filter) ? filter : 'all';
    tabBtns.forEach(btn => {
      const selected = btn.dataset.filter === currentFilter;
      btn.classList.toggle('active', selected);
      btn.setAttribute('aria-pressed', String(selected));
    });
    renderFiltered();
  }

  // Keeps the task's card where it is on screen through the re-render that moves it in the
  // queue, by scrolling the page with it. The pointer then stays on the card it clicked, so
  // a second click moves the same task again instead of the one that slid into its place.
  // Pass null to drop the anchor (the move failed).
  function anchorTask(taskId) {
    const card = taskId && cardFor(taskId);
    anchor = card
      ? { id: String(taskId), offset: card.getBoundingClientRect().top + window.scrollY, expires: Date.now() + 5000 }
      : null;
  }

  // After a render: once the anchored card has moved, scroll by as much and flash it.
  function applyAnchor() {
    if (!anchor) return;
    const card = cardFor(anchor.id);
    if (!card || Date.now() > anchor.expires) {
      anchor = null;
      return;
    }
    const delta = card.getBoundingClientRect().top + window.scrollY - anchor.offset;
    if (Math.abs(delta) < 1) return;
    anchor = null;
    window.scrollBy({ top: delta, behavior: 'instant' });
    card.classList.remove('task-moved');
    void card.offsetWidth; // Restart the animation when the same card moves again.
    card.classList.add('task-moved');
  }

  // Free space in the download folder; refused downloads are flagged once below the reserve.
  function updateDisk(disk) {
    if (!diskCard) return;
    if (!disk || typeof disk.free_bytes !== 'number') {
      diskCard.classList.remove('disk-low');
      diskFree.textContent = '--';
      diskFill.style.width = '0%';
      diskMeter.setAttribute('aria-valuenow', '0');
      diskNote.textContent = 'Free space unavailable';
      diskCard.removeAttribute('title');
      return;
    }
    const used = Math.min(100, Math.max(0, Number(disk.used_percent) || 0));
    diskFree.textContent = disk.free_str;
    diskFill.style.width = `${used}%`;
    diskMeter.setAttribute('aria-valuenow', String(used));
    diskCard.classList.toggle('disk-low', Boolean(disk.low));
    diskNote.textContent = disk.low
      ? `Below ${disk.min_free_str} reserve · new downloads refused`
      : `of ${disk.total_str} · ${Math.round(used)}% used`;
    diskCard.title = disk.path || '';
  }

  // Disk space unfinished tasks still need; flagged when it would eat into the free-space reserve.
  function updatePending(data) {
    if (!diskPending) return;
    const text = pendingNoteText(data.remaining_size_str, data.remaining_unknown_count || 0);
    diskPending.textContent = text;
    diskPending.hidden = !text;
    const disk = data.disk;
    const short = Boolean(text && disk && typeof disk.free_bytes === 'number'
      && (data.remaining_bytes || 0) + (disk.min_free_bytes || 0) > disk.free_bytes);
    diskPending.classList.toggle('disk-short', short);
    diskPending.title = short
      ? 'Unfinished downloads need more than the free space above the reserve'
      : 'Disk space unfinished downloads still need';
  }

  function formatSpeed(bytesPerSec) {
    if (bytesPerSec < 1024) return `${bytesPerSec.toFixed(0)} B/s`;
    if (bytesPerSec < 1024 ** 2) return `${(bytesPerSec / 1024).toFixed(1)} KB/s`;
    if (bytesPerSec < 1024 ** 3) return `${(bytesPerSec / 1024 ** 2).toFixed(1)} MB/s`;
    return `${(bytesPerSec / 1024 ** 3).toFixed(1)} GB/s`;
  }

  function updateTaskCard(card, html) {
    const template = document.createElement('template');
    template.innerHTML = html;
    if (!card._renderedSections) {
      card.innerHTML = html;
      card._renderedSections = {};
    }

    // Compare rendered markup, not live DOM: buttons may be disabled while
    // their request is pending. Progress refreshes must preserve those nodes.
    for (const selector of ['.task-top', '.task-metrics', '.task-actions']) {
      const nextHtml = template.content.querySelector(selector).innerHTML;
      if (card._renderedSections[selector] !== nextHtml) {
        card.querySelector(selector).innerHTML = nextHtml;
        card._renderedSections[selector] = nextHtml;
      }
    }
    const progress = card.querySelector('.progress-bar-fill');
    const nextProgress = template.content.querySelector('.progress-bar-fill');
    progress.className = nextProgress.className;
    progress.style.width = nextProgress.style.width;
    // The bar itself is updated in place, so its width animates; copy its ARIA state.
    const bar = card.querySelector('.progress-bar-wrap');
    const nextBar = template.content.querySelector('.progress-bar-wrap');
    for (const name of ['aria-valuenow', 'aria-valuetext']) {
      const value = nextBar.getAttribute(name);
      if (value === null) bar.removeAttribute(name);
      else if (bar.getAttribute(name) !== value) bar.setAttribute(name, value);
    }

    const message = card.querySelector('.task-message');
    const nextMessage = template.content.querySelector('.task-message');
    if (nextMessage && message) {
      message.className = nextMessage.className;
      // innerHTML, not textContent: the message starts with an icon.
      if (message.textContent !== nextMessage.textContent) message.innerHTML = nextMessage.innerHTML;
    } else if (nextMessage) {
      card.appendChild(nextMessage);
    } else if (message) {
      message.remove();
    }
  }

  function renderTasks(tasks) {
    const lostFocus = !document.activeElement || document.activeElement === document.body;
    const spot = focusSpot(tasksContainer, document.activeElement) || (lostFocus ? blurredSpot : null);
    renderCards(tasks);
    applyAnchor();
    if (!spot || tasksContainer.contains(document.activeElement)) return;
    if (document.activeElement && document.activeElement !== document.body) return;
    const card = cardFor(spot.id);
    if (!card) return;
    // A control still waiting on its request (download-actions.js marks it busy) is refocused
    // by its click handler once re-enabled.
    const same = spot.selector && card.querySelector(spot.selector);
    if (same && same.dataset.busy) return;
    restoreFocus(card, spot);
    blurredSpot = null;
  }

  function renderCards(tasks) {
    if (!tasks.length) {
      emptyState.style.display = 'block';
      const existingCards = tasksContainer.querySelectorAll('.task-item');
      existingCards.forEach(card => card.remove());
      if (!tasksContainer.contains(emptyState)) {
        tasksContainer.appendChild(emptyState);
      }
      return;
    }

    emptyState.style.display = 'none';

    const currentTaskIds = new Set(tasks.map(t => String(t.id)));

    // Remove cards that are no longer in the task list
    const existingCards = tasksContainer.querySelectorAll('.task-item');
    existingCards.forEach(card => {
      if (!currentTaskIds.has(card.dataset.id)) {
        card.remove();
      }
    });

    let nextQueuePosition = 1;
    // Every queued task is shown whenever any is: the Completed and Failed tabs show none.
    const queuedCount = tasks.filter(t => t.status === 'queued').length;
    // From every task, not just the filtered ones: running tasks hold slots on any tab.
    const busy = slotUsage(currentTasks, currentMaxConcurrent);
    let previousCard = null;
    const selection = window.getSelection();

    tasks.forEach(task => {
      const taskId = String(task.id);
      let card = cardFor(taskId);
      if (!card) {
        card = document.createElement('div');
        card.className = 'task-item';
        card.dataset.id = taskId;
      }

      const html = cardHtml(task, {
        queuePosition: task.status === 'queued' ? nextQueuePosition++ : null,
        queuedCount,
        busy,
        providers: currentProviders,
      });

      // Keep selected text nodes alive until the user finishes copying.
      const hasSelection = selection && !selection.isCollapsed
        && selection.containsNode(card, true);
      if (!hasSelection && card._lastHtml !== html) {
        updateTaskCard(card, html);
        card._lastHtml = html;
      }

      // Re-inserting even an unchanged card clears the browser's selection.
      const nextCard = previousCard
        ? previousCard.nextElementSibling
        : tasksContainer.querySelector('.task-item');
      if (card !== nextCard) {
        tasksContainer.insertBefore(card, nextCard);
      }
      previousCard = card;
    });
  }

  return { update: updateUI, setFilter, anchorTask };
}
