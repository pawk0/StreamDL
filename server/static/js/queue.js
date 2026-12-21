// One live subscription plus explicit action refreshes; stale HTTP reads cannot win.
export function createQueuePoller(onUpdate) {
  let source;
  let isFetching = false;
  let revision = 0;
  let hasConnected = false;
  let state;
  let retryTimer;
  // Each state has its own colour; the tooltip says what the dashboard is doing about it.
  const STATES = {
    connecting: ['Connecting', 'Connecting to the StreamDL server…'],
    online: ['Connected', 'Live: the queue updates as downloads progress.'],
    reconnecting: ['Reconnecting', 'Lost the connection to the server; trying again.'],
    offline: ['Offline', 'The server is not responding. The queue shown may be out of date; retrying every few seconds.'],
  };
  const status = next => {
    state = next;
    const [text, hint] = STATES[next];
    const label = document.getElementById('server-status-text');
    const pill = document.getElementById('server-status-pill');
    if (label) label.textContent = text;
    if (pill) {
      for (const name of Object.keys(STATES)) pill.classList.toggle(name, name === next);
      pill.title = hint;
    }
  };
  async function fetchQueue() {
    if (isFetching) return;
    isFetching = true;
    const started = revision;
    try {
      const res = await fetch('/api/queue');
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      const data = await res.json();
      if (started === revision) onUpdate(data);
    } catch (err) {
      console.warn('Error fetching queue:', err);
    } finally {
      isFetching = false;
    }
  }
  const poller = {
    refresh: fetchQueue,
    start() {
      if (source) return;
      clearTimeout(retryTimer);
      status(hasConnected ? 'reconnecting' : 'connecting');
      source = new EventSource('/api/events');
      const active = source;
      source.addEventListener('queue', event => {
        if (source !== active) return;
        try {
          const data = JSON.parse(event.data);
          if (!data || !Array.isArray(data.tasks) || !Array.isArray(data.providers)) return;
          revision++;
          onUpdate(data);
          hasConnected = true;
          status('online');
        } catch (err) {
          console.warn('Invalid queue event:', err);
        }
      });
      source.onerror = () => {
        if (source !== active) return;
        // The first error after a live connection is usually a blip; a failed retry means the server is down.
        status(state === 'online' ? 'reconnecting' : 'offline');
        // The browser retries network errors itself but gives up on an HTTP error response.
        if (active.readyState === 2) { // EventSource.CLOSED
          source = undefined;
          retryTimer = setTimeout(() => poller.start(), 3000);
        }
      };
    },
    stop() {
      revision++;
      clearTimeout(retryTimer);
      if (source) source.close();
      source = undefined;
    },
  };
  return poller;
}
