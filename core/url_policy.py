"""URL boundaries and scoped cookies shared by extraction and transfer code."""
from copy import copy
from http.cookies import SimpleCookie
from urllib.parse import urlsplit

import requests

from core.exceptions import ExtractionError


def _effective_port(parsed):
    return parsed.port if parsed.port is not None else (443 if parsed.scheme == "https" else 80)


def is_http_url(url, domains=(), *, https_only=False):
    try:
        if (
            not isinstance(url, str)
            or "\\" in url
            or any(c.isspace() or ord(c) < 32 for c in url)
        ):
            return False
        parsed = urlsplit(url)
        if parsed.scheme not in (("https",) if https_only else ("http", "https")):
            return False
        if not parsed.netloc or "\\" in parsed.netloc:
            return False
        if not parsed.hostname or parsed.username is not None or parsed.password is not None:
            return False
        if domains and parsed.port not in (None, 443 if parsed.scheme == "https" else 80):
            return False
        # Access .port even for unrestricted HTTP URLs to reject malformed ports.
        eff_port = _effective_port(parsed)
        host = parsed.hostname.lower()
        if domains and (
            host.endswith(".")
            or not any(host == d or host.endswith("." + d) for d in domains)
        ):
            return False

        # Defend against parser divergence between stdlib urlsplit and requests/urllib3 PreparedRequest.
        prep = requests.Request("GET", url).prepare()
        prep_url = prep.url or ""
        if "\\" in prep_url:
            return False
        prep_parsed = urlsplit(prep_url)
        if (
            prep_parsed.scheme != parsed.scheme
            or not prep_parsed.hostname
            or prep_parsed.username is not None
            or prep_parsed.password is not None
            or _effective_port(prep_parsed) != eff_port
        ):
            return False
        expected_host = host.encode("idna").decode("ascii").lower() if not host.isascii() else host
        if prep_parsed.hostname.lower() != expected_host:
            return False
        return True
    except (ValueError, TypeError, UnicodeError, requests.exceptions.RequestException):
        return False


def require_http_url(url):
    if not is_http_url(url):
        raise ExtractionError("Remote asset must use a valid HTTP(S) URL")
    return url


def scoped_cookies(header, domain):
    """A configured raw header is authorized only for this HTTPS domain."""
    jar = requests.cookies.RequestsCookieJar()
    parsed = SimpleCookie()
    parsed.load(header or "")
    for name, morsel in parsed.items():
        jar.set(name, morsel.value, domain="." + domain, path="/", secure=True)
    return jar


def copy_cookies(source, target):
    for cookie in source or ():
        target.set_cookie(copy(cookie))


def public_headers(headers):
    return {k: v for k, v in (headers or {}).items()
            if k.lower() not in {"cookie", "authorization", "proxy-authorization"}}
