import { createTasksView } from './tasks-view.js';
import { createQueuePoller } from './queue.js';
import { initDownloadActions } from './download-actions.js';
import { initSettings } from './settings.js';
import { initProviderMapping } from './provider-mapping.js';

function initApp() {
  const view = createTasksView();
  const queue = createQueuePoller(data => {
    view.update(data);
    mapping.updateProviders(data.providers || [], data.max_concurrent_per_provider);
  });
  const mapping = initProviderMapping(queue);
  const downloads = initDownloadActions({
    refresh: queue.refresh,
    openMapModal: mapping.open,
    setFilter: view.setFilter,
    anchorTask: view.anchorTask,
  });
  const settings = initSettings(queue, {
    onSaved: saved => downloads.applyDefaults(saved, { force: true }),
  });

  document.addEventListener('keydown', event => {
    if (event.key === 'Escape') {
      settings.close();
      mapping.close();
    }
  });

  // Retain the existing browser-test refresh hook.
  window.__testFetchQueue = queue.refresh;
  queue.start();
  window.addEventListener('pagehide', () => queue.stop());
  window.addEventListener('pageshow', () => queue.start());
}

if (document.readyState === 'loading') {
  document.addEventListener('DOMContentLoaded', initApp);
} else {
  initApp();
}
