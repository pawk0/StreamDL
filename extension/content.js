// Content script to detect HTML5 video sources rendered in the DOM, including iframes,
// embedded player frames, a site's own download buttons, and player sources reported by
// page_hooks.js.
(function () {
  // From utils.js, listed before this file in the manifest.
  const {
    isHttpUrl, isLikelyPlayerEmbed, downloadLinkUrl, downloadLinkHeight, cleanLinkLabel, labelSizeBytes, qualityLabel,
    STREAM_EXTENSIONS,
  } = globalThis.StreamDLUtils;

  const registeredUrls = new Set();
  // The video each quality choice was last seen in, and each video's current choices.
  const qualityVideos = new Map();
  const currentQualities = new WeakMap();
  // Quality choices from a player's configuration, which has no video element to look at.
  const playerQualities = new Set();
  const registeredEmbeds = new Set();
  const registeredPlayerSources = new Set();
  const registeredDownloadLinks = new Set();

  // Same names as in page_hooks.js, which runs in the page's own JavaScript world.
  const PLAYER_SOURCE_EVENT = "streamdl:player-source";
  const BRIDGE_READY_EVENT = "streamdl:bridge-ready";
  // Bounds what a page can make this script send, however many events it fires.
  const MAX_PLAYER_SOURCES = 50;
  const MAX_DOWNLOAD_LINKS = 50;
  const MAX_QUALITIES = 50;

  function send(message) {
    try {
      const sendPromise = chrome.runtime.sendMessage(message);
      if (sendPromise && typeof sendPromise.catch === "function") {
        sendPromise.catch(() => {});
      }
    } catch (e) {}
  }

  function registerMedia(url) {
    if (!url || typeof url !== "string" || !url.startsWith("http")) return;
    if (registeredUrls.has(url)) return;
    registeredUrls.add(url);

    send({
      action: "REGISTER_DOM_MEDIA",
      url: url,
      referer: window.location.href,
      title: document.title || ""
    });
  }

  // A video's own quality choices: several <source title="720p" src="...">, from which
  // Fluid Player and others build their quality menu. The browser loads only one of them,
  // so each is reported with its label. `group`, the first one's address, ties together
  // the choices of one video.
  function registerQualities(video) {
    const choices = new Map();
    video.querySelectorAll("source").forEach((source) => {
      const label = qualityLabel(["title", "label", "res", "size"].map((name) => source.getAttribute(name)));
      if (label && isHttpUrl(source.src) && !choices.has(source.src)) choices.set(source.src, label);
    });
    if (choices.size < 2) return;
    currentQualities.set(video, choices);
    const [group] = choices.keys();
    choices.forEach((label, url) => {
      const isKnown = qualityVideos.has(url);
      if (!isKnown && qualityVideos.size >= MAX_QUALITIES) return;
      qualityVideos.set(url, video);
      if (isKnown) return;
      registeredUrls.add(url);
      send({
        action: "REGISTER_QUALITY",
        url,
        label,
        group,
        referer: window.location.href,
        title: document.title || ""
      });
    });
  }

  // Whether a quality choice reported earlier still belongs to a video on this page, or was
  // replaced, as when a player is given freshly signed addresses for the same video. One
  // from a player's configuration counts for as long as the page is open.
  function isQualityOnPage(url) {
    const video = qualityVideos.get(url);
    if (!video) return playerQualities.has(url);
    return video.isConnected && currentQualities.get(video).has(url);
  }

  function checkMediaElements() {
    const videos = document.querySelectorAll("video");
    videos.forEach((video) => {
      registerQualities(video);
      if (video.src) registerMedia(video.src);
      if (video.currentSrc) registerMedia(video.currentSrc);

      const sources = video.querySelectorAll("source");
      sources.forEach((source) => {
        if (source.src) registerMedia(source.src);
      });
    });
  }

  // A frame's address: its src, or for frames that load lazily the data-src or
  // data-lazy-src a script copies into src later, resolved against the page. A
  // placeholder src="" resolves to the page itself, so it is passed over.
  function frameUrl(frame) {
    const page = window.location.href.split("#", 1)[0];
    for (const value of [frame.src, frame.dataset.src, frame.dataset.lazySrc]) {
      if (!value) continue;
      try {
        const url = new URL(value, document.baseURI).href;
        if (isHttpUrl(url) && url.split("#", 1)[0] !== page) return url;
      } catch (e) {}
    }
    return "";
  }

  // Embedded players are listed as soon as their frame is in the page, before anything
  // plays, so the player page can be handed to yt-dlp.
  function checkEmbeds() {
    document.querySelectorAll("iframe").forEach((frame) => {
      const url = frameUrl(frame);
      if (!url || registeredEmbeds.has(url)) return;
      const rect = frame.getBoundingClientRect();
      const attrSize = (name) => parseInt(frame.getAttribute(name), 10) || 0;
      const embedded = isLikelyPlayerEmbed(url, {
        pageUrl: window.location.href,
        allowFullscreen: frame.allowFullscreen || frame.hasAttribute("allowfullscreen"),
        allow: frame.getAttribute("allow") || "",
        width: rect.width || attrSize("width"),
        height: rect.height || attrSize("height"),
      });
      if (!embedded) return;
      registeredEmbeds.add(url);
      send({
        action: "REGISTER_EMBED",
        url,
        referer: window.location.href,
        title: document.title || ""
      });
    });
  }

  // Elements that may be download buttons. Ordinary links are narrowed down by extension
  // here, since this runs on every page change and a page can have thousands of them.
  const DOWNLOAD_LINK_SELECTOR = ["[data-href]", ...STREAM_EXTENSIONS.map((ext) => `a[href*="${ext}" i]`)].join();
  // A part of the page named for downloads. The whole page's own class says nothing about a link.
  const DOWNLOAD_AREA_SELECTOR = ':is([class*="download" i], [id*="download" i]):not(html, body)';

  // Whether an ordinary link to a stream file is offered as a download: it says so, states a
  // quality or size, or sits in a download area. Other links may lead to pages that are only
  // named like a file, such as a wiki's "/wiki/File:Clip.webm".
  function isOfferedAsDownload(link, url, label) {
    return link.hasAttribute("download")
      || /download/i.test(`${label} ${url}`)
      || downloadLinkHeight({ label }) > 0
      || labelSizeBytes(label) !== null
      || link.closest(DOWNLOAD_AREA_SELECTOR) !== null;
  }

  // A site's own download buttons: ordinary links, <a href="/dload/.../clip-720p.mp4">, or
  // elements with their address in data-href,
  // <span class="download-link" data-href=".../clip_720p.mp4/?download=true">.
  // Only addresses of stream files count, so data-href on other elements is passed over.
  // The button's text ("MP4 720p, 73.54 Mb") names the choice in the popup. It is read only once
  // the page is parsed: until then a button can be there without its text, or with half of it.
  function checkDownloadLinks() {
    if (document.readyState === "loading") return;
    if (registeredDownloadLinks.size >= MAX_DOWNLOAD_LINKS) return;
    document.querySelectorAll(DOWNLOAD_LINK_SELECTOR).forEach((el) => {
      if (registeredDownloadLinks.size >= MAX_DOWNLOAD_LINKS) return;
      const dataUrl = downloadLinkUrl(el.getAttribute("data-href"), document.baseURI);
      const url = dataUrl || (el.matches("a") ? downloadLinkUrl(el.getAttribute("href"), document.baseURI) : "");
      if (!url || registeredDownloadLinks.has(url)) return;
      const label = cleanLinkLabel(el.textContent);
      if (!dataUrl && !isOfferedAsDownload(el, url, label)) return;
      registeredDownloadLinks.add(url);
      send({
        action: "REGISTER_DOWNLOAD_LINK",
        url,
        label,
        referer: window.location.href,
        title: document.title || ""
      });
    });
  }

  function checkPage() {
    checkMediaElements();
    checkEmbeds();
    checkDownloadLinks();
  }

  // Sources a player was configured with, reported by page_hooks.js. The detail is a JSON
  // string because objects do not cross between the page's world and this one.
  function onPlayerSource(e) {
    if (registeredPlayerSources.size >= MAX_PLAYER_SOURCES || typeof e.detail !== "string") return;
    let source;
    try {
      source = JSON.parse(e.detail);
    } catch (err) {
      return;
    }
    if (!source || !isHttpUrl(source.url)) return;
    const contentType = typeof source.contentType === "string" ? source.contentType : "";
    const group = isHttpUrl(source.group) ? source.group : "";
    const label = group ? qualityLabel([source.label]) : "";
    const key = `${source.url}\n${contentType}\n${label}`;
    if (registeredPlayerSources.has(key)) return;
    registeredPlayerSources.add(key);
    if (label) playerQualities.add(source.url);
    send({
      action: "REGISTER_PLAYER_SOURCE",
      url: source.url,
      contentType,
      label,
      group,
      referer: window.location.href,
      title: document.title || ""
    });
  }

  function onMediaEvent(e) {
    if (e.target && (e.target.tagName === "VIDEO" || e.target.tagName === "AUDIO")) {
      if (e.target.currentSrc) registerMedia(e.target.currentSrc);
      if (e.target.src) registerMedia(e.target.src);
    }
  }

  // The background asks before it drops a quality that a newer one seems to replace.
  chrome.runtime.onMessage.addListener((message, sender, sendResponse) => {
    if (message.action === "IS_QUALITY_ON_PAGE") sendResponse(isQualityOnPage(message.url));
  });

  document.addEventListener(PLAYER_SOURCE_EVENT, onPlayerSource);
  // page_hooks.js may have seen sources before this listener existed; it repeats them.
  document.dispatchEvent(new CustomEvent(BRIDGE_READY_EVENT));

  // Intercept media play and load events; media events do not bubble, so capture them.
  window.addEventListener("play", onMediaEvent, true);
  window.addEventListener("loadeddata", onMediaEvent, true);

  // Initial check and observe DOM changes
  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", checkPage);
  } else {
    checkPage();
  }

  const observer = new MutationObserver(() => {
    checkPage();
  });

  // The document itself, so this also works before its root element exists.
  observer.observe(document, {
    childList: true,
    subtree: true,
    attributes: true,
    attributeFilter: ["src", "data-src", "data-lazy-src", "data-href", "href"]
  });
})();
