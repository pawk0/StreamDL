// StreamDL Extension Service Worker / Background Script
if (typeof importScripts === "function") {
  importScripts("utils.js");
}

// In-memory cache of detected streams. The MV3 background (a service worker in
// Chrome, an event page in Firefox) is unloaded after ~30s idle, so the cache is
// mirrored to storage.session and rehydrated on wake. Every handler that reads
// or writes it must run through whenReady() so it never sees a half-loaded map.
const streamsByTab = new Map();
const STREAM_KEY_PREFIX = "tabStreams:";
const MAX_STREAMS_PER_TAB = 20;
const sessionStore =
  typeof chrome !== "undefined" && chrome.storage && chrome.storage.session ? chrome.storage.session : null;

const streamsReady = sessionStore
  ? sessionStore
      .get(null)
      .then((stored) => {
        for (const [key, streams] of Object.entries(stored || {})) {
          if (!key.startsWith(STREAM_KEY_PREFIX) || !Array.isArray(streams)) continue;
          const tabId = Number(key.slice(STREAM_KEY_PREFIX.length));
          if (Number.isInteger(tabId) && !streamsByTab.has(tabId)) streamsByTab.set(tabId, streams);
        }
      })
      .catch((err) => console.error("Failed to restore detected streams:", err))
  : Promise.resolve();

function whenReady(fn) {
  return streamsReady.then(fn);
}

function persistTab(tabId) {
  if (!sessionStore) return;
  const key = STREAM_KEY_PREFIX + tabId;
  const streams = streamsByTab.get(tabId);
  const write = streams && streams.length > 0 ? sessionStore.set({ [key]: streams }) : sessionStore.remove(key);
  write.catch((err) => console.error("Failed to persist detected streams:", err));
}

function forgetTab(tabId) {
  streamsByTab.delete(tabId);
  persistTab(tabId);
}

// Merges captured headers into a stream; returns whether anything changed so
// per-segment requests don't rewrite storage when nothing is new.
function mergeHeaders(stream, headers) {
  if (!headers) return false;
  const current = stream.headers || {};
  const changed = Object.keys(headers).some((name) => current[name] !== headers[name]);
  if (changed) stream.headers = { ...current, ...headers };
  return changed;
}

// Gives a video's quality choices the headers captured for another of them, since usually
// only one was requested. Only on the same origin, so no host's cookies reach another, and
// only headers a choice lacks, so those of its own request stay. Returns whether any changed.
function shareQualityHeaders(tabStreams) {
  let changed = false;
  for (const stream of tabStreams) {
    if (!stream.qualityGroup) continue;
    const origin = new URL(stream.url).origin;
    for (const other of tabStreams) {
      if (other === stream || other.qualityGroup !== stream.qualityGroup) continue;
      if (new URL(other.url).origin !== origin) continue;
      if (mergeHeaders(stream, { ...other.headers, ...stream.headers })) changed = true;
    }
  }
  return changed;
}

// Whether the frame that reported a quality still has it. A frame that was reloaded or
// removed does not answer for it.
async function isQualityOnPage(tabId, { url, frameId }) {
  try {
    return await chrome.tabs.sendMessage(tabId, { action: "IS_QUALITY_ON_PAGE", url }, { frameId });
  } catch (e) {
    return false;
  }
}

// A player that loads twice, as some do on a first visit, gets newly signed addresses for the
// same video. Drops the listed quality that the one at `url` replaces: same page address,
// label and file name, and no longer on that page. The last check keeps the qualities of
// two videos shown side by side.
async function dropReplacedQuality(tabId, url) {
  const listed = streamsByTab.get(tabId) || [];
  const added = listed.find((s) => s.url === url && s.qualityGroup);
  if (!added) return;
  const similar = listed.filter((s) => s !== added && s.qualityGroup
    && ["page", "label", "filename"].every((key) => s[key] === added[key]));
  for (const old of similar) {
    if (await isQualityOnPage(tabId, old)) continue;
    // The list may have changed while waiting.
    const current = streamsByTab.get(tabId) || [];
    if (current.some((s) => s.url === url) && current.includes(old)) {
      storeTabStreams(tabId, current.filter((s) => s !== old));
    }
  }
}

// The http(s) page that made a webRequest: Chrome reports initiator, Firefox originUrl/documentUrl.
// Opaque sources (an initiator of "null", file:, data:, about:) give "": browsers send no such Referer.
function requestSource(details) {
  return [details.initiator, details.originUrl, details.documentUrl].find(isHttpUrl) || "";
}

