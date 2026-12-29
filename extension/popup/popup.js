document.addEventListener("DOMContentLoaded", async () => {
  // DOM Elements
  const serverStatus = document.getElementById("server-status");
  const serverStatusText = document.getElementById("server-status-text");
  const pageTitle = document.getElementById("page-title");
  const pageUrl = document.getElementById("page-url");

  const streamTypeBadge = document.getElementById("stream-type-badge");
  const streamTypeText = document.getElementById("stream-type-text");
  const streamFilename = document.getElementById("stream-filename");
  const streamProviderBadge = document.getElementById("stream-provider-badge");
  const streamSizeBadge = document.getElementById("stream-size-badge");
  const streamUrlText = document.getElementById("stream-url-text");
  const btnCopyUrl = document.getElementById("btn-copy-url");
  const btnClearStreams = document.getElementById("btn-clear-streams");
  const groupOtherStreams = document.getElementById("group-other-streams");
  const selectStreamChoice = document.getElementById("select-stream-choice");

  const inputVideoTitle = document.getElementById("input-video-title");
  const selectQuality = document.getElementById("select-quality");
  const selectFormat = document.getElementById("select-format");
  const btnDownloadStream = document.getElementById("btn-download-stream");
  const btnDownloadStreamLabel = document.getElementById("btn-download-stream-label");
  const btnDownloadPage = document.getElementById("btn-download-page");
  const selectPageQuality = document.getElementById("select-page-quality");

  const messageBanner = document.getElementById("message-banner");
  const linkDashboard = document.getElementById("link-dashboard");

  let activeTab = null;
  let detectedStreams = [];
  let currentStreamUrl = null;
  let isQueuingStream = false;
  let configuredProviders = [];

  // Load cached providers from storage if available
  if (typeof chrome !== "undefined" && chrome.storage && chrome.storage.local) {
    chrome.storage.local.get(["cachedProviders"], (res) => {
      if (res && Array.isArray(res.cachedProviders) && res.cachedProviders.length > 0) {
        configuredProviders = res.cachedProviders;
        if (detectedStreams.length > 0) {
          setupStreamSelection(detectedStreams);
        }
      }
    });
  }

  // Banner display helper. A new message restarts the timer, so an earlier
  // message's timeout can't hide it early. Plain text wraps to at most three lines;
  // `name` (e.g. a video title) is instead shown on one line between `text` and
  // `suffix`, cut short with an ellipsis so the words around it stay visible.
  // The full message is always in the tooltip. With `action` ({ label, run }), the banner
  // has a button and stays until it is used, dismissed or replaced.
  let bannerTimer = null;
  function showBanner(text, type = "success", { name, suffix = "", action } = {}) {
    clearTimeout(bannerTimer);
    messageBanner.className = `message-banner ${type}`;
    messageBanner.replaceChildren();
    const body = document.createElement("span");
    if (name === undefined) {
      body.className = "banner-text";
      body.textContent = text;
    } else {
      body.className = "banner-line";
      const nameEl = document.createElement("span");
      nameEl.className = "banner-name";
      nameEl.textContent = name;
      body.append(text, nameEl, suffix);
    }
    messageBanner.appendChild(body);
    messageBanner.title = body.textContent;
    if (action) {
      const button = document.createElement("button");
      button.className = "banner-action";
      button.textContent = action.label;
      button.addEventListener("click", (e) => {
        // The banner stays up, covering what is under it, until the outcome replaces it.
        e.stopPropagation();
        button.disabled = true;
        action.run();
      });
      messageBanner.appendChild(button);
      return;
    }
    bannerTimer = setTimeout(hideBanner, 4500);
  }

  function hideBanner() {
    clearTimeout(bannerTimer);
    messageBanner.className = "message-banner";
  }

  // Clicking the banner dismisses it, in case it covers a control.
  messageBanner.addEventListener("click", hideBanner);

  // An offer to download again is about the stream, title, quality and format that were
  // sent, so changing one of them withdraws it.
  document.querySelector(".main-body").addEventListener("input", () => {
    if (messageBanner.classList.contains("warning")) hideBanner();
  });

  // Copy Stream URL
  if (btnCopyUrl) {
    btnCopyUrl.addEventListener("click", async () => {
      if (!currentStreamUrl) return;
      try {
        await navigator.clipboard.writeText(currentStreamUrl);
        showBanner("Stream URL copied to clipboard!", "success");
      } catch (_) {
        showBanner("Could not copy the stream URL.", "error");
      }
    });
  }

  // The chosen quality and format: the user's, else the server's defaults. Audio is always MP3
  // and MP3 is always audio, so choosing either sets both fields, and leaving it brings back
  // the video choice. A single file has only its own resolution, so while one is selected the
  // Quality field offers just that or audio, and the page download, which can still get any
  // quality, shows the choice in a field of its own.
  let wantsAudio = false;
  let videoQuality = selectQuality.value;
  let videoFormat = selectFormat.value;
  let isQualityFixed = false;
  const bestOption = selectQuality.querySelector('option[value="best"]');
  const bestLabel = bestOption.textContent;
  selectPageQuality.append(...selectQuality.cloneNode(true).children);

  // The quality to download in: the choice, or for a single file its own unless audio is wanted.
  function qualityFor(isFile) {
    if (wantsAudio) return "audio";
    return isFile ? "best" : videoQuality;
  }

  function showChoices() {
    for (const option of selectQuality.options) {
      option.disabled = isQualityFixed && !["best", "audio"].includes(option.value);
    }
    bestOption.textContent = isQualityFixed ? "Original Quality" : bestLabel;
    selectQuality.title = isQualityFixed ? "This stream is a single file, so its resolution cannot be changed." : "";
    selectQuality.value = qualityFor(isQualityFixed);
    selectPageQuality.value = qualityFor(false);
    selectPageQuality.style.display = isQualityFixed ? "block" : "none";
    selectFormat.value = wantsAudio ? "mp3" : videoFormat;
  }

  function setQualityFixed(fixed) {
    isQualityFixed = fixed;
    showChoices();
  }

  // The copied options do not keep the selection.
  showChoices();

  // Preselect the server defaults, unless the user already changed the choice.
  let userChoseQuality = false;
  let userChoseFormat = false;
  function applyDefaults(settings) {
    const offers = (select, value) => [...select.options].some((opt) => opt.value === value);
    const { default_quality: quality, default_format: format } = settings || {};
    if (!userChoseQuality && quality !== "audio" && offers(selectQuality, quality)) videoQuality = quality;
    if (!userChoseFormat && format !== "mp3" && offers(selectFormat, format)) videoFormat = format;
    // Either choice already settled whether this is audio.
    if (!userChoseQuality && !userChoseFormat) wantsAudio = quality === "audio" || format === "mp3";
    showChoices();
  }
  [selectQuality, selectPageQuality].forEach((select) => {
    select.addEventListener("change", () => {
      userChoseQuality = true;
      wantsAudio = select.value === "audio";
      if (!wantsAudio) videoQuality = select.value;
      showChoices();
    });
  });
  selectFormat.addEventListener("change", () => {
    userChoseFormat = true;
    wantsAudio = selectFormat.value === "mp3";
    if (!wantsAudio) videoFormat = selectFormat.value;
    showChoices();
  });

  // Server status: checked on open, then every few seconds while the popup stays open,
  // so the pill follows the server going down or coming back.
  const STATUS_POLL_MS = 3000;
  let settingsLoaded = false;
  let statusCheck = null;

  function setServerStatus(state, text, hint) {
    serverStatus.className = `server-status ${state}`;
    serverStatusText.textContent = text;
    serverStatus.title = hint;
  }

  async function loadServerSettings(serverUrl) {
    try {
      const sRes = await fetch(`${serverUrl}/api/settings`, { signal: AbortSignal.timeout(2000) });
      if (!sRes.ok) return;
      const sData = await sRes.json();
      settingsLoaded = true;
      applyDefaults(sData?.settings);
      if (sData?.settings?.providers && Array.isArray(sData.settings.providers)) {
        configuredProviders = sData.settings.providers;
        if (typeof chrome !== "undefined" && chrome.storage && chrome.storage.local) {
          chrome.storage.local.set({ cachedProviders: configuredProviders });
        }
        if (detectedStreams.length > 0) {
          setupStreamSelection(detectedStreams);
        }
      }
    } catch (_) {}
  }

  async function probeServer() {
    const serverUrl = await getServerUrl();
    try {
      const res = await fetch(`${serverUrl}/api/status`, { signal: AbortSignal.timeout(2000) });
      if (res.ok) {
        const data = await res.json();
        const active = Number.isFinite(data?.active_count) ? data.active_count : 0;
        const queued = Number.isFinite(data?.queued_count) ? data.queued_count : 0;
        const version = data?.version ? ` v${data.version}` : "";
        setServerStatus(
          "online",
          active > 0 ? `Online · ${active} active` : "Online",
          `StreamDL server${version} at ${serverUrl}\n${active} active, ${queued} queued.`
        );
        // Settings come once: on open, or as soon as a server that was down comes up.
        if (!settingsLoaded) await loadServerSettings(serverUrl);
        return true;
      }
    } catch (e) {
      // offline, or not answering in time
    }
    setServerStatus("offline", "Offline", `No StreamDL server answering at ${serverUrl}. Start it with run_server.bat (Windows) or run_server.py.`);
    return false;
  }

  // Overlapping callers share one request, so a slow server is never probed twice at once.
  function checkServer() {
    if (!statusCheck) statusCheck = probeServer().finally(() => { statusCheck = null; });
    return statusCheck;
  }

  async function pollServer() {
    await checkServer();
    setTimeout(pollServer, STATUS_POLL_MS);
  }

  // Get active tab info
  if (typeof browser !== "undefined" && browser.tabs && browser.tabs.query) {
    const tabs = await browser.tabs.query({ active: true, currentWindow: true });
    if (tabs && tabs.length > 0) activeTab = tabs[0];
  } else if (typeof chrome !== "undefined" && chrome.tabs && chrome.tabs.query) {
    const tabs = await new Promise((resolve) => {
      chrome.tabs.query({ active: true, currentWindow: true }, (res) => resolve(res || []));
    });
    if (tabs && tabs.length > 0) activeTab = tabs[0];
  }

  if (activeTab) {
    pageTitle.textContent = activeTab.title || "Active Tab";
    pageTitle.title = activeTab.title || "";
    pageUrl.textContent = activeTab.url || "";
    pageUrl.title = activeTab.url || "";

    if (activeTab.title && inputVideoTitle) {
      inputVideoTitle.value = cleanVideoTitle(activeTab.title, activeTab.url);
    }
  } else {
    pageTitle.textContent = "No page found";
    pageUrl.textContent = "";
  }

  // The server downloads only http(s) addresses, not browser pages or local files.
  const canDownloadPage = isHttpUrl(activeTab?.url);
  btnDownloadPage.disabled = !canDownloadPage;
  selectPageQuality.disabled = !canDownloadPage;
  if (!canDownloadPage) btnDownloadPage.title = "Only http and https pages can be downloaded.";
  const noStreamsMessage = canDownloadPage
    ? "No stream captured yet. Play video on the page, or try 'Other download options' below."
    : "No stream captured yet. Play video on the page.";

  // The status probe runs alongside stream detection, so a slow server never holds up the stream list.
  pollServer();

  // Request detected streams from background service worker
  if (activeTab && activeTab.id) {
    chrome.runtime.sendMessage(
      { action: "GET_TAB_STREAMS", tabId: activeTab.id },
      (response) => {
        if (chrome.runtime.lastError || !response) {
          showNoStreams("Error", "Could not reach the extension's background worker. Close this popup and open it again.");
          return;
        }

        detectedStreams = orderStreamsForDisplay(response.streams);
        if (detectedStreams.length > 0) {
          setupStreamSelection(detectedStreams);
        } else {
          showNoStreams();
        }
      }
    );
  } else {
    showNoStreams("Error", "Could not find the active tab. Close this popup and open it again.");
  }

  // Master playlists, the ones offering every quality, get a star.
  function setStreamType(text, isMaster = false) {
    streamTypeText.textContent = text;
    streamTypeBadge.classList.toggle("master", isMaster);
  }

  // Nothing may enable the download while one is being queued: a second click would send it again.
  function updateStreamButtons() {
    btnDownloadStream.disabled = isQueuingStream || !currentStreamUrl;
    btnCopyUrl.disabled = !currentStreamUrl;
  }

  function showNoStreams(type = "None", message = noStreamsMessage) {
    currentStreamUrl = null;
    setStreamType(type);
    streamFilename.textContent = "No stream";
    streamProviderBadge.style.display = "none";
    if (streamSizeBadge) streamSizeBadge.style.display = "none";
    streamUrlText.textContent = message;
    streamUrlText.classList.add("is-message");
    streamUrlText.title = "";
    groupOtherStreams.style.display = "none";
    updateStreamButtons();
    btnClearStreams.disabled = true;
    setQualityFixed(false);
  }

  btnClearStreams.addEventListener("click", () => {
    if (!activeTab || !activeTab.id) return;
    chrome.runtime.sendMessage({ action: "CLEAR_TAB_STREAMS", tabId: activeTab.id }, (response) => {
      if (chrome.runtime.lastError || !response || !response.success) {
        showBanner("Could not clear detected streams.", "error");
        return;
      }
      detectedStreams = [];
      showNoStreams();
    });
  });

  function setupStreamSelection(streams) {
    btnClearStreams.disabled = false;

    function applyStream(stream) {
      currentStreamUrl = stream.url;
      updateStreamButtons();
      setQualityFixed(isSingleFile(stream));
      const isMaster = isMasterPlaylist(stream);
      setStreamType(isMaster ? "Master Playlist" : stream.type, isMaster);
      // An embed's page name alone ("abc123") says little; show where the player is from.
      // A download link is named by its button ("MP4 720p, 73.54 Mb").
      if (stream.isEmbed) {
        streamFilename.textContent = `${urlHostname(stream.url)}/${extractFilename(stream.url)}`;
      } else if (stream.qualityGroup) {
        streamFilename.textContent = `${stream.label} · ${extractFilename(stream.url)}`;
      } else {
        streamFilename.textContent = (stream.isDownloadLink && stream.label) || extractFilename(stream.url);
      }
      const provider = detectProvider(stream.url, stream.referer, configuredProviders);
      if (provider && streamProviderBadge) {
        streamProviderBadge.textContent = provider;
        streamProviderBadge.style.display = "inline-block";
      } else if (streamProviderBadge) {
        streamProviderBadge.style.display = "none";
      }
      const size = formatBytes(stream.size);
      if (streamSizeBadge) {
        streamSizeBadge.textContent = size || "";
        streamSizeBadge.style.display = size ? "inline-block" : "none";
      }
      streamUrlText.textContent = stream.url;
      streamUrlText.classList.remove("is-message");
      streamUrlText.title = stream.url;
    }

    // Re-renders (e.g. after providers load) must keep the user's choice.
    const initial = streams.find((s) => s.url === currentStreamUrl) || streams[0];
    applyStream(initial);

    if (streams.length > 1) {
      groupOtherStreams.style.display = "flex";
      selectStreamChoice.innerHTML = "";
      streams.forEach((s) => {
        const opt = document.createElement("option");
        opt.value = s.url;
        opt.textContent = formatStreamLabel(s, configuredProviders);
        opt.title = s.url;
        selectStreamChoice.appendChild(opt);
      });

      selectStreamChoice.value = initial.url;
      selectStreamChoice.title = initial.url;

      selectStreamChoice.onchange = () => {
        const selected = streams.find((s) => s.url === selectStreamChoice.value);
        if (selected) {
          applyStream(selected);
          selectStreamChoice.title = selected.url;
        }
      };
    } else {
      groupOtherStreams.style.display = "none";
    }
  }

  // Queues a download through the background worker, which fills in Referer, Origin and
  // User-Agent, and a download link's cookies from the active tab. The active tab's URL
  // goes along as page_url for the dashboard.
  // Resolves once the outcome is shown. For a download that already finished and is still on
  // disk, that is a question; confirming it sends the same payload without the check.
  async function queueDownload({ url, referer, headers, isFile = false, sizeHint, sizeEstimate }) {
    try {
      if (!(await checkServer())) {
        showBanner("StreamDL server is offline. Start it with run_server.bat (Windows) or run_server.py.", "error");
        return;
      }
      const payload = {
        url,
        title: (inputVideoTitle ? inputVideoTitle.value.trim() : "") || (activeTab ? activeTab.title : undefined),
        referer,
        headers: { ...(headers || {}) },
        provider: detectProvider(url, referer, configuredProviders),
        page_url: activeTab ? activeTab.url : undefined,
        // Read after the server check, which may have just loaded the default.
        quality: qualityFor(isFile),
        format: selectFormat.value,
        size_hint: sizeHint,
        size_estimate: sizeEstimate,
      };
      await sendPayload({ ...payload, warn_if_downloaded: true }, () => sendPayload(payload));
    } catch (err) {
      showBanner(err.message, "error");
    }
  }

  // Sends a download and shows the outcome. `downloadAgain` runs if the user confirms
  // downloading something they already have.
  async function sendPayload(payload, downloadAgain) {
    try {
      const res = await new Promise((resolve) => {
        chrome.runtime.sendMessage({ action: "SEND_DOWNLOAD", payload, tabId: activeTab ? activeTab.id : undefined }, resolve);
      });
      if (res && res.success) {
        showBanner("Queued: ", "success", { name: res.task.title || "Video", suffix: ` (${res.task.status})` });
      } else if (res?.alreadyDownloaded && downloadAgain) {
        showBanner(res.error, "warning", { action: { label: "Download again", run: downloadAgain } });
      } else {
        showBanner(res?.error || "Failed to queue download", "error");
      }
    } catch (err) {
      showBanner(err.message, "error");
    }
  }

  // Download Stream Action
  btnDownloadStream.addEventListener("click", async () => {
    if (!currentStreamUrl || isQueuingStream) return;
    // Snapshot the selection before awaiting, so nothing can swap it mid-click.
    const streamUrl = currentStreamUrl;
    const selectedStream = detectedStreams.find((s) => s.url === streamUrl);

    isQueuingStream = true;
    updateStreamButtons();
    btnDownloadStreamLabel.textContent = "Queuing...";
    try {
      await queueDownload({
        url: streamUrl,
        referer: selectedStream?.referer || (activeTab ? activeTab.url : undefined),
        headers: selectedStream?.headers,
        isFile: Boolean(selectedStream) && isSingleFile(selectedStream),
        sizeHint: selectedStream?.size,
        sizeEstimate: selectedStream?.labelSize,
      });
    } finally {
      isQueuingStream = false;
      updateStreamButtons();
      btnDownloadStreamLabel.textContent = "Download Stream";
    }
  });

  // Download Page URL Action (Direct yt-dlp page extractor)
  btnDownloadPage.addEventListener("click", async () => {
    if (!canDownloadPage) return;
    btnDownloadPage.disabled = true;
    try {
      await queueDownload({ url: activeTab.url, referer: activeTab.url });
    } finally {
      btnDownloadPage.disabled = false;
    }
  });

  // Link to Web UI Dashboard
  linkDashboard.addEventListener("click", async (e) => {
    e.preventDefault();
    const serverUrl = await getServerUrl();
    chrome.tabs.create({ url: serverUrl });
  });
});
