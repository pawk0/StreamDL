// Builds a task card's markup from a task's snapshot; tasks-view.js puts it on the page.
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
export const ACTIVE_STATUSES = ['downloading', 'processing', 'pausing', 'resuming'];
export const LIVE_STATUSES = ['queued', 'paused', ...ACTIVE_STATUSES];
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
export function slotUsage(tasks, maxConcurrent) {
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

// Whether a finished download may be damaged or lack part of the video.
export function hasWarning(task) {
  return task.status === 'completed' && Boolean(task.warning);
}

export const THUMB_FALLBACK = '<svg width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><polygon points="5 3 19 12 5 21 5 3"></polygon></svg>';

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
export function cardHtml(task, { queuePosition, queuedCount, busy, providers }) {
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