// A stored stream entry; fields missing from the new sighting are kept from `existing`.
function buildStream(url, streamInfo, { referer, title, headers }, existing = {}) {
  return {
    url,
    type: streamInfo.type,
    isMaster: streamInfo.isMaster,
    filename: streamInfo.filename,
    referer: referer || existing.referer || "",
    headers: { ...(existing.headers || {}), ...(headers || {}) },
    title: title || existing.title || "",
    // Kept when a signed URL is refreshed, so a quality choice stays one.
    ...(existing.qualityGroup ? {
      label: existing.label, qualityGroup: existing.qualityGroup, page: existing.page, frameId: existing.frameId,
    } : {}),
    timestamp: Date.now(),
  };
}

// Whether a stored entry is a stream seen on the network or in a player. Embedded player
// pages and a site's download links are kept apart: streams never merge into or replace them.
function isCapturedStream(stream) {
  return !stream.isEmbed && !stream.isDownloadLink;
}

// refreshUrl: whether this sighting may replace a stored signed URL for the same
// resource. Only request starts may; delayed responses and DOM discoveries must not.
// quality: { label, qualityGroup, page, frameId } of one of a video's quality choices (see
// content.js) and the page and frame that has it. Each is its own entry, even beside others
// in the same directory or at the same path.
function registerStream(tabId, url, {
  typeHint = "", contentType = "", referer = "", title = "", headers = {}, refreshUrl = true, quality = null,
} = {}) {
  if (tabId < 0 || !url || !url.startsWith("http")) return;

  const streamInfo = analyzeStreamUrl(url, typeHint, contentType);
  if (!streamInfo) return;

  let tabStreams = streamsByTab.get(tabId) || [];
  const baseKey = getStreamKey(url);

  // A download link already lists this address.
  if (tabStreams.some((s) => s.isDownloadLink && s.url === url)) return;

  // Check if we already have this exact URL.
  const exactIndex = tabStreams.findIndex((s) => isCapturedStream(s) && s.url === url);
  if (exactIndex !== -1) {
    const existing = tabStreams[exactIndex];
    let changed = mergeHeaders(existing, headers);
    if (referer && !existing.referer) {
      existing.referer = referer;
      changed = true;
    }
    if (quality && Object.keys(quality).some((key) => existing[key] !== quality[key])) {
      Object.assign(existing, quality);
      shareQualityHeaders(tabStreams);
      changed = true;
    }
    if (changed) persistTab(tabId);
    return;
  }

  // Check if we already have a stream from this exact video directory
  const siblings = tabStreams.filter((s) => isCapturedStream(s) && getStreamKey(s.url) === baseKey);
  const pathOf = (u) => u.split(/[?#]/, 1)[0];
  const samePath = siblings.filter((s) => pathOf(s.url) === pathOf(url));
  // Quality choices can differ by query alone ("/get?q=720p"); then this may be any of them.
  if (!quality && samePath.length > 1) return;
  const known = samePath[0] || siblings.find((s) => !s.qualityGroup) || siblings[0];
  // A master playlist found later replaces a variant, but is listed beside quality choices.
  const isNew = !known || (known.qualityGroup && streamInfo.isMaster && !known.isMaster);
  const existingIndex = quality || isNew ? -1 : tabStreams.indexOf(known);

  let stored;
  if (quality) {
    // What the browser sent for another file in this directory fits this one too.
    stored = { ...buildStream(url, streamInfo, { referer, title, headers: siblings[0]?.headers }), ...quality };
    tabStreams.push(stored);
    shareQualityHeaders(tabStreams);
  } else if (existingIndex !== -1) {
    const existing = tabStreams[existingIndex];
    const sameResource = samePath.length > 0;
    // Only request starts can refresh a signed URL; delayed responses or DOM
    // discoveries must not restore an older token for the same resource.
    if ((sameResource && refreshUrl) || (streamInfo.isMaster && !existing.isMaster)) {
      stored = tabStreams[existingIndex] = buildStream(url, streamInfo, { referer, title, headers }, existing);
    } else {
      return;
    }
  } else {
    const streamObj = stored = buildStream(url, streamInfo, { referer, title, headers });

    if (streamInfo.isMaster) {
      tabStreams.unshift(streamObj);
    } else {
      tabStreams.push(streamObj);
    }
  }

  // A stream captured from an embedded player replaces that player's page in the list:
  // the stream is what downloads, and the page may be one yt-dlp cannot read.
  tabStreams = tabStreams.filter((s) => !(s.isEmbed && isStreamFromEmbed(s.url, stored.referer)));
  storeTabStreams(tabId, tabStreams);
}

// Tabs closed since the worker started. The browser can still report a closed tab's request
// just after it closes, and nothing would clear a list made then. Browsers do not reuse tab
// IDs within a session.
const closedTabs = new Set();

// Saves a tab's list after an addition, unless the tab has closed: evicts the oldest
// sighting, never the one just added, then persists and updates the badge.
function storeTabStreams(tabId, tabStreams) {
  if (closedTabs.has(tabId)) return;
  while (tabStreams.length > MAX_STREAMS_PER_TAB) {
    let oldest = 0;
    tabStreams.forEach((s, i) => {
      if (s.timestamp < tabStreams[oldest].timestamp) oldest = i;
    });
    tabStreams.splice(oldest, 1);
  }

  streamsByTab.set(tabId, tabStreams);
  persistTab(tabId);
  updateBadge(tabId, tabStreams.length);
}

// Lists an embedded player page (an iframe such as https://host/e/abc123) seen before
// anything plays, so it can be handed to yt-dlp. A frame whose URL is itself a stream
// file is registered as that stream instead.
function registerEmbed(tabId, url, { referer = "", title = "" } = {}) {
  if (tabId < 0 || !isHttpUrl(url)) return;
  if (analyzeStreamUrl(url)) {
    registerStream(tabId, url, { referer, title, refreshUrl: false });
    return;
  }
  const tabStreams = streamsByTab.get(tabId) || [];
  if (tabStreams.some((s) => s.url === url || (isCapturedStream(s) && isStreamFromEmbed(url, s.referer)))) return;
  tabStreams.push({
    url,
    type: "Embedded Player",
    isEmbed: true,
    isMaster: false,
    filename: extractFilename(url),
    referer,
    headers: {},
    title,
    timestamp: Date.now(),
  });
  storeTabStreams(tabId, tabStreams);
}

// Lists a file a site's own download button offers (see content.js), named by the button's
// text. Each link is its own entry, even beside others in the same directory, and replaces
// a captured stream with the same address. Its cookies are read when it is queued. A size
// the text states is kept as labelSize, apart from `size`, the length the browser saw.
function registerDownloadLink(tabId, url, { referer = "", title = "", label = "" } = {}) {
  if (tabId < 0 || !downloadLinkUrl(url)) return;
  const current = streamsByTab.get(tabId) || [];
  if (current.some((s) => s.isDownloadLink && s.url === url)) return;
  const tabStreams = current.filter((s) => s.url !== url);
  // In a full list a link takes the place of the oldest one, so a page with many of them
  // does not push out the video that is playing.
  const oldestLink = tabStreams.findIndex((s) => s.isDownloadLink);
  if (tabStreams.length >= MAX_STREAMS_PER_TAB && oldestLink !== -1) tabStreams.splice(oldestLink, 1);
  const name = cleanLinkLabel(label);
  const labelSize = labelSizeBytes(name);
  tabStreams.push({
    url,
    type: "Download Link",
    isDownloadLink: true,
    isMaster: false,
    filename: extractFilename(url),
    label: name,
    ...(labelSize ? { labelSize } : {}),
    referer,
    headers: {},
    title,
    timestamp: Date.now(),
  });
  storeTabStreams(tabId, tabStreams);
}

// Remembers the total length a response showed for a known stream URL. Manifests are
// skipped: their length is the playlist's, not the video's.
function recordStreamSize(tabId, url, size) {
  if (!size) return;
  const stream = (streamsByTab.get(tabId) || []).find((s) => s.url === url);
  if (!stream || isPlaylist(stream) || stream.size === size) return;
  stream.size = size;
  persistTab(tabId);
}

function onStreamRequest(details) {
  if (details.tabId < 0) return;
  whenReady(() =>
    registerStream(details.tabId, details.url, { typeHint: details.type, referer: requestSource(details) })
  );
}

// 1. Intercept all requests marked as media type (catches Doodstream, HTML5 players, MSE)
chrome.webRequest.onBeforeRequest.addListener(
  onStreamRequest,
  {
    urls: ["<all_urls>"],
    types: ["media"]
  }
);

// 2. Intercept requests to known streaming patterns and Doodstream domains
chrome.webRequest.onBeforeRequest.addListener(
  onStreamRequest,
  {
    urls: [
      "*://*/*.m3u8*",
      "*://*/*.mpd*",
      "*://*/*.mp4*",
      "*://*/*.webm*",
      "*://*/remote_control.php*",
      ...doodstreamRequestFilters()
    ],
    types: ["xmlhttprequest", "other"]
  }
);

// 3. Intercept response headers to detect any video Content-Type (even extension-less URLs)
chrome.webRequest.onHeadersReceived.addListener(
  (details) => {
    if (details.tabId < 0) return;
    const headers = details.responseHeaders || [];
    const ctHeader = headers.find((h) => h.name.toLowerCase() === "content-type");
    const contentType = ctHeader ? ctHeader.value.toLowerCase() : "";
    const size = mediaSizeFromHeaders(details.statusCode, headers);

    if (
      contentType.startsWith("video/") ||
      contentType.includes("application/vnd.apple.mpegurl") ||
      contentType.includes("application/x-mpegurl") ||
      contentType.includes("application/dash+xml")
    ) {
      whenReady(() => {
        registerStream(details.tabId, details.url, {
          typeHint: details.type,
          contentType,
          referer: requestSource(details),
          refreshUrl: false,
        });
        recordStreamSize(details.tabId, details.url, size);
      });
    } else if (size) {
      // e.g. a media request answered as application/octet-stream.
      whenReady(() => recordStreamSize(details.tabId, details.url, size));
    }
  },
  {
    urls: ["<all_urls>"],
    types: ["media", "xmlhttprequest", "other"]
  },
  ["responseHeaders"]
);

// 4. Intercept request headers to preserve browser request context for streams
const sendHeadersOptions = ["requestHeaders"];
if (
  typeof chrome !== "undefined" &&
  chrome.webRequest &&
  chrome.webRequest.OnBeforeSendHeadersOptions &&
  chrome.webRequest.OnBeforeSendHeadersOptions.hasOwnProperty("EXTRA_HEADERS")
) {
  sendHeadersOptions.push("extraHeaders");
}

chrome.webRequest.onBeforeSendHeaders.addListener(
  (details) => {
    if (details.tabId < 0 || !details.url) return;
    const captured = extractHeaders(details.requestHeaders);
    if (Object.keys(captured).length === 0) return;

    whenReady(() => {
      const tabStreams = streamsByTab.get(details.tabId);
      if (!tabStreams) return;

      const baseKey = getStreamKey(details.url);
      let changed = false;
      for (const s of tabStreams) {
        // A player page's own requests carry no stream headers, and a download link's
        // cookies are read when it is queued.
        if (!isCapturedStream(s)) continue;
        if (s.url === details.url || getStreamKey(s.url) === baseKey) {
          if (mergeHeaders(s, captured)) changed = true;
          if (captured["Referer"] && !s.referer) {
            s.referer = captured["Referer"];
            changed = true;
          }
        }
      }
      if (changed) {
        shareQualityHeaders(tabStreams);
        persistTab(details.tabId);
      }
    });
  },
  {
    // Same request types the stream detectors watch; page loads, images and scripts
    // never carry stream headers, so their cookies are not read and the worker stays idle.
    urls: ["<all_urls>"],
    types: ["media", "xmlhttprequest", "other"]
  },
  sendHeadersOptions
);

// Update badge count on extension icon
function updateBadge(tabId, count) {
  const actionApi = (typeof chrome !== "undefined" && chrome.action) || (typeof browser !== "undefined" && browser.action);
  if (!actionApi) return;
  if (count > 0) {
    actionApi.setBadgeText({ tabId, text: String(count) });
    actionApi.setBadgeBackgroundColor({ tabId, color: "#6366f1" });
  } else {
    actionApi.setBadgeText({ tabId, text: "" });
  }
}

function clearTab(tabId) {
  // Together, so a sighting queued earlier while the worker wakes cannot set the badge after.
  whenReady(() => {
    forgetTab(tabId);
    updateBadge(tabId, 0);
  });
}

// Each tab's last page URL without its fragment, so in-page anchor jumps keep the
// list. In memory only: after a worker restart the first URL change clears, which
// is the safe side for a list meant to show the current page.
const pageByTab = new Map();
const pageKey = (url) => url.split("#", 1)[0];

// Clean up streams when tab is closed or navigated
chrome.tabs.onRemoved.addListener((tabId) => {
  closedTabs.add(tabId);
  pageByTab.delete(tabId);
  whenReady(() => forgetTab(tabId));
});

chrome.tabs.onUpdated.addListener((tabId, changeInfo) => {
  // Single-page apps (history.pushState) report only a new url, without a loading status.
  const pageChanged = changeInfo.url !== undefined && pageByTab.get(tabId) !== pageKey(changeInfo.url);
  if (changeInfo.url !== undefined) pageByTab.set(tabId, pageKey(changeInfo.url));
  if (changeInfo.status === "loading" || pageChanged) clearTab(tabId);
});

// Setup Context Menu
chrome.runtime.onInstalled.addListener(() => {
  chrome.contextMenus.create({
    id: "streamdl-download",
    title: "Download with yt-dlp",
    contexts: ["page", "frame", "video", "link"]
  });
});

chrome.contextMenus.onClicked.addListener(async (info, tab) => {
  if (info.menuItemId === "streamdl-download") {
    // Inside an embedded player frame, the frame's page is what yt-dlp should get.
    const targetUrl = info.srcUrl || info.linkUrl || info.frameUrl || info.pageUrl || (tab && tab.url);
    if (!targetUrl) return;

    let streamHeaders = {};
    if (tab && tab.id) {
      await streamsReady;
      const tabStreams = streamsByTab.get(tab.id) || [];
      const matched = tabStreams.find((s) => s.url === targetUrl);
      if (matched && matched.headers) {
        streamHeaders = matched.headers;
      }
    }

    await sendDownloadRequest({
      url: targetUrl,
      title: tab ? tab.title : undefined,
      referer: tab ? tab.url : undefined,
      page_url: tab ? tab.url : undefined,
      headers: streamHeaders
    });
  }
});

// Only extension pages (the popup) may read captured streams or queue downloads;
// content scripts run inside arbitrary websites and may only report DOM media.
function isExtensionPage(sender) {
  return Boolean(sender && typeof sender.url === "string" && sender.url.startsWith(chrome.runtime.getURL("")));
}

// Handle messages from Popup or Content Script
chrome.runtime.onMessage.addListener((message, sender, sendResponse) => {
  const privileged = ["GET_TAB_STREAMS", "CLEAR_TAB_STREAMS", "SEND_DOWNLOAD"];
  if (privileged.includes(message.action) && !isExtensionPage(sender)) {
    sendResponse({ success: false, error: "Rejected message from outside the extension popup." });
    return false;
  }
  if (message.action === "GET_TAB_STREAMS") {
    const tabId = message.tabId;
    whenReady(() => sendResponse({ streams: streamsByTab.get(tabId) || [] }));
    return true;
  } else if (message.action === "CLEAR_TAB_STREAMS") {
    clearTab(message.tabId);
    whenReady(() => sendResponse({ success: true }));
    return true;
  } else if (message.action === "SEND_DOWNLOAD") {
    withDownloadLinkCookies(message.payload, message.tabId)
      .then(sendDownloadRequest)
      .then((res) => sendResponse(res))
      .catch((err) => sendResponse({
        success: false, error: err.message, alreadyDownloaded: Boolean(err.alreadyDownloaded),
      }));
    return true;
  } else if (
    ["REGISTER_DOM_MEDIA", "REGISTER_QUALITY", "REGISTER_PLAYER_SOURCE", "REGISTER_EMBED", "REGISTER_DOWNLOAD_LINK"]
      .includes(message.action)
  ) {
    const tabId = sender.tab ? sender.tab.id : null;
    if (!tabId || typeof message.url !== "string") return false;
    const sighting = {
      // A frame on about:blank, data: or file: falls back to its tab's http(s) URL, or none.
      referer: [message.referer, sender.tab.url].find(isHttpUrl) || "",
      title: typeof message.title === "string" ? message.title : "",
    };
    // One of a video's quality choices, from its <source> elements or its player's setup.
    const label = cleanLinkLabel(message.label);
    const quality = ["REGISTER_QUALITY", "REGISTER_PLAYER_SOURCE"].includes(message.action)
      && label && isHttpUrl(message.group)
      ? { label, qualityGroup: message.group, page: sighting.referer, frameId: sender.frameId } : null;
    whenReady(() => {
      if (message.action === "REGISTER_EMBED") {
        registerEmbed(tabId, message.url, sighting);
      } else if (message.action === "REGISTER_DOWNLOAD_LINK") {
        registerDownloadLink(tabId, message.url, {
          ...sighting,
          label,
        });
      } else if (message.action === "REGISTER_PLAYER_SOURCE") {
        // A player's configured source counts only if its URL or declared type names a
        // stream, since configs also hold page links and API URLs.
        registerStream(tabId, message.url, {
          ...sighting,
          contentType: typeof message.contentType === "string" ? message.contentType : "",
          refreshUrl: false,
          quality,
        });
      } else {
        registerStream(tabId, message.url, { ...sighting, typeHint: "media", refreshUrl: false, quality });
      }
      if (quality) dropReplacedQuality(tabId, message.url);
    });
  }
});

// The Cookie header the tab's browser sends to `url`: from the tab's own cookie store, so
// private windows and Firefox containers send their own. "" when none can be read.
async function tabCookieHeader(url, tabId) {
  if (typeof chrome === "undefined" || !chrome.cookies) return "";
  try {
    const stores = await chrome.cookies.getAllCookieStores();
    const store = (stores || []).find((s) => Array.isArray(s.tabIds) && s.tabIds.includes(tabId));
    const cookies = await chrome.cookies.getAll(store ? { url, storeId: store.id } : { url });
    return formatCookieHeader(cookies);
  } catch (e) {
    // e.g. Firefox with first-party isolation, which needs a firstPartyDomain.
    console.error("Failed to read cookies for a download link:", e);
    return "";
  }
}

// A download link's file is served only to the signed-in browser, which sends its cookies
// with the request even though the page never fetched it. The popup's payload for a link
// listed on `tabId` gets the cookies the browser would send, read now so they are current.
// Only for a link to the host of the page it was found on: a page cannot get another
// host's cookies read by listing its address. Hosts are compared whole, not by site, since
// shared hosting such as user1.github.io and user2.github.io puts strangers on one domain.
async function withDownloadLinkCookies(payload, tabId) {
  if (!payload || !Number.isInteger(tabId)) return payload;
  await streamsReady;
  const link = (streamsByTab.get(tabId) || []).find((s) => s.isDownloadLink && s.url === payload.url);
  if (!link || !urlHostname(link.url) || urlHostname(link.url) !== urlHostname(link.referer)) return payload;
  const cookie = await tabCookieHeader(payload.url, tabId);
  if (!cookie) return payload;
  const headers = Object.fromEntries(
    Object.entries(payload.headers || {}).filter(([name]) => name.toLowerCase() !== "cookie")
  );
  return { ...payload, headers: { ...headers, Cookie: cookie } };
}

// Send download command to the local StreamDL server. The popup and the context menu both
// come through here, so this is the one place request headers are filled in.
// quality/format left undefined are dropped by JSON.stringify, so the server applies its defaults.
// With warn_if_downloaded, a download that already finished and is still on disk is refused
// with an error that has `alreadyDownloaded` set. Only the popup sends it: the context menu has
// no way to ask, so it always downloads.
async function sendDownloadRequest({
  url, title, referer, page_url: pageUrl, headers: customHeaders, provider, quality, format,
  size_hint: sizeHint, size_estimate: sizeEstimate,
  warn_if_downloaded: warnIfDownloaded,
}) {
  const serverUrl = await getServerUrl();
  // The worker's navigator.userAgent is the browser's real one, as in the popup.
  const userAgent = typeof navigator !== "undefined" ? navigator.userAgent : "";
  const headers = fillRequestHeaders(customHeaders, { url, referer, userAgent });

  let res;
  try {
    res = await fetch(`${serverUrl}/api/download`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        url,
        title,
        quality,
        format,
        headers,
        provider,
        // The tab the stream was found on, shown on the dashboard. Only http(s) pages are sent.
        page_url: isHttpUrl(pageUrl) ? pageUrl : undefined,
        // Total length the browser saw for this URL; the server only displays it.
        size_hint: sizeHint,
        // A size the page states, such as a download button's; ranks below any other size.
        size_estimate: sizeEstimate,
        warn_if_downloaded: warnIfDownloaded
      })
    });
  } catch (netErr) {
    console.error("Failed to connect to local server:", netErr);
    throw new Error(
      `Local server is offline or unreachable at ${serverUrl}. Make sure the StreamDL server is running (run_server.bat on Windows, run_server.py elsewhere).`
    );
  }

  let data = null;
  try {
    data = await res.json();
  } catch (jsonErr) {
    data = null;
  }

  if (!res.ok) {
    const error = new Error(StreamDLUtils.apiErrorMessage(data, `Server returned status ${res.status}`));
    error.alreadyDownloaded = data?.already_downloaded === true;
    throw error;
  }

  return data;
}
