import { apiError, clampedInt, escapeHtml, providerId, showToast } from './ui.js';

export function initSettings({ refresh: fetchQueue }, { onSaved } = {}) {
  // Settings Modal Elements
  const modalSettings = document.getElementById('modal-settings');
  const btnOpenSettings = document.getElementById('btn-open-settings');
  const btnCloseSettings = document.getElementById('btn-close-settings');
  const btnCancelSettings = document.getElementById('btn-cancel-settings');
  const formSettings = document.getElementById('form-settings');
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

  function copyBounds(source, target) {
    if (!source) return;
    target.min = source.min;
    target.max = source.max;
  }

  function buildProviderCard(p = {}) {
    const card = document.createElement('div');
    card.className = 'provider-card';
    const patternsStr = Array.isArray(p.patterns) ? p.patterns.join(', ') : (p.patterns || '');
    const limit = Number.isInteger(p.max_concurrent) ? p.max_concurrent : '';
    const defaultLimit = settingProviderConcurrency ? settingProviderConcurrency.value : '1';
    const fragments = Number.isInteger(p.max_fragments) ? p.max_fragments : '';
    const defaultFragments = settingFragmentConcurrency ? settingFragmentConcurrency.value : '1';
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
    card.querySelector('.btn-remove-provider').onclick = () => card.remove();
    return card;
  }

  function renderProviderRows(providers) {
    providersList.innerHTML = '';
    (providers || []).forEach(p => providersList.appendChild(buildProviderCard(p)));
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
    try {
      const res = await fetch('/api/settings');
      const data = await res.json();
      if (data.settings) {
        settingConcurrency.value = data.settings.max_concurrent || 3;
        valConcurrency.textContent = settingConcurrency.value;
        if (settingProviderConcurrency) {
          settingProviderConcurrency.value = data.settings.max_concurrent_per_provider || 1;
          valProviderConcurrency.textContent = settingProviderConcurrency.value;
        }
        if (settingFragmentConcurrency) {
          settingFragmentConcurrency.value = data.settings.concurrent_fragment_downloads || 1;
          valFragmentConcurrency.textContent = settingFragmentConcurrency.value;
        }
        settingFolder.value = data.settings.download_dir || '';
        settingQuality.value = data.settings.default_quality || 'best';
        settingFormat.value = data.settings.default_format || 'mp4';
        if (settingTlsMode) {
          settingTlsMode.value = data.settings.tls_mode || 'auto';
        }
        if (settingMinFreeSpace) {
          const reserve = data.settings.min_free_space_mb;
          settingMinFreeSpace.value = Number.isInteger(reserve) ? reserve : 500;
        }

        renderProviderRows(data.settings.providers || []);
      }
      modalSettings.classList.add('open');
    } catch (e) {
      showToast('Failed to load settings', 'error');
    }
  });

  function closeModal() {
    modalSettings.classList.remove('open');
  }

  btnCloseSettings.addEventListener('click', closeModal);
  btnCancelSettings.addEventListener('click', closeModal);
  modalSettings.addEventListener('click', (e) => {
    if (e.target === modalSettings) closeModal();
  });

  settingConcurrency.addEventListener('input', () => {
    valConcurrency.textContent = settingConcurrency.value;
  });

  if (settingProviderConcurrency) {
    settingProviderConcurrency.addEventListener('input', () => {
      valProviderConcurrency.textContent = settingProviderConcurrency.value;
      providersList.querySelectorAll('.provider-limit-input').forEach(input => {
        input.placeholder = settingProviderConcurrency.value;
      });
    });
  }

  if (settingFragmentConcurrency) {
    settingFragmentConcurrency.addEventListener('input', () => {
      valFragmentConcurrency.textContent = settingFragmentConcurrency.value;
      providersList.querySelectorAll('.provider-fragments-input').forEach(input => {
        input.placeholder = settingFragmentConcurrency.value;
      });
    });
  }

  formSettings.addEventListener('submit', async (e) => {
    e.preventDefault();

    // Collect providers
    const providerCards = providersList.querySelectorAll('.provider-card, .provider-row');
    const providers = [];
    providerCards.forEach(card => {
      const name = card.querySelector('.provider-name-input').value.trim();
      const patternsRaw = card.querySelector('.provider-patterns-input').value.trim();
      const fragmentsInput = card.querySelector('.provider-fragments-input');
      if (name) {
        const patterns = patternsRaw.split(',').map(x => x.trim()).filter(Boolean);
        providers.push({
          id: providerId(name),
          name: name,
          patterns: patterns,
          max_concurrent: clampedInt(card.querySelector('.provider-limit-input')),
          max_fragments: fragmentsInput ? clampedInt(fragmentsInput) : null
        });
      }
    });

    const updated = {
      max_concurrent: parseInt(settingConcurrency.value, 10),
      max_concurrent_per_provider: settingProviderConcurrency ? parseInt(settingProviderConcurrency.value, 10) : 1,
      concurrent_fragment_downloads: settingFragmentConcurrency ? parseInt(settingFragmentConcurrency.value, 10) : 1,
      providers: providers,
      download_dir: settingFolder.value.trim(),
      default_quality: settingQuality.value,
      default_format: settingFormat.value,
      tls_mode: settingTlsMode ? settingTlsMode.value : 'auto'
    };
    if (settingMinFreeSpace) {
      const reserve = clampedInt(settingMinFreeSpace);
      if (reserve !== null) updated.min_free_space_mb = reserve;
    }

    try {
      const res = await fetch('/api/settings', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(updated)
      });
      const data = await res.json();
      if (data.success) {
        showToast('Settings saved successfully!', 'success');
        if (onSaved) onSaved(data.settings);
        closeModal();
        fetchQueue();
      } else {
        showToast(apiError(data, 'Failed to save settings'), 'error');
      }
    } catch (e) {
      showToast('Error saving settings', 'error');
    }
  });

  return { close: closeModal };
}
