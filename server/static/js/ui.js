export function escapeHtml(str) {
  if (str === null || str === undefined) return '';
  return String(str)
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#039;');
}

export function sanitizeMediaUrl(url) {
  if (!url || typeof url !== 'string') return '';
  const trimmed = url.trim();
  try {
    const parsed = new URL(trimmed, window.location.origin);
    if (parsed.protocol === 'http:' || parsed.protocol === 'https:' || parsed.protocol === 'data:') {
      return escapeHtml(trimmed);
    }
  } catch (e) {
    // Invalid URL scheme
  }
  return '';
}

// The URL, trimmed, when it is an absolute http(s) address; '' otherwise. Use it before
// putting task data into an href, so a javascript: or data: URL never becomes a link.
export function httpUrl(url) {
  if (!url || typeof url !== 'string') return '';
  const trimmed = url.trim();
  try {
    const { protocol } = new URL(trimmed);
    return (protocol === 'http:' || protocol === 'https:') ? trimmed : '';
  } catch (e) {
    return '';
  }
}

// Copies text to the clipboard and resolves to whether it worked. The dashboard is served
// from 127.0.0.1, a secure context, so the Clipboard API is normally there; the hidden
// textarea covers browsers that lack it or refuse the write.
export async function copyText(text) {
  try {
    if (navigator.clipboard && window.isSecureContext) {
      await navigator.clipboard.writeText(text);
      return true;
    }
  } catch (e) {
    // Fall back to execCommand below.
  }
  const area = document.createElement('textarea');
  area.value = text;
  area.setAttribute('readonly', '');
  area.style.position = 'fixed';
  area.style.opacity = '0';
  document.body.appendChild(area);
  area.select();
  try {
    return document.execCommand('copy');
  } catch (e) {
    return false;
  } finally {
    area.remove();
  }
}

// Toast notification helper
export function showToast(message, type = 'info') {
  const container = document.getElementById('toast-container');
  const toast = document.createElement('div');
  toast.className = `toast ${type}`;
  toast.textContent = message;
  container.appendChild(toast);
  setTimeout(() => {
    toast.style.opacity = '0';
    toast.style.transform = 'translateY(10px)';
    toast.style.transition = 'all 0.3s ease';
    setTimeout(() => toast.remove(), 300);
  }, 3500);
}


// FastAPI validation bodies may contain captured inputs; display only safe messages.
export function apiError(body, fallback) {
  if (!body || typeof body !== 'object') return fallback;
  if (typeof body.error === 'string') return body.error;
  if (typeof body.detail === 'string') return body.detail;
  if (Array.isArray(body.detail)) {
    const messages = body.detail.filter(item => item && typeof item.msg === 'string').map(item => {
      // The server's own validators (server/models.py) write whole sentences; pydantic only prefixes them.
      if (item.type === 'value_error') return item.msg.replace(/^Value error, /, '');
      const location = Array.isArray(item.loc) ? item.loc.filter(part => typeof part === 'string' || typeof part === 'number').filter(part => part !== 'body').join('.') : '';
      return location ? `${location}: ${item.msg}` : item.msg;
    });
    return messages.length ? messages.join('; ') : fallback;
  }
  return fallback;
}

// A provider's ID, derived from its display name. The settings form, the quick mapping
// modal and the server (server/config.py _provider_id) must agree, or a re-saved provider
// would become a new one. Letters of any script count; a name with none is its own ID.
export function providerId(name) {
  const lowered = String(name || '').trim().toLowerCase();
  return lowered.replace(/[^\p{L}\p{N}_-]/gu, '') || lowered;
}

// Runs `task` with the buttons disabled, so a second click or Enter cannot submit twice.
// Disabling a button drops its focus; it is given back unless focus has moved on.
export async function withDisabled(buttons, task) {
  const focused = buttons.find(btn => btn === document.activeElement);
  const wasDisabled = buttons.map(btn => btn.disabled);
  buttons.forEach(btn => { btn.disabled = true; });
  try {
    return await task();
  } finally {
    buttons.forEach((btn, i) => { btn.disabled = wasDisabled[i]; });
    if (focused && (!document.activeElement || document.activeElement === document.body)) {
      focused.focus({ preventScroll: true });
    }
  }
}

// A number input's value as an integer clamped to the min/max the server rendered into
// it (server/config.py owns the bounds); null when blank or not a number.
export function clampedInt(input) {
  const value = parseInt(input.value, 10);
  if (Number.isNaN(value)) return null;
  const min = parseInt(input.min, 10);
  const max = parseInt(input.max, 10);
  let clamped = value;
  if (!Number.isNaN(min)) clamped = Math.max(min, clamped);
  if (!Number.isNaN(max)) clamped = Math.min(max, clamped);
  return clamped;
}
