"""Works out which site a URL or hostname belongs to, and whether two of them are the same."""

import ipaddress
import urllib.parse

_DEFAULT_PORTS = {"http": 80, "https": 443}


def url_origin(url: str | None) -> str | None:
    """
    The Origin a browser forms for an http(s) URL: lowercase scheme and host, the port only
    when it isn't the scheme's default, and never the URL's user name or password.
    None for anything else.
    """
    if not url or not isinstance(url, str):
        return None
    try:
        parts = urllib.parse.urlsplit(url.strip())
        scheme = parts.scheme.lower()
        host = parts.hostname
        port = parts.port
    except ValueError:
        return None
    if scheme not in _DEFAULT_PORTS or not host:
        return None
    if ":" in host:
        host = f"[{host}]"
    if port is not None and port != _DEFAULT_PORTS[scheme]:
        host = f"{host}:{port}"
    return f"{scheme}://{host}"


def fetch_site(url: str, initiator: str | None) -> str | None:
    """The Sec-Fetch-Site value a browser sends when a page at `initiator` requests `url`.

    None when either is not an http(s) address. "Same site" needs the same scheme too. It goes by
    registrable_domain, so two users of shared hosting (a.github.io, b.github.io) count as one site.
    """
    target, source = url_origin(url), url_origin(initiator)
    if not target or not source:
        return None
    if target == source:
        return "same-origin"
    a, b = urllib.parse.urlsplit(target), urllib.parse.urlsplit(source)
    same_site = a.scheme == b.scheme and registrable_domain(a.hostname) == registrable_domain(b.hostname)
    return "same-site" if same_site else "cross-site"


def is_domain_or_subdomain(hostname: str | None, domain: str) -> bool:
    """
    Checks if a hostname exactly matches a domain or is a valid subdomain of it.
    Prevents suffix injection attacks (e.g. evil-doodstream.com.attacker.net).
    """
    if not hostname or not domain:
        return False
    h = hostname.lower().strip().rstrip(".")  # "dood.to." is the same host as "dood.to"
    d = domain.lower().strip().lstrip(".").rstrip(".")
    if not h or not d:
        return False
    return h == d or h.endswith("." + d)


# Second-level labels that commonly sit under a two-letter country TLD (example.co.uk).
_COUNTRY_SECOND_LEVEL_LABELS = frozenset({"ac", "co", "com", "edu", "gov", "net", "or", "org"})


def _is_ip_address(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return False
    return True


def registrable_domain(hostname: str | None) -> str:
    """
    Returns the domain a hostname's site is registered under, e.g. "example.com" for
    "cdn.example.com" and "example.co.uk" for "www.example.co.uk". IP addresses and
    single-label hosts are returned as they are; "" for empty input.
    """
    if not hostname:
        return ""
    host = hostname.lower().strip().rstrip(".")
    if not host or _is_ip_address(host):
        return host
    labels = host.split(".")
    if len(labels) >= 3 and len(labels[-1]) == 2 and labels[-2] in _COUNTRY_SECOND_LEVEL_LABELS:
        return ".".join(labels[-3:])
    return ".".join(labels[-2:])


def site_label(hostname: str | None) -> str:
    """
    Returns the label that names the site a hostname belongs to, e.g. "example" for
    "cdn.example.com" and "www.example.co.uk". Labels further left are chosen by whoever
    owns that site, so "example.com.attacker.net" belongs to "attacker".
    Returns "" for IP addresses and empty input.
    """
    domain = registrable_domain(hostname)
    if not domain or _is_ip_address(domain):
        return ""
    return domain.split(".")[0]


def host_matches_pattern(hostname: str | None, pattern: str) -> bool:
    """
    Whether a provider pattern matches a hostname. "*dood.to*" matches dood.to and its
    subdomains; a pattern without a dot, such as "*dood*", matches by site name (see
    site_label), also as a prefix of three or more characters ("*dood*" matches
    doodstream.com). Labels left of the site name never count: they are chosen by
    whoever owns the site, so "dood.to.attacker.net" is not a dood site.
    """
    core = pattern.strip().lower().strip("*").lstrip(".").rstrip(".")
    if not hostname or not core:
        return False
    if is_domain_or_subdomain(hostname, core):
        return True
    if "." in core:
        return False
    label = site_label(hostname)
    return label == core or (len(core) >= 3 and label.startswith(core))
