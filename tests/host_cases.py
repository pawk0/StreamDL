"""
Host cases shared by the server's domain helpers (server/utils.py) and their copies in the
extension (extension/utils.js). Both test suites run every table, so the two
implementations cannot drift apart unnoticed.
"""

# (hostname, domain, expected) for is_domain_or_subdomain / isDomainOrSubdomain.
DOMAIN_OR_SUBDOMAIN_CASES = [
    ("doodstream.com", "doodstream.com", True),
    ("sub.doodstream.com", "doodstream.com", True),
    ("cdn.video.doodstream.com", "doodstream.com", True),
    ("cloudatacdn.com", "cloudatacdn.com", True),
    ("node1.cloudatacdn.com", "cloudatacdn.com", True),
    # Suffix attacks and subdomains of other domains
    ("evil-doodstream.com.attacker.net", "doodstream.com", False),
    ("attacker-doodstream.com", "doodstream.com", False),
    ("doodstream.com.attacker.com", "doodstream.com", False),
    ("notdoodstream.com", "doodstream.com", False),
    ("evilcloudatacdn.com", "cloudatacdn.com", False),
    ("", "doodstream.com", False),
    (None, "doodstream.com", False),
    ("CDN.DoodStream.COM", "doodstream.com", True),
    ("cdn.doodstream.com", ".doodstream.com", True),
    ("doodstream.com.", "doodstream.com", True),
    ("cdn.doodstream.com.", "doodstream.com.", True),
    ("doodstream.com", "", False),
    ("doodstream.com", ".", False),
    ("doodstream.com", None, False),
]

# (hostname, expected) for site_label / siteLabel.
SITE_LABEL_CASES = [
    ("dood.to", "dood"),
    ("cdn.dood.re", "dood"),
    ("a.b.c.doodstream.com", "doodstream"),
    ("DOOD.Watch", "dood"),
    ("dood.to.", "dood"),
    ("www.example.co.uk", "example"),
    ("example.com.au", "example"),
    ("example.ac.jp", "example"),
    # Labels left of the site name belong to whoever owns the site.
    ("dood.to.attacker.net", "attacker"),
    ("dood.example.co.uk", "example"),
    # A two-letter TLD alone is not treated as a country second-level domain.
    ("co.uk", "co"),
    ("video.co", "video"),
    ("localhost", "localhost"),
    ("127.0.0.1", ""),
    ("::1", ""),
    ("fe80::1", ""),
    # Not IP addresses: an octet over 255, or one with a leading zero.
    ("999.1.1.1", "1"),
    ("01.2.3.4", "3"),
    ("", ""),
    (".", ""),
    (None, ""),
]

# (hostname, expected) for registrable_domain / registrableDomain.
REGISTRABLE_DOMAIN_CASES = [
    ("cdn.example.com", "example.com"),
    ("example.com", "example.com"),
    ("www.example.co.uk", "example.co.uk"),
    ("a.b.example.com.au", "example.com.au"),
    ("DOOD.TO.", "dood.to"),
    (" Example.COM ", "example.com"),
    ("co.uk", "co.uk"),
    ("localhost", "localhost"),
    ("192.168.1.100", "192.168.1.100"),
    ("255.255.255.255", "255.255.255.255"),
    ("999.1.1.1", "1.1"),
    ("::1", "::1"),
    ("fe80::1", "fe80::1"),
    ("", ""),
    (None, ""),
]

# (hostname, pattern, expected) for host_matches_pattern / hostMatchesPattern.
HOST_PATTERN_CASES = [
    ("dood.to", "*dood.to*", True),
    ("www.dood.to", "dood.to", True),
    ("dood.to", " *DOOD.TO* ", True),
    ("dood.to", "*.dood.to.*", True),
    ("dood.to.evil.example", "*dood.to*", False),
    ("evildood.to", "*dood.to*", False),
    # A pattern without a dot matches the site name, or a prefix of it of 3+ characters.
    ("doodstream.com", "*dood*", True),
    ("cdn.dood.re", "*dood*", True),
    ("dood.cdn.evil.example", "*dood*", False),
    ("dood.example.co.uk", "*dood*", False),
    ("example.co.uk", "*example*", True),
    ("doodstream.com", "*do*", False),
    ("do.example", "*do*", True),
    ("localhost", "*localhost*", True),
    ("localhost", "*loc*", True),
    ("127.0.0.1", "*127.0.0.1*", True),
    ("127.0.0.1", "*0*", False),
    ("::1", "*::1*", True),
    ("999.1.1.1", "*1*", True),
    ("dood.to", "*", False),
    ("dood.to", "", False),
    ("", "*dood*", False),
    (None, "*dood*", False),
]
