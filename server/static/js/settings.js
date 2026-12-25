import { clampedInt, copyText, escapeHtml, providerId, showToast, withDisabled } from './ui.js';
import { loadSettings, saveSettings } from './settings-api.js';

export function initSettings({ refresh: fetchQueue }, { onSaved } = {}) {
  // Settings Modal Elements
  const modalSettings = document.getElementById('modal-settings');
  const btnOpenSettings = document.getElementById('btn-open-settings');
  const btnCloseSettings = document.getElementById('btn-close-settings');
  const btnCancelSettings = document.getElementById('btn-cancel-settings');
  const formSettings = document.getElementById('form-settings');
  const btnSaveSettings = formSettings.querySelector('[type="submit"]');
  const settingConcurrency = document.getElementById('setting-concurrency');
  const valConcurrency = document.getElementById('val-concurrency');
  const settingProviderConcurrency = document.getElementById('setting-provider-concurrency');
  const valProviderConcurrency = document.getElementById('val-provider-concurrency');
  const settingFragmentConcurrency = document.getElementById('setting-fragment-concurrency');
  const valFragmentConcurrency = document.getElementById('val-fragment-concurrency');
  const providersList = document.getElementById('providers-list');
  const btnAddProvider = document.getElementById('btn-add-provider');
  const settingFolder = document.getElementById('setting-folder');
  const settingQuality = document.getElementById('setting-quality');
  const settingFormat = document.getElementById('setting-format');
  const settingTlsMode = document.getElementById('setting-tls-mode');
  const settingMinFreeSpace = document.getElementById('setting-min-free-space');
  const settingDeepVerify = document.getElementById('setting-deep-verify');
  // Disabled (and shown on) when VIDEO_DL_DEBUG keeps debug logging on for the whole run.
  const settingDebugLogging = document.getElementById('setting-debug-logging');
  const settingRedactLogs = document.getElementById('setting-redact-logs');
  const btnCopyLog = document.getElementById('btn-copy-log');

  // The settings the open dialog was filled from; a save sends only what differs from them.
  let loaded = null;

  function copyBounds(source, target) {
    target.min = source.min;
    target.max = source.max;
  }

  function buildProviderCard(p = {}) {
    const card = document.createElement('div');
    card.className = 'provider-card';
    const patternsStr = Array.isArray(p.patterns) ? p.patterns.join(', ') : (p.patterns || '');
    const limit = Number.isInteger(p.max_concurrent) ? p.max_concurrent : '';
    const defaultLimit = settingProviderConcurrency.value;
    const fragments = Number.isInteger(p.max_fragments) ? p.max_fragments : '';
    const defaultFragments = settingFragmentConcurrency.value;
    const delay = Number.isInteger(p.request_delay_ms) ? p.request_delay_ms : '';
    card.innerHTML = `
      <div class="provider-card-header">
        <div class="provider-field flex-grow">
          <span class="provider-field-label">Provider Name</span>
          <input type="text" class="provider-name-input" placeholder="e.g. Doodstream" value="${escapeHtml(p.name || '')}">
        </div>
        <div class="provider-field limit-field">
          <span class="provider-field-label">Max Limit</span>
          <input type="number" class="provider-limit-input" value="${limit}"
            placeholder="${escapeHtml(defaultLimit)}" title="Simultaneous downloads for this provider. Leave blank to use the global per-provider default.">
        </div>
        <div class="provider-field limit-field">
          <span class="provider-field-label">Fragments</span>
          <input type="number" class="provider-fragments-input" value="${fragments}"
            placeholder="${escapeHtml(defaultFragments)}" title="Parallel fragments per download. Leave blank to use the global setting.">
        </div>
        <div class="provider-field limit-field">
          <span class="provider-field-label">Delay (ms)</span>
          <input type="number" class="provider-delay-input" value="${delay}" step="50" placeholder="0"
            title="Least time between requests to one host, shared by all of this provider's downloads. Raise it for hosts that answer HTTP 429 (Too Many Requests). Leave blank for no delay.">
        </div>
        <div class="provider-field action-field">
          <span class="provider-field-label">&nbsp;</span>
          <button type="button" class="btn-remove-provider" title="Delete Provider" aria-label="Delete Provider">
            <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5"><polyline points="3 6 5 6 21 6"></polyline><path d="M19 6v14a2 2 0 0 1-2 2H7a2 2 0 0 1-2-2V6m3 0V4a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2"></path></svg>
          </button>
        </div>
      </div>
      <div class="provider-field full-width">
        <span class="provider-field-label">Domain Patterns (comma-separated wildcards)</span>
        <input type="text" class="provider-patterns-input" placeholder="${p.name ? 'e.g. *dood.to*, *cloudatacdn.com*' : 'e.g. *domain.com*, *keyword*'}" value="${escapeHtml(patternsStr)}">
      </div>
    `;
    // A provider's limits share the bounds of the global sliders they override.
    copyBounds(settingProviderConcurrency, card.querySelector('.provider-limit-input'));
    copyBounds(settingFragmentConcurrency, card.querySelector('.provider-fragments-input'));
    const delayInput = card.querySelector('.provider-delay-input');
    delayInput.min = providersList.dataset.delayMin;
    delayInput.max = providersList.dataset.delayMax;
    card.querySelector('.btn-remove-provider').onclick = () => card.remove();
    return card;
  }

  function renderProviderRows(providers) {
    providersList.innerHTML = '';
    providers.forEach(p => providersList.appendChild(buildProviderCard(p)));
  }

  if (btnAddProvider) {
    btnAddProvider.addEventListener('click', () => {
      const card = buildProviderCard();
      providersList.appendChild(card);
      card.querySelector('.provider-name-input').focus();
    });
  }

  // Settings Modal Events
  btnOpenSettings.addEventListener('click', async () => {
    let settings;
    try {
      settings = await loadSettings();
    } catch (err) {
      showToast(err.message, 'error');
      return;
    }
    loaded = settings;
    settingConcurrency.value = settings.max_concurrent;
    valConcurrency.textContent = settingConcurrency.value;
    settingProviderConcurrency.value = settings.max_concurrent_per_provider;
    valProviderConcurrency.textContent = settingProviderConcurrency.value;
    settingFragmentConcurrency.value = settings.concurrent_fragment_downloads;
    valFragmentConcurrency.textContent = settingFragmentConcurrency.value;
    settingFolder.value = settings.download_dir;
    settingQuality.value = settings.default_quality;
    settingFormat.value = settings.default_format;
    settingTlsMode.value = settings.tls_mode;
    settingMinFreeSpace.value = settings.min_free_space_mb;
    settingDeepVerify.checked = settings.deep_verify;
    if (!settingDebugLogging.disabled) settingDebugLogging.checked = settings.debug_logging;
    settingRedactLogs.checked = settings.redact_logs;
    renderProviderRows(settings.providers);
    modalSettings.classList.add('open');
  });

  function closeModal() {
    modalSettings.classList.remove('open');
  }

  btnCloseSettings.addEventListener('click', closeModal);
  btnCancelSettings.addEventListener('click', closeModal);
  modalSettings.addEventListener('click', (e) => {
    if (e.target === modalSettings) closeModal();
  });

  btnCopyLog.addEventListener('click', () => withDisabled([btnCopyLog], async () => {
    let log;
    try {
      const res = await fetch('/api/logs');
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      log = await res.text();
    } catch (err) {
      console.error(err);
      showToast('Failed to load the log', 'error');
      return;
    }
    if (!log) {
      showToast('The log is empty', 'info');
      return;
    }
    const copied = await copyText(log);
    showToast(copied ? 'Redacted log copied' : 'Could not copy to the clipboard', copied ? 'success' : 'error');
  }));

  settingConcurrency.addEventListener('input', () => {
    valConcurrency.textContent = settingConcurrency.value;
  });

  settingProviderConcurrency.addEventListener('input', () => {
    valProviderConcurrency.textContent = settingProviderConcurrency.value;
    providersList.querySelectorAll('.provider-limit-input').forEach(input => {
      input.placeholder = settingProviderConcurrency.value;
    });
  });

  settingFragmentConcurrency.addEventListener('input', () => {
    valFragmentConcurrency.textContent = settingFragmentConcurrency.value;
    providersList.querySelectorAll('.provider-fragments-input').forEach(input => {
      input.placeholder = settingFragmentConcurrency.value;
    });
  });

  // Reads the provider cards. A card left entirely blank is skipped; one that would be lost
  // or clash with another is reported and focused instead, and the result is null.
  function collectProviders() {
    const providerCards = providersList.querySelectorAll('.provider-card');
    const providers = [];
    const reject = (nameInput, message) => {
      showToast(message, 'error');
      nameInput.focus();
      return null;
    };
    for (const card of providerCards) {
      const nameInput = card.querySelector('.provider-name-input');
      const name = nameInput.value.trim();
      const patternsRaw = card.querySelector('.provider-patterns-input').value.trim();
      if (!name) {
        if ([...card.querySelectorAll('input')].some(input => input.value.trim())) {
          return reject(nameInput, 'Enter a name for the provider, or delete it');
        }
        continue;
      }
      const id = providerId(name);
      const clash = providers.find(p => p.id === id);
      if (clash) {
        return reject(nameInput, clash.name === name
          ? `Provider "${name}" is listed twice; rename or delete one`
          : `Provider names "${clash.name}" and "${name}" are too similar; rename or delete one`);
      }
      providers.push({
        id,
        name: name,
        patterns: patternsRaw.split(',').map(x => x.trim()).filter(Boolean),
        max_concurrent: clampedInt(card.querySelector('.provider-limit-input')),
        max_fragments: clampedInt(card.querySelector('.provider-fragments-input')),
        request_delay_ms: clampedInt(card.querySelector('.provider-delay-input'))
      });
    }
    return providers;
  }

  // Whether the cards' providers differ from the loaded ones, compared in the cards' shape.
  function providersChanged(providers) {
    const shape = list => JSON.stringify(list.map(p => [
      p.name, p.patterns, p.max_concurrent ?? null, p.max_fragments ?? null, p.request_delay_ms ?? null,
    ]));
    return shape(providers) !== shape(loaded.providers);
  }

  formSettings.addEventListener('submit', async (e) => {
    e.preventDefault();
    const providers = collectProviders();
    if (!providers) return;

    const updated = {
      max_concurrent: parseInt(settingConcurrency.value, 10),
      max_concurrent_per_provider: parseInt(settingProviderConcurrency.value, 10),
      concurrent_fragment_downloads: parseInt(settingFragmentConcurrency.value, 10),
      download_dir: settingFolder.value.trim(),
      default_quality: settingQuality.value,
      default_format: settingFormat.value,
      tls_mode: settingTlsMode.value,
      deep_verify: settingDeepVerify.checked,
      redact_logs: settingRedactLogs.checked,
    };
    if (!settingDebugLogging.disabled) updated.debug_logging = settingDebugLogging.checked;
    const reserve = clampedInt(settingMinFreeSpace);
    if (reserve !== null) updated.min_free_space_mb = reserve;

    // Unchanged settings are left out, so this save cannot undo a change made in another tab.
    const patch = Object.fromEntries(Object.entries(updated).filter(([key, value]) => value !== loaded[key]));
    if (providersChanged(providers)) {
      patch.providers = providers;
      patch.expected_providers = loaded.providers;
    }

    let saved;
    try {
      saved = await withDisabled([btnSaveSettings], () => saveSettings(patch));
    } catch (err) {
      showToast(err.message, 'error');
      return;
    }
    showToast('Settings saved successfully!', 'success');
    if (onSaved) onSaved(saved);
    closeModal();
    fetchQueue();
  });

  return { close: closeModal };
}
