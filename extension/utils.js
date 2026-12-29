// StreamDL Extension Shared Utilities
const DEFAULT_SERVER_URL = "http://localhost:7921";

// Built-in Doodstream domains; each also covers its subdomains. Must equal DOODSTREAM_DOMAINS
// in server/config.py (tests/extension/test_utils.py checks this).
const DOODSTREAM_DOMAINS = [
  "doodstream.com",
  "dood.cx",
  "dood.la",
  "dood.pm",
  "dood.re",
  "dood.sh",
  "dood.so",
  "dood.to",
  "dood.video",
  "dood.watch",
  "dood.wf",
  "dood.ws",
  "playmogo.com",
  "cloudatacdn.com",
];

/**
 * webRequest URL filters for Doodstream hosts, whose stream requests carry no media
 * file extension. "*://*.example.com/*" also matches the bare domain.
 */
function doodstreamRequestFilters() {
  return DOODSTREAM_DOMAINS.map((d) => `*://*.${d}/*`);
}

/**
 * Lower-cased hostname of a URL without a trailing dot, or "" if it does not parse.
 */
function urlHostname(url) {
  if (!url || typeof url !== "string") return "";
  try {
    // URL.hostname keeps the brackets around an IPv6 address; Python's urlparse().hostname does not.
    return new URL(url).hostname.toLowerCase().replace(/\.+$/, "").replace(/^\[(.*)\]$/, "$1");
  } catch (e) {
    return "";
  }
}

/**
 * Whether a hostname is exactly a domain or one of its subdomains (server/hosts.py
 * is_domain_or_subdomain). "dood.to.attacker.net" is not under "dood.to".
 */
function isDomainOrSubdomain(hostname, domain) {
  if (!hostname || !domain) return false;
  const h = hostname.toLowerCase().trim().replace(/\.+$/, "");
  const d = domain.toLowerCase().trim().replace(/^\.+/, "").replace(/\.+$/, "");
  if (!h || !d) return false;
  return h === d || h.endsWith("." + d);
}

const COUNTRY_SECOND_LEVEL_LABELS = new Set(["ac", "co", "com", "edu", "gov", "net", "or", "org"]);

// Four decimal octets of 0-255 without leading zeros.
const IPV4_ADDRESS = /^(25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)(\.(25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)){3}$/;

/** Whether a host is an IP address, as Python's ipaddress.ip_address accepts them. */
function isIpAddress(host) {
  if (IPV4_ADDRESS.test(host)) return true;
  if (!host.includes(":")) return false;
  try {
    new URL(`http://[${host}]/`);
    return true;
  } catch (e) {
    return false;
  }
}

/**
 * The domain a hostname's site is registered under (server/hosts.py registrable_domain):
 * "example.com" for "cdn.example.com", "example.co.uk" for "www.example.co.uk".
 * IP addresses and single-label hosts are returned as they are.
 */
function registrableDomain(hostname) {
  if (!hostname) return "";
  const host = hostname.toLowerCase().trim().replace(/\.+$/, "");
  if (!host || isIpAddress(host)) return host;
  const labels = host.split(".");
  const isCountrySecondLevel =
    labels.length >= 3 &&
    labels[labels.length - 1].length === 2 &&
    COUNTRY_SECOND_LEVEL_LABELS.has(labels[labels.length - 2]);
  return labels.slice(isCountrySecondLevel ? -3 : -2).join(".");
}

/**
 * The label naming the site a hostname belongs to (server/hosts.py site_label):
 * "example" for "cdn.example.com" and "www.example.co.uk"; "" for IP addresses.
 */
function siteLabel(hostname) {
  const domain = registrableDomain(hostname);
  if (!domain || isIpAddress(domain)) return "";
  return domain.split(".")[0];
}

function isDoodstreamUrl(url) {
  const host = urlHostname(url);
  return DOODSTREAM_DOMAINS.some((d) => isDomainOrSubdomain(host, d));
}

