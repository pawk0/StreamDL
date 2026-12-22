import { clampedInt, providerId, showToast, withDisabled } from './ui.js';
import { loadSettings, saveSettings } from './settings-api.js';

// Saves tried when the provider list keeps changing elsewhere.
const MAX_SAVE_ATTEMPTS = 3;

export function initProviderMapping({ refresh: fetchQueue }) {
  // Quick Map Provider Modal Elements
  const modalMapProvider = document.getElementById('modal-map-provider');
  const btnCloseMapProvider = document.getElementById('btn-close-map-provider');
  const mapProviderDomainVal = document.getElementById('map-provider-domain-val');
  const selectExistingProvider = document.getElementById('select-existing-provider');
  const btnSubmitAddDomain = document.getElementById('btn-submit-add-domain');
  const inputNewProviderName = document.getElementById('input-new-provider-name');
  const inputNewProviderPattern = document.getElementById('input-new-provider-pattern');
  const inputNewProviderLimit = document.getElementById('input-new-provider-limit');
  const btnSubmitNewProvider = document.getElementById('btn-submit-new-provider');

  let currentProviders = [];
  let defaultProviderLimit = 1;
  let currentMapDomain = '';
  // True while a save is in flight; the dialog can be closed and reopened meanwhile.
  let saving = false;

  // Quick Map Provider Modal Logic
  function openMapModal(domain) {
    if (!domain) return;
    currentMapDomain = domain;
    if (mapProviderDomainVal) {
      mapProviderDomainVal.textContent = domain;
    }

    // Option 1: Populate existing providers dropdown
    if (selectExistingProvider) {
      selectExistingProvider.innerHTML = '';
      if (!currentProviders || currentProviders.length === 0) {
        const opt = document.createElement('option');
        opt.value = '';
        opt.textContent = 'No existing providers configured';
        selectExistingProvider.appendChild(opt);
        if (btnSubmitAddDomain) btnSubmitAddDomain.disabled = true;
      } else {
        if (btnSubmitAddDomain) btnSubmitAddDomain.disabled = saving;
        currentProviders.forEach(p => {
          const opt = document.createElement('option');
          opt.value = p.id;
          const limitLabel = Number.isInteger(p.max_concurrent)
            ? `limit: ${p.max_concurrent}`
            : `default limit: ${defaultProviderLimit}`;
          opt.textContent = `${p.name} (${limitLabel})`;
          selectExistingProvider.appendChild(opt);
        });
      }
    }

    // Option 2: Pre-fill new provider inputs
    if (inputNewProviderName) {
      const baseName = domain.split('.')[0];
      inputNewProviderName.value = baseName.charAt(0).toUpperCase() + baseName.slice(1);
    }
    if (inputNewProviderPattern) {
      inputNewProviderPattern.value = `*${domain}*`;
    }
    if (inputNewProviderLimit) {
      inputNewProviderLimit.value = '';
      inputNewProviderLimit.placeholder = String(defaultProviderLimit);
    }

    if (modalMapProvider) {
      modalMapProvider.classList.add('open');
    }
  }

  function closeMapModal() {
    if (modalMapProvider) {
      modalMapProvider.classList.remove('open');
    }
  }

  if (btnCloseMapProvider) {
    btnCloseMapProvider.addEventListener('click', closeMapModal);
  }
  if (modalMapProvider) {
    modalMapProvider.addEventListener('click', (e) => {
      if (e.target === modalMapProvider) closeMapModal();
    });
  }

  // Reads the saved providers, lets `mutate` change the list in place and saves only that
  // list back, then toasts the outcome. If the list changed elsewhere in between, it starts
  // over from the new list, so `mutate` can run more than once. `mutate` returns false to cancel after showing its
  // own message; `ok` is called after it, so it can name what was changed.
  async function updateProviders(mutate, { ok, fail }) {
    if (saving) return;
    saving = true;
    try {
      // Both options rewrite the whole list, so neither may start while the other is saving.
      const done = await withDisabled([btnSubmitAddDomain, btnSubmitNewProvider], async () => {
        for (let attempt = 1; ; attempt++) {
          const { providers } = await loadSettings(fail);
          const loaded = structuredClone(providers);
          if (mutate(providers) === false) return false;
          try {
            await saveSettings({ providers, expected_providers: loaded }, fail);
            return true;
          } catch (err) {
            if (!err.conflict || attempt === MAX_SAVE_ATTEMPTS) throw err;
          }
        }
      });
      if (!done) return;
    } catch (err) {
      showToast(err.message, 'error');
      return;
    } finally {
      saving = false;
    }
    showToast(ok(), 'success');
    closeMapModal();
    fetchQueue();
  }

  // Option 1: Add domain pattern to existing provider
  if (btnSubmitAddDomain) {
    btnSubmitAddDomain.addEventListener('click', async () => {
      const selectedId = selectExistingProvider ? selectExistingProvider.value : '';
      if (!selectedId) {
        showToast('Please select an existing provider', 'error');
        return;
      }
      const patternToAdd = `*${currentMapDomain}*`;
      let providerName = '';
      let alreadyExists = false;

      await updateProviders(providers => {
        const prov = providers.find(p => p.id === selectedId);
        if (!prov) {
          showToast('Selected provider not found in settings', 'error');
          return false;
        }
        providerName = prov.name;

        if (!Array.isArray(prov.patterns)) {
          prov.patterns = prov.patterns ? [prov.patterns] : [];
        }
        alreadyExists = prov.patterns.some(pat => {
          const clean = pat.replace(/\*/g, '').toLowerCase();
          return clean === currentMapDomain.toLowerCase();
        });
        if (!alreadyExists) {
          prov.patterns.push(patternToAdd);
        }
      }, {
        ok: () => (alreadyExists
          ? `${providerName} already includes ${patternToAdd}`
          : `Added ${patternToAdd} to ${providerName}!`),
        fail: 'Failed to update provider',
      });
    });
  }

  // Option 2: Create brand new provider
  if (btnSubmitNewProvider) {
    btnSubmitNewProvider.addEventListener('click', async () => {
      const name = inputNewProviderName ? inputNewProviderName.value.trim() : '';
      if (!name) {
        showToast('Please enter a provider name', 'error');
        if (inputNewProviderName) inputNewProviderName.focus();
        return;
      }

      const patternVal = (inputNewProviderPattern && inputNewProviderPattern.value.trim())
        ? inputNewProviderPattern.value.trim()
        : `*${currentMapDomain}*`;
      const patterns = patternVal.split(',').map(s => s.trim()).filter(Boolean);
      // Blank inherits the global per-provider default.
      const limit = inputNewProviderLimit ? clampedInt(inputNewProviderLimit) : null;
      const genId = providerId(name);
      let existing;

      await updateProviders(providers => {
        // Stored IDs can predate the current ID rule, so compare the names' IDs too.
        existing = providers.find(p => p.id === genId || providerId(p.name) === genId);
        if (existing) {
          patterns.forEach(pat => {
            if (!existing.patterns.includes(pat)) existing.patterns.push(pat);
          });
          if (limit !== null) existing.max_concurrent = limit;
        } else {
          providers.push({
            id: genId,
            name: name,
            patterns: patterns,
            max_concurrent: limit
          });
        }
      }, {
        ok: () => (existing ? `Updated existing provider "${existing.name}"` : `Created provider "${name}"!`),
        fail: 'Failed to create provider',
      });
    });
  }

  // Allow Enter key to submit inside Option 2 inputs
  [inputNewProviderName, inputNewProviderPattern, inputNewProviderLimit].forEach(inp => {
    if (inp) {
      inp.addEventListener('keydown', (e) => {
        if (e.key === 'Enter') {
          e.preventDefault();
          if (btnSubmitNewProvider) btnSubmitNewProvider.click();
        }
      });
    }
  });

  return {
    open: openMapModal,
    close: closeMapModal,
    updateProviders(providers, defaultLimit) {
      currentProviders = providers;
      if (Number.isInteger(defaultLimit)) defaultProviderLimit = defaultLimit;
    },
  };
}
