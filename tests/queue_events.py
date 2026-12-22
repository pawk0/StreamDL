"""A stand-in for the dashboard's live queue connection."""

# Pass to page.add_init_script before opening the dashboard. Each new connection answers its
# "queue" listener once, with whatever the test serves at /api/queue. Later updates come from
# window.__testFetchQueue() (server/static/js/app.js). Tests of the connection itself (reconnecting,
# errors, late events) define their own fake.
QUEUE_EVENTS_JS = """
window.EventSource = class {
    addEventListener(name, callback) {
        if (name !== 'queue') return;
        fetch('/api/queue').then(r => r.json()).then(data => callback({ data: JSON.stringify({ providers: [], ...data }) }));
    }
    close() {}
};
"""