/**
 * Resolves the server base URL, checking chrome.storage.local for custom serverUrl or serverPort.
 * Falls back to DEFAULT_SERVER_URL.
 */
function getServerUrl() {
  return new Promise((resolve) => {
    if (typeof chrome !== "undefined" && chrome.storage && chrome.storage.local) {
      try {
        chrome.storage.local.get(["serverUrl", "serverPort"], (res) => {
          if (chrome.runtime && chrome.runtime.lastError) {
            return resolve(DEFAULT_SERVER_URL);
          }
          if (res) {
            if (typeof res.serverUrl === "string" && res.serverUrl.trim()) {
              return resolve(res.serverUrl.trim().replace(/\/+$/, ""));
            }
            if (res.serverPort) {
              return resolve(`http://localhost:${res.serverPort}`);
            }
          }
          resolve(DEFAULT_SERVER_URL);
        });
        return;
      } catch (e) {
        // Fall back to default
      }
    }
    resolve(DEFAULT_SERVER_URL);
  });
}

/**
 * Saves a custom server URL or port into chrome.storage.local.
 */
function setServerUrl(urlOrPort) {
  return new Promise((resolve, reject) => {
    if (typeof chrome !== "undefined" && chrome.storage && chrome.storage.local) {
      const payload = {};
      if (typeof urlOrPort === "number" || (typeof urlOrPort === "string" && /^\d+$/.test(urlOrPort.trim()))) {
        payload.serverPort = parseInt(urlOrPort, 10);
      } else if (typeof urlOrPort === "string" && urlOrPort.trim()) {
        payload.serverUrl = urlOrPort.trim().replace(/\/+$/, "");
      }
      chrome.storage.local.set(payload, () => {
        if (chrome.runtime && chrome.runtime.lastError) {
          return reject(chrome.runtime.lastError);
        }
        resolve();
      });
    } else {
      resolve();
    }
  });
}

/**
 * Extracts base stream directory key (protocol://host/path/without_filename) to group variant streams.
 */
function getStreamKey(url) {
  try {
    const u = new URL(url);
    const segments = u.pathname.split("/").filter(Boolean);
    segments.pop(); // remove filename
    return `${u.origin}/${segments.join("/")}`;
  } catch (e) {
    return url.split("?")[0];
  }
}

// File extensions of segments, subtitles and page assets that are never a stream to offer.
const EXCLUDED_EXTENSIONS = [
  ".ts", ".m4s", ".aac", ".jpg", ".png", ".gif", ".svg", ".vtt", ".srt", ".css", ".js",
];

// Extensions of files that are themselves a stream, so their own name decides exclusion.
const STREAM_EXTENSIONS = [".m3u8", ".mpd", ".mp4", ".webm"];

/**
 * Lower-cased URL path without query string or fragment.
 */
