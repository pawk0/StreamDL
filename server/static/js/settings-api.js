import { apiError } from './ui.js';

// The dashboard's only client for /api/settings. The server answers both calls with the
// complete, normalized settings (server/config.py fills every default), so callers read
// values as given and never supply fallbacks of their own.

async function request(init, fallback) {
  let res;
  let body = null;
  try {
    res = await fetch('/api/settings', init);
    body = await res.json().catch(() => null);
  } catch (err) {
    console.error(err);
    throw new Error(fallback);
  }
  if (!res.ok || !body?.success || !body.settings) {
    const error = new Error(apiError(body, fallback));
    error.conflict = res.status === 409;
    throw error;
  }
  return body.settings;
}

// Resolves to the saved settings; rejects with an Error whose message is safe to show.
export function loadSettings(fallback = 'Failed to load settings') {
  return request(undefined, fallback);
}

// Saves only the keys in `patch` (the server keeps every other setting as stored) and
// resolves to the settings after the save; rejects like loadSettings. Send just the keys
// the caller edits, so a save cannot overwrite a change made in another tab.
// `providers` replaces the whole list: send the list it was edited from along with it as
// `expected_providers`. If the saved list has changed since, nothing is saved and the
// error has `conflict` set.
export function saveSettings(patch, fallback = 'Failed to save settings') {
  return request({
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(patch),
  }, fallback);
}
