import {
  ACTIVE_STATUSES, LIVE_STATUSES, THUMB_FALLBACK, cardHtml, hasWarning, slotUsage,
} from './task-card.js';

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