function urlPathname(url) {
  try {
    return new URL(url).pathname.toLowerCase();
  } catch (e) {
    return url.split(/[?#]/)[0].toLowerCase();
  }
}

/**
 * Lower-cased file names of http(s) URLs carried in query parameter values, as an HLS
 * proxy does with "/proxy?url=https://cdn.example/hls/segment-1.m4s".
 */
function embeddedUrlFilenames(url) {
  let params;
  try {
    params = new URL(url).searchParams;
  } catch (e) {
    return [];
  }
  const names = [];
  // forEach, not for...of: in a Firefox content script the URL is seen through an Xray
  // wrapper, and iterators of Xray-wrapped objects are not iterable there.
  params.forEach((value) => {
    if (!/^https?:\/\//i.test(value)) return;
    const name = urlPathname(value).split("/").pop();
    if (name) names.push(name);
  });
  return names;
}

/**
 * Whether a lower-cased file name is a media segment, subtitle or page asset.
 */
function isExcludedFilename(name) {
  return (
    EXCLUDED_EXTENSIONS.some((ext) => name.endsWith(ext)) ||
    name.includes("segment-") ||
    name.startsWith("seg-") ||
    name.startsWith("fragment")
  );
}

/**
 * Determines stream type, master vs variant status, and exclusions.
 */
function analyzeStreamUrl(url, typeHint = "", contentType = "") {
  if (!url || typeof url !== "string") return null;

  const lower = url.toLowerCase();
  const lowerCt = (contentType || "").toLowerCase();
  const filename = urlPathname(url).split("/").pop() || "";

  // Exclude segment chunks, transport streams, subtitles, images, styles. Judged by file
  // names alone, so "cdn.tsunami.example" or "/segment-reel/master.m3u8" still count. A
  // proxy path ("/proxy?url=...") is also judged by the upstream URL it carries, unless the
  // path names a stream file itself ("master.m3u8?poster=https://.../a.jpg").
  const candidates = STREAM_EXTENSIONS.some((ext) => filename.endsWith(ext))
    ? [filename]
    : [filename, ...embeddedUrlFilenames(url)];
  if (lowerCt.includes("mp2t") || candidates.some(isExcludedFilename)) {
    return null;
  }

  let type = "other";
  let isMaster = false;
  let isVariant = false;

  // Doodstream detection by host, so "dood." elsewhere in a URL does not count
  if (isDoodstreamUrl(url)) {
    type = "Doodstream Video";
    isMaster = true;
  } else if (lower.includes("remote_control.php")) {
    type = "Direct MP4 Stream";
    isMaster = true;
  } else if (lower.includes(".m3u8") || lowerCt.includes("mpegurl")) {
    type = "HLS (.m3u8)";

    // Check if this is a variant/child playlist (e.g. index-f2-v1-a1.m3u8, 720p.m3u8, chunklist)
    if (
      /[-_][fva]\d+/i.test(filename) ||
      filename.includes("chunklist") ||
      filename.includes("rendition") ||
      filename.includes("tracks-") ||
      /\b(1080p|720p|480p|360p|240p)\.m3u8/i.test(filename)
    ) {
      isVariant = true;
      isMaster = false;
    } else if (
      filename === "master.m3u8" ||
      filename === "playlist.m3u8" ||
      filename === "manifest.m3u8" ||
      filename === "index.m3u8" ||
      filename === "main.m3u8" ||
      filename.includes("master") ||
      filename.includes("manifest")
    ) {
      isMaster = true;
    }
  } else if (lower.includes(".mpd") || lowerCt.includes("dash")) {
    type = "DASH (.mpd)";
    isMaster = true;
  } else if (lower.includes(".mp4") || lowerCt.includes("mp4")) {
    type = "MP4 Video";
    isMaster = true;
  } else if (lower.includes(".webm") || lowerCt.includes("webm")) {
    type = "WebM Video";
    isMaster = true;
  } else if (typeHint === "media" || lowerCt.startsWith("video/")) {
    type = "Direct Media Stream";
    isMaster = true;
  } else {
    return null;
  }

  return { type, isMaster, isVariant, filename };
}

/**
 * The address a download button points at, from its href or data-href, such as
 * <span class="download-link" data-href="/get_file/.../clip_720p.mp4/?download=true">,
 * resolved against `baseUrl`; "" unless it is an http(s) URL whose file is a stream file
 * (.mp4, .webm, .m3u8 or .mpd). The file name may end in "/", as "clip.mp4/?download=true".
 */
function downloadLinkUrl(value, baseUrl) {
  if (!value || typeof value !== "string") return "";
  let url;
  try {
    url = new URL(value.trim(), baseUrl).href;
  } catch (e) {
    return "";
  }
  if (!isHttpUrl(url)) return "";
  const name = urlPathname(url).replace(/\/+$/, "").split("/").pop() || "";
  if (!STREAM_EXTENSIONS.some((ext) => name.endsWith(ext))) return "";
  return analyzeStreamUrl(url) ? url : "";
}

// What a stream's address serves, as analyzeStreamUrl names it. A download link's own type
// says only where it was found.
function mediaType(stream) {
  return (stream.isDownloadLink ? analyzeStreamUrl(stream.url)?.type : stream.type) || "";
}

/** Whether a stream is an HLS or DASH playlist, which can offer several qualities. */
function isPlaylist(stream) {
  return /^(HLS|DASH)\b/.test(mediaType(stream));
}

/**
 * Whether a stream is the playlist listing all of a video's qualities. `stream.isMaster` alone
 * does not tell: it ranks captures, and a plain video file has it too. One quality of several
 * is not the master, whatever its file type.
 */
function isMasterPlaylist(stream) {
  return Boolean(stream.isMaster) && !stream.qualityGroup && isPlaylist(stream);
}

/**
 * Whether a stream is one video file, whose resolution cannot be chosen. An embedded player
 * page may offer several, and so may an address known only to be media, which can turn out to
 * be a playlist: that counts as a file once a file's size was seen for it.
 */
function isSingleFile(stream) {
  const type = mediaType(stream);
  if (!type || stream.isEmbed || isPlaylist(stream)) return false;
  return type !== "Direct Media Stream" || stream.size > 0;
}

// Longest download button text kept; the page decides what it says.
const MAX_LINK_LABEL_LENGTH = 100;

/**
 * A download button's text on one line, such as "MP4 720p, 73.54 Mb".
 */
function cleanLinkLabel(text) {
  if (!text || typeof text !== "string") return "";
  return text.replace(/\s+/g, " ").trim().slice(0, MAX_LINK_LABEL_LENGTH);
}

/**
 * A quality choice's name from its candidate attribute values: the first that is set, with a
 * bare height such as "720" written as "720p".
 */
function qualityLabel(values) {
  const label = values.map(cleanLinkLabel).find(Boolean) || "";
  return /^\d{3,4}$/.test(label) ? `${label}p` : label;
}

const LABEL_SIZE_UNITS = { b: 0, k: 1, m: 2, g: 3, t: 4 };

/**
 * The file size a download button states, in bytes: 75842273 for "MP4 720p, 72.33 Mb".
 * The last size in the text counts. Sites write "Mb" and "MB" alike for megabytes, so any
 * B/KB/MB/GB/TB (or KiB...) is read as bytes, 1024-based like the dashboard shows sizes.
 * The result is rounded and rough. Null when the text states no size.
 */
function labelSizeBytes(text) {
  if (!text || typeof text !== "string") return null;
  const pattern = /(\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:[.,]\d+)?)\s*([kmgt]?)(?:i?b)(?![a-z])/gi;
  let last = null;
  for (const match of text.matchAll(pattern)) last = match;
  if (!last) return null;
  const digits = /^\d{1,3}(?:,\d{3})+/.test(last[1]) ? last[1].replace(/,/g, "") : last[1].replace(",", ".");
  const bytes = Math.round(Number(digits) * 1024 ** LABEL_SIZE_UNITS[last[2].toLowerCase() || "b"]);
  return Number.isSafeInteger(bytes) && bytes > 0 ? bytes : null;
}

/**
 * The height a download link or quality choice offers, from its label, else its file name:
 * 720 for "MP4 720p", "720p60" or "clip_720p.mp4", 2160 for "4K". -1 for a preview, 0 when unknown.
 */
function downloadLinkHeight(stream) {
  const texts = [stream.label, extractFilename(stream.url)].filter((t) => typeof t === "string");
  for (const text of texts) {
    const match = /(?:^|[^a-z0-9])(\d{3,4})p(?:\d{2,3})?(?![a-z0-9])/i.exec(text);
    if (match) return Number(match[1]);
    if (/(?:^|[^a-z0-9])4k(?![a-z0-9])/i.test(text)) return 2160;
  }
  return texts.some((t) => /preview/i.test(t)) ? -1 : 0;
}

/**
 * A Cookie header from cookies.getAll() results, ordered like a browser sends them:
 * longer paths first, otherwise as given.
 */
function formatCookieHeader(cookies) {
  if (!Array.isArray(cookies)) return "";
  const pathLength = (c) => (typeof c.path === "string" ? c.path.length : 0);
  return cookies
    .filter((c) => c && typeof c.name === "string" && typeof c.value === "string" && (c.name || c.value))
    .map((c, i) => ({ c, i }))
    .sort((a, b) => pathLength(b.c) - pathLength(a.c) || a.i - b.i)
    .map(({ c }) => (c.name ? `${c.name}=${c.value}` : c.value))
    .join("; ");
}

// A positive whole byte count from a header value, or null.
function positiveByteCount(value) {
  if (!/^\d+$/.test(value)) return null;
  const n = Number(value);
  return Number.isSafeInteger(n) && n > 0 ? n : null;
}

/**
 * Total length of a media file from a response: the total in Content-Range
 * ("bytes 0-1023/734003200"), as players fetch in ranges, else Content-Length of a
 * plain uncompressed 200 response. Null for manifests (their length is the playlist's)
 * and when the response does not tell.
 */
function mediaSizeFromHeaders(statusCode, responseHeaders) {
  const header = (name) => {
    const found = (responseHeaders || []).find((h) => h && typeof h.name === "string" && h.name.toLowerCase() === name);
    return found ? String(found.value || "").trim() : "";
  };
  const contentType = header("content-type").toLowerCase();
  if (contentType.includes("mpegurl") || contentType.includes("dash+xml")) return null;
  const range = /^bytes\s+(?:\d+-\d+|\*)\/(\d+)$/i.exec(header("content-range"));
  if (range) return positiveByteCount(range[1]);
  if (statusCode !== 200) return null;
  const encoding = header("content-encoding").toLowerCase();
  if (encoding && encoding !== "identity") return null;
  return positiveByteCount(header("content-length"));
}

/**
 * Extracts captured request context, including the browser's actual language preference.
 */
function extractHeaders(requestHeaders) {
  const result = {};
  if (!Array.isArray(requestHeaders)) return result;
  for (const h of requestHeaders) {
    if (!h.name || !h.value) continue;
    const lower = h.name.toLowerCase();
    if (lower === "referer") {
      result["Referer"] = h.value;
    } else if (lower === "origin") {
      result["Origin"] = h.value;
    } else if (lower === "user-agent") {
      result["User-Agent"] = h.value;
    } else if (lower === "cookie") {
      result["Cookie"] = h.value;
    } else if (lower === "accept-language") {
      result["Accept-Language"] = h.value;
    }
  }
  return result;
}

/**
 * Whether a string parses as an http or https URL.
 */
function isHttpUrl(url) {
  if (!url || typeof url !== "string") return false;
  try {
    const { protocol } = new URL(url);
    return protocol === "http:" || protocol === "https:";
  } catch (e) {
    return false;
  }
}

// Path segments that player embeds use, such as "/e/abc123", "/embed/abc" or "/player/abc".
const EMBED_PATH_RE = /\/(?:e|v|embed|embeds|player|video|videos|watch)(?:\/|[-_.]|$)/i;

// Frames rendered smaller than this are ads, buttons or tracking frames, not players.
const MIN_EMBED_WIDTH = 200;
const MIN_EMBED_HEIGHT = 112;

/**
 * Whether a frame looks like an embedded video player that yt-dlp or a resolver can be
 * given instead of a stream: an http(s) frame other than the page itself that allows
 * fullscreen or has a player-like path, and is not rendered tiny. width/height are the
 * frame's size in CSS pixels; 0 or missing means unknown and never rules a frame out.
 */
function isLikelyPlayerEmbed(src, { pageUrl = "", allowFullscreen = false, allow = "", width = 0, height = 0 } = {}) {
  if (!isHttpUrl(src)) return false;
  const withoutHash = (url) => url.split("#", 1)[0];
  if (pageUrl && withoutHash(src) === withoutHash(pageUrl)) return false;
  const known = (n) => typeof n === "number" && Number.isFinite(n) && n > 0;
  if ((known(width) && width < MIN_EMBED_WIDTH) || (known(height) && height < MIN_EMBED_HEIGHT)) return false;
  return Boolean(allowFullscreen) || /\bfullscreen\b/i.test(allow || "") || EMBED_PATH_RE.test(new URL(src).pathname);
}

/**
 * Whether a stream requested with `referer` came from the player page `embedUrl`: the
 * same URL, or the same path and query on another host, as when an embed address
 * redirects to a mirror domain ("/e/abc123" on both). Paths with fewer than two
 * segments only match on the same host.
 */
function isStreamFromEmbed(embedUrl, referer) {
  if (!isHttpUrl(embedUrl) || !isHttpUrl(referer)) return false;
  const embed = new URL(embedUrl);
  const source = new URL(referer);
  if (embed.pathname !== source.pathname || embed.search !== source.search) return false;
  return embed.origin === source.origin || embed.pathname.split("/").filter(Boolean).length >= 2;
}

/**
 * Detected streams in display order: a page's download links first, highest quality first
 * and previews last; then captured streams (as stored, but the quality choices of one video
 * together, highest first); embedded players last, so a captured stream is preselected over
 * the player page it came from.
 */
function orderStreamsForDisplay(streams) {
  const list = Array.isArray(streams) ? streams : [];
  const links = list.filter((s) => s.isDownloadLink);
  const byHeight = (items) => {
    const heights = new Map(items.map((s) => [s, downloadLinkHeight(s)]));
    return items.sort((a, b) => heights.get(b) - heights.get(a));
  };
  const captured = list.filter((s) => !s.isDownloadLink && !s.isEmbed);
  return [
    ...byHeight(links),
    ...captured.flatMap((s, i) => {
      if (!s.qualityGroup) return [s];
      const sameVideo = (other) => other.qualityGroup === s.qualityGroup;
      return captured.findIndex(sameVideo) === i ? byHeight(captured.filter(sameVideo)) : [];
    }),
    ...list.filter((s) => !s.isDownloadLink && s.isEmbed),
  ];
}

/**
 * The Origin a browser sends for a request from a Referer URL, like the server's url_origin:
 * lowercase scheme and host, no credentials or default port. "" for anything but http(s),
 * whose URL.origin would be "null" (about:, data:) or "file://", never a sent Origin.
 */
function deriveOriginFromReferer(referer) {
  return isHttpUrl(referer) ? new URL(referer).origin : "";
}

/**
 * The Referer a browser sends when `pageUrl` requests `url`, under its default policy
 * (strict-origin-when-cross-origin): the whole page address on the same origin, only
 * "https://host/" on another. "" for a page that is not http(s), which sends none.
 */
function refererForRequest(pageUrl, url) {
  if (!isHttpUrl(pageUrl)) return "";
  const page = new URL(pageUrl);
  if (!isHttpUrl(url) || new URL(url).origin !== page.origin) return `${page.origin}/`;
  return `${page.origin}${page.pathname}${page.search}`;
}

/**
 * Headers for a download request: the captured ones, plus Referer, an Origin derived from
 * the Referer, and User-Agent wherever the capture lacks them (in any letter case).
 * `referer` is the page the stream was found on. A stream found before it was played has no
 * captured request, and a CDN may refuse a Referer the browser would not have sent for `url`.
 */
function fillRequestHeaders(captured, { url = "", referer = "", userAgent = "" } = {}) {
  const headers = { ...(captured || {}) };
  const keyOf = (name) => Object.keys(headers).find((key) => key.toLowerCase() === name.toLowerCase());
  const fill = (name, value) => {
    if (value && !keyOf(name)) headers[name] = value;
  };
  fill("Referer", refererForRequest(referer, url));
  const refererKey = keyOf("Referer");
  fill("Origin", refererKey ? deriveOriginFromReferer(headers[refererKey]) : "");
  fill("User-Agent", userAgent);
  return headers;
}

/**
 * Whether a provider pattern matches a hostname (server/hosts.py host_matches_pattern):
 * "*dood.to*" matches dood.to and its subdomains, and a pattern without a dot, such as
 * "*dood*", matches by site name. Labels left of the site name never count.
 */
function hostMatchesPattern(hostname, pattern) {
  if (!hostname || !pattern || typeof pattern !== "string") return false;
  const core = pattern.trim().toLowerCase().replace(/^\*+|\*+$/g, "").replace(/^\.+/, "").replace(/\.+$/, "");
  if (!core) return false;
  if (isDomainOrSubdomain(hostname, core)) return true;
  if (core.includes(".")) return false;
  const label = siteLabel(hostname);
  return label === core || (core.length >= 3 && label.startsWith(core));
}

/**
 * Matches a provider pattern against the host of a URL, as the server's _find_provider in
 * server/config.py does. Paths and query strings never count.
 */
function matchPattern(pattern, url) {
  return hostMatchesPattern(urlHostname(url), pattern);
}

/**
 * Matches candidate URLs/referers against configured providers from settings.json.
 */
function detectProvider(url, referer = "", configuredProviders = []) {
  const candidates = [url, referer].filter(Boolean);
  const providers = Array.isArray(configuredProviders) ? configuredProviders : [];
  for (const p of providers) {
    const patterns = Array.isArray(p.patterns) ? p.patterns : [];
    for (const pattern of patterns) {
      for (const candidate of candidates) {
        if (matchPattern(pattern, candidate)) {
          return p.name || p.id;
        }
      }
    }
  }
  // Unconfigured hosts are grouped by site, as server/config.py match_provider does.
  return registrableDomain(urlHostname(url));
}

/**
 * Extracts a readable filename from a stream URL.
 */
function extractFilename(url) {
  if (!url || typeof url !== "string") return "stream";
  try {
    const u = new URL(url);
    const parts = u.pathname.split("/").filter(Boolean);
    return parts.pop() || "stream";
  } catch (e) {
    return url.split("?")[0].split("/").pop() || "stream";
  }
}

/** Letters and digits only, lowercase and without accents, so "Daily-Motion" equals "dailymotion". */
function comparableName(text) {
  return text.normalize("NFKD").toLowerCase().replace(/[^\p{L}\p{N}]/gu, "");
}

/**
 * A page title without the site name at its end: "Movie - SiteName" on sitename.com gives "Movie".
 * Only the page's own site or a "www." address is removed. Any other ending may belong to the
 * title, such as an episode, a song name or "Node.js". Dashes separate only between spaces,
 * so "Spider-Man" stays whole.
 */
function cleanVideoTitle(rawTitle, pageUrl) {
  if (!rawTitle || typeof rawTitle !== "string") return "";
  const title = rawTitle.trim();
  // The greedy first group makes this the last separator.
  const match = title.match(/^(.*\S)(?:\s+[-–—]\s+|\s*\|\s*)(\S.*)$/);
  if (!match) return title;
  const [, name, ending] = match;
  if (/^www\.\S+$/i.test(ending)) return name;

  const host = urlHostname(pageUrl);
  const siteNames = [siteLabel(host), registrableDomain(host)].map(comparableName).filter(Boolean);
  return siteNames.includes(comparableName(ending)) ? name : title;
}

/**
 * Formats a byte count like the server's format_bytes (server/utils.py): 1024-based,
 * one decimal. Null for anything that is not a positive number.
 */
function formatBytes(bytes) {
  if (typeof bytes !== "number" || !Number.isFinite(bytes) || bytes <= 0) return null;
  let value = bytes;
  for (const unit of ["B", "KB", "MB", "GB", "TB"]) {
    if (value < 1024) return `${value.toFixed(1)} ${unit}`;
    value /= 1024;
  }
  return `${value.toFixed(1)} PB`;
}

/**
 * A download button's text without a leading "Download", which the popup already says; ""
 * when nothing else is left, or for a stream that is not a download link.
 */
function downloadLinkName(stream) {
  if (!stream.isDownloadLink) return "";
  return (stream.label || "").replace(/^download(?![\p{L}\p{N}])[\s:–—-]*/iu, "");
}

/**
 * The name the popup's preview shows for a stream. A download link is named by its button
 * ("MP4 720p, 73.54 Mb"). The last part of an embed's or Doodstream address ("abc123") says
 * little, so those also show their host.
 */
function streamDisplayName(stream) {
  const filename = extractFilename(stream.url);
  if (stream.qualityGroup) return `${stream.label} · ${filename}`;
  if (stream.isDownloadLink) return downloadLinkName(stream) || filename;
  return stream.isEmbed || isDoodstreamUrl(stream.url) ? `${urlHostname(stream.url)}/${filename}` : filename;
}

/**
 * Formats a display label for stream selector dropdowns, with the size the browser saw.
 */
function formatStreamLabel(stream, configuredProviders = []) {
  if (!stream || !stream.url) return "Unknown stream";
  try {
    const u = new URL(stream.url);
    const fn = extractFilename(stream.url);
    const provider = detectProvider(stream.url, stream.referer, configuredProviders);
    const prefix = stream.isDownloadLink ? "[Download] " : stream.isEmbed ? "[Embed] "
      : stream.qualityGroup ? `[${stream.label}] ` : isMasterPlaylist(stream) ? "[Master] " : "";
    const name = downloadLinkName(stream) || fn;
    const size = formatBytes(stream.size);
    return `${prefix}${name} (${provider || u.hostname})${size ? ` · ${size}` : ""}`;
  } catch (e) {
    return stream.url.substring(0, 45) + "...";
  }
}

// Display validation messages without echoing captured URLs, cookies, or raw inputs.
function apiErrorMessage(data, fallback) {
  if (data && typeof data.error === "string") return data.error;
  if (data && typeof data.detail === "string") return data.detail;
  if (data && Array.isArray(data.detail)) {
    const messages = data.detail.filter(item => item && typeof item.msg === "string").map(item => {
      // The server's own validators (server/models.py) write whole sentences; pydantic only prefixes them.
      if (item.type === "value_error") return item.msg.replace(/^Value error, /, "");
      const location = Array.isArray(item.loc) ? item.loc.filter(part => typeof part === "string" || typeof part === "number").filter(part => part !== "body").join(".") : "";
      return location ? `${location}: ${item.msg}` : item.msg;
    });
    return messages.length ? messages.join("; ") : fallback;
  }
  if (data && typeof data.message === "string") return data.message;
  return fallback;
}

// Global exposure for browser contexts (ServiceWorker / Window)
if (typeof globalThis !== "undefined") {
  globalThis.StreamDLUtils = {
    apiErrorMessage,
    DEFAULT_SERVER_URL,
    getServerUrl,
    setServerUrl,
    getStreamKey,
    analyzeStreamUrl,
    extractHeaders,
    mediaSizeFromHeaders,
    isPlaylist,
    isMasterPlaylist,
    isSingleFile,
    isHttpUrl,
    isLikelyPlayerEmbed,
    isStreamFromEmbed,
    STREAM_EXTENSIONS,
    downloadLinkUrl,
    cleanLinkLabel,
    qualityLabel,
    labelSizeBytes,
    downloadLinkHeight,
    formatCookieHeader,
    orderStreamsForDisplay,
    deriveOriginFromReferer,
    fillRequestHeaders,
    DOODSTREAM_DOMAINS,
    doodstreamRequestFilters,
    isDomainOrSubdomain,
    registrableDomain,
    siteLabel,
    hostMatchesPattern,
    matchPattern,
    detectProvider,
    extractFilename,
    cleanVideoTitle,
    formatBytes,
    streamDisplayName,
    formatStreamLabel,
  };
}
