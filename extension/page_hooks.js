// Runs in the page's own JavaScript world (manifest "world": "MAIN"), before the page's
// scripts. Many players are given their source when they are set up but only request it
// when play is pressed, so the network sniffer sees nothing until then. This script
// watches the setup calls of common player libraries and reports the source URLs they are
// given to content.js, which checks and forwards them like any other sighting.
//
// Everything here must leave the page working exactly as before: wrappers pass every call
// through unchanged, and any failure in this script is swallowed.
(function () {
  "use strict";

  // Same names as in content.js.
  const PLAYER_SOURCE_EVENT = "streamdl:player-source";
  const BRIDGE_READY_EVENT = "streamdl:bridge-ready";

  // Keys under which player configs keep things that are never the video itself.
  const SKIPPED_KEYS = new Set([
    "advertising", "ads", "captions", "image", "images", "logo", "poster", "related",
    "sharing", "skin", "subtitles", "thumbnail", "thumbnails", "tracks", "vast",
  ]);
  // Keys that hold a source URL in JW Player, video.js, Clappr and flowplayer configs.
  const SOURCE_KEYS = new Set(["file", "src", "source", "url", "hls", "dash", "manifest"]);
  // Keys that name a source's quality: { file: "720.mp4", label: "720p" }. A title is not
  // one of them, since it names the videos of a playlist.
  const LABEL_KEYS = ["label", "res", "quality"];
  const MAX_DEPTH = 6;
  const MAX_NODES = 300;
  const MAX_REPORTED = 50;

  const reported = new Map();

  // quality: { label, group } of a source that is one of a video's quality choices.
  function report(url, contentType, quality = {}) {
    const detail = JSON.stringify({ url, contentType, ...quality });
    if (reported.has(detail) || reported.size >= MAX_REPORTED) return;
    reported.set(detail, true);
    document.dispatchEvent(new CustomEvent(PLAYER_SOURCE_EVENT, { detail }));
  }

  // content.js asks for a replay once it listens, in case it started after this script.
  document.addEventListener(BRIDGE_READY_EVENT, () => {
    for (const detail of reported.keys()) {
      document.dispatchEvent(new CustomEvent(PLAYER_SOURCE_EVENT, { detail }));
    }
  });

  // A source's declared type ("hls", "application/x-mpegURL", "mp4") as the Content-Type
  // the stream would be served with, so a URL without a file extension is still known.
  function contentTypeFor(type) {
    if (typeof type !== "string") return "";
    const t = type.trim().toLowerCase();
    if (t === "hls" || t === "m3u8" || t.includes("mpegurl")) return "application/x-mpegurl";
    if (t === "dash" || t === "mpd" || t.includes("dash+xml")) return "application/dash+xml";
    if (t === "mp4" || t === "video/mp4") return "video/mp4";
    if (t === "webm" || t === "video/webm") return "video/webm";
    return t.startsWith("video/") ? t : "";
  }

  // An absolute http(s) URL for a string that looks like one, else "". A value under a
  // source key ({ file: "master.m3u8" }) may be a bare relative path; a loose call
  // argument must look like a URL, since players also take element ids ("vplayer").
  function toUrl(value, underSourceKey) {
    if (typeof value !== "string" || !value || value.length > 4096 || /\s/.test(value)) return "";
    if (!underSourceKey && !/^(?:https?:)?\/\/|^\.{0,2}\//i.test(value)) return "";
    if (/^[a-z][a-z\d+.-]*:/i.test(value) && !/^https?:/i.test(value)) return "";
    try {
      const url = new URL(value, document.baseURI);
      return url.protocol === "http:" || url.protocol === "https:" ? url.href : "";
    } catch (e) {
      return "";
    }
  }

  // The quality choices in a config's array of sources: each labelled item's URL and label,
  // or none if fewer than two are labelled. `group`, the first one's URL, ties together the
  // choices of one video, as in content.js.
  function qualityChoices(items) {
    const choices = new Map();
    const urls = new Set();
    for (const item of items.slice(0, MAX_REPORTED)) {
      if (!item || typeof item !== "object") continue;
      const label = LABEL_KEYS.map((key) => item[key])
        .find((value) => (typeof value === "string" && value.trim()) || (typeof value === "number" && value > 0));
      const key = Object.keys(item).find((k) => SOURCE_KEYS.has(k.toLowerCase()) && typeof item[k] === "string");
      const url = label && key ? toUrl(item[key], true) : "";
      if (!url || urls.has(url)) continue;
      urls.add(url);
      choices.set(item, { url, label: String(label) });
    }
    if (choices.size < 2) return new Map();
    const [group] = urls;
    choices.forEach((choice) => { choice.group = group; });
    return choices;
  }

  // Reports every source URL found in a player call's arguments: plain URL strings, and
  // URL strings under source keys of config objects, nested in arrays and playlists.
  function collectSources(value) {
    let nodes = 0;
    const seen = new Set();
    const visit = (node, depth, contentType, underSourceKey = false, choice = null) => {
      if (nodes++ > MAX_NODES || depth > MAX_DEPTH) return;
      if (typeof node === "string") {
        const url = toUrl(node, underSourceKey);
        const isChoice = choice && choice.url === url;
        if (url) report(url, contentType, isChoice ? { label: choice.label, group: choice.group } : {});
        return;
      }
      if (!node || typeof node !== "object" || seen.has(node)) return;
      if (typeof Node !== "undefined" && node instanceof Node) return;
      seen.add(node);
      if (Array.isArray(node)) {
        const choices = qualityChoices(node);
        node.forEach((item) => visit(item, depth + 1, contentType, false, choices.get(item)));
        return;
      }
      const ownType = contentTypeFor(node.type) || contentType;
      for (const key of Object.keys(node)) {
        if (SKIPPED_KEYS.has(key.toLowerCase())) continue;
        const child = node[key];
        if (typeof child === "string") {
          if (SOURCE_KEYS.has(key.toLowerCase())) visit(child, depth + 1, ownType, true, choice);
        } else {
          visit(child, depth + 1, ownType);
        }
      }
    };
    try {
      visit(value, 0, "");
    } catch (e) {}
  }

  function inspectArgs(args) {
    for (const arg of args) collectSources(arg);
  }

  const wrappedMethods = new WeakSet();

  // Wraps the named methods of a player instance so their arguments are inspected.
  function watchMethods(instance, names) {
    if (!instance || (typeof instance !== "object" && typeof instance !== "function")) return;
    for (const name of names) {
      try {
        const original = instance[name];
        if (typeof original !== "function" || wrappedMethods.has(original)) continue;
        const wrapper = function (...args) {
          inspectArgs(args);
          return original.apply(this, args);
        };
        wrappedMethods.add(wrapper);
        instance[name] = wrapper;
      } catch (e) {}
    }
  }

  const proxies = new WeakMap();

  // A transparent stand-in for a player function or class: calls and `new` go through
  // unchanged, the arguments are inspected, and the returned player's methods watched.
  // A Proxy keeps every property of the original (version, key, plugins) as it was.
  function watchCallable(target, methodNames) {
    if (typeof target !== "function") return target;
    if (proxies.has(target)) return proxies.get(target);
    const proxy = new Proxy(target, {
      apply(fn, thisArg, args) {
        inspectArgs(args);
        const result = Reflect.apply(fn, thisArg, args);
        watchMethods(result, methodNames);
        return result;
      },
      construct(fn, args, newTarget) {
        inspectArgs(args);
        const result = Reflect.construct(fn, args, newTarget === proxy ? fn : newTarget);
        watchMethods(result, methodNames);
        return result;
      },
    });
    proxies.set(target, proxy);
    proxies.set(proxy, proxy);
    return proxy;
  }

  // Calls onValue with a global's value now and whenever the page assigns it, and serves
  // the page what onValue returns. Libraries loaded later assign their global then.
  function watchGlobal(name, onValue) {
    try {
      const existing = Object.getOwnPropertyDescriptor(window, name);
      if (existing && !existing.configurable) return;
      const initial = existing && "value" in existing ? existing.value : undefined;
      let served = initial === undefined ? undefined : onValue(initial);
      Object.defineProperty(window, name, {
        configurable: true,
        enumerable: true,
        get() {
          return served;
        },
        set(value) {
          try {
            served = onValue(value);
          } catch (e) {
            served = value;
          }
        },
      });
    } catch (e) {}
  }

  // jwplayer("id").setup({ file | sources | playlist }), and .load(playlist) later.
  watchGlobal("jwplayer", (value) => watchCallable(value, ["setup", "load"]));
  // videojs(el, { sources }), and player.src(...) later.
  watchGlobal("videojs", (value) => watchCallable(value, ["src"]));
  // flowplayer(el, { clip: { sources } }), and api.load(...) later.
  watchGlobal("flowplayer", (value) => watchCallable(value, ["load"]));
  // new Clappr.Player({ source | sources }), and player.load(...) later.
  watchGlobal("Clappr", (value) => {
    try {
      if (value && typeof value.Player === "function") value.Player = watchCallable(value.Player, ["load"]);
    } catch (e) {}
    return value;
  });
})();
