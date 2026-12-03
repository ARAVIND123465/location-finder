"""
Stage 0: Website Check
----------------------
Checks each URL before running the location pipeline:
  - Normalizes URL (strip spaces, add https://).
  - Tries https, then http, then www / non-www variants.
  - Follows redirects (cross-domain redirects still count as working).
  - Uses httpx with browser User-Agent, 10s timeout, concurrency 50, max 2 attempts,
    and certifi CA bundle.
  - Classifies each site as:
      working       HTTP 200-399 (not parked/blocked)
      blocked       HTTP 403, 429, or bot-challenge page (alive -> goes to locator)
      parked        loads, but parked / "domain for sale" or almost no text -> skip locator
      website_down  DNS error, connection refused, SSL error on both https & http,
                    timeout on both attempts, or HTTP 5xx -> skip locator
  - Never retries DNS errors.
"""

import asyncio
import re
import socket
import ssl
from dataclasses import dataclass
from typing import Callable, Optional
from urllib.parse import urlparse, urlunparse

import certifi
import httpx
from bs4 import BeautifulSoup

from config import BROWSER_HEADERS, STAGE0_CONCURRENCY

STAGE0_TIMEOUT = 10.0
STAGE0_MAX_ATTEMPTS = 2

PARKED_PHRASES = (
    "domain is for sale",
    "this domain is for sale",
    "buy this domain",
    "domain for sale",
    "this domain is parked",
    "domain parking",
    "parked free",
    "is available for purchase",
    "inquire about this domain",
    "hugedomains.com",
    "sedoparking",
    "godaddy.com/domainsearch",
    "afternic.com",
    "dan.com",
)

BOT_CHALLENGE_PHRASES = (
    "just a moment...",
    "attention required! | cloudflare",
    "cf-browser-verification",
    "verify you are human",
    "checking your browser before accessing",
    "enable javascript and cookies to continue",
    "access denied",
    "px-captcha",
    "bot protection",
)


@dataclass
class WebsiteCheckResult:
    input_url: str
    stage0_status: str      # working | blocked | parked | website_down
    stage0_reason: str      # ok | http_403 | http_429 | bot_challenge | parked_page | empty_content | dns_error | timeout | ssl_error | connection_refused | http_5xx | http_4xx
    final_url: str = ""
    http_code: int = 0
    homepage_html: str = ""

    @property
    def should_locate(self) -> bool:
        return self.stage0_status in ("working", "blocked")


def normalize_url(raw: str) -> Optional[str]:
    if raw is None:
        return None
    s = str(raw).strip()
    if not s or s.lower() == "nan":
        return None
    if "://" not in s:
        s = "https://" + s
    return s


def _build_url_candidates(normalized_url: str) -> list[str]:
    """
    Generate ordered candidates:
      1. https://<host>
      2. http://<host>
      3. https://<toggled-www host>
      4. http://<toggled-www host>
    """
    parsed = urlparse(normalized_url)
    host = parsed.netloc
    path = parsed.path or "/"
    toggled_host = host[4:] if host.lower().startswith("www.") else f"www.{host}"

    raw_list = [
        urlunparse(("https", host, path, parsed.params, parsed.query, "")),
        urlunparse(("http", host, path, parsed.params, parsed.query, "")),
        urlunparse(("https", toggled_host, path, parsed.params, parsed.query, "")),
        urlunparse(("http", toggled_host, path, parsed.params, parsed.query, "")),
    ]
    seen: set[str] = set()
    out: list[str] = []
    for u in raw_list:
        if u not in seen:
            seen.add(u)
            out.append(u)
    return out


def _is_dns_error(exc: Exception) -> bool:
    if isinstance(exc, socket.gaierror):
        return True
    cause = getattr(exc, "__cause__", None)
    if isinstance(cause, socket.gaierror):
        return True
    msg = str(exc).lower()
    return any(
        k in msg
        for k in (
            "nodename nor servname",
            "name or service not known",
            "temporary failure in name resolution",
            "getaddrinfo failed",
            "no address associated with hostname",
        )
    )


def _is_ssl_error(exc: Exception) -> bool:
    if isinstance(exc, ssl.SSLError):
        return True
    cause = getattr(exc, "__cause__", None)
    if isinstance(cause, ssl.SSLError):
        return True
    msg = str(exc).lower()
    return "ssl" in msg or "certificate" in msg or "tls" in msg


def _is_connection_refused(exc: Exception) -> bool:
    msg = str(exc).lower()
    return "connection refused" in msg or "errno 61" in msg or "errno 111" in msg


def _visible_text(html: str) -> str:
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup(["script", "style", "noscript", "svg"]):
        tag.decompose()
    return re.sub(r"\s+", " ", soup.get_text(" ", strip=True)).strip()


def _classify_response(resp: httpx.Response) -> tuple[str, str, str]:
    """
    Classify an HTTP response into (stage0_status, stage0_reason, homepage_html).
    """
    code = resp.status_code
    html = resp.text or ""
    lower = html.lower()

    if code == 403:
        return "blocked", "http_403", html
    if code == 429:
        return "blocked", "http_429", html
    if code >= 500:
        return "website_down", "http_5xx", ""

    if 200 <= code < 400:
        if any(p in lower for p in BOT_CHALLENGE_PHRASES) and len(html) < 25000:
            return "blocked", "bot_challenge", html

        text = _visible_text(html)
        text_lower = text.lower()
        if any(p in text_lower for p in PARKED_PHRASES) or any(p in lower for p in ("sedoparking", "hugedomains.com")):
            return "parked", "parked_page", ""

        # Almost no text AND not a rich JS SPA bundle
        has_app_bundle = ("<script" in lower and len(html) > 5000) or ('id="root"' in lower) or ('id="__next"' in lower)
        if len(text) < 30 and not has_app_bundle:
            return "parked", "empty_content", ""

        return "working", "ok", html

    return "website_down", f"http_{code}", ""


async def check_single_website(
    client: httpx.AsyncClient,
    raw_url: str,
) -> WebsiteCheckResult:
    norm = normalize_url(raw_url)
    if not norm:
        return WebsiteCheckResult(
            input_url=raw_url or "",
            stage0_status="website_down",
            stage0_reason="invalid_url",
        )

    candidates = _build_url_candidates(norm)
    last_reason = "connect_error"
    saw_ssl = False
    saw_timeout = False
    saw_5xx = False
    saw_refused = False
    dns_failed_hosts: set[str] = set()

    for url in candidates:
        host = urlparse(url).netloc.lower()
        if host in dns_failed_hosts:
            continue

        for attempt in range(STAGE0_MAX_ATTEMPTS):
            try:
                resp = await client.get(url, timeout=STAGE0_TIMEOUT)
                status, reason, html = _classify_response(resp)
                if status in ("working", "blocked", "parked"):
                    return WebsiteCheckResult(
                        input_url=norm,
                        stage0_status=status,
                        stage0_reason=reason,
                        final_url=str(resp.url),
                        http_code=resp.status_code,
                        homepage_html=html if status == "working" else "",
                    )
                if reason == "http_5xx":
                    saw_5xx = True
                    last_reason = "http_5xx"
                    if attempt == 0:
                        await asyncio.sleep(0.5)
                        continue
                else:
                    last_reason = reason
                break
            except httpx.TimeoutException:
                saw_timeout = True
                last_reason = "timeout"
                if attempt == 0:
                    await asyncio.sleep(0.5)
                    continue
                break
            except (httpx.ConnectError, httpx.RemoteProtocolError, ssl.SSLError, OSError) as exc:
                if _is_dns_error(exc):
                    dns_failed_hosts.add(host)
                    last_reason = "dns_error"
                    break  # NEVER retry DNS errors
                if _is_ssl_error(exc):
                    saw_ssl = True
                    last_reason = "ssl_error"
                    break  # Move immediately to http:// or www variant
                if _is_connection_refused(exc):
                    saw_refused = True
                    last_reason = "connection_refused"
                else:
                    last_reason = "connect_error"
                if attempt == 0:
                    await asyncio.sleep(0.5)
                    continue
                break
            except Exception:
                last_reason = "connect_error"
                break

    if saw_ssl and not saw_5xx:
        final_reason = "ssl_error"
    elif saw_timeout:
        final_reason = "timeout"
    elif saw_5xx:
        final_reason = "http_5xx"
    elif saw_refused:
        final_reason = "connection_refused"
    else:
        final_reason = last_reason

    return WebsiteCheckResult(
        input_url=norm,
        stage0_status="website_down",
        stage0_reason=final_reason,
    )


async def check_websites_batch(
    urls: list[str],
    concurrency: int = STAGE0_CONCURRENCY,
    on_checked: Optional[Callable[[WebsiteCheckResult], None]] = None,
) -> list[WebsiteCheckResult]:
    """Run Stage 0 website checks concurrently using certifi CA bundle."""
    sem = asyncio.Semaphore(concurrency)
    results: list[Optional[WebsiteCheckResult]] = [None] * len(urls)

    async with httpx.AsyncClient(
        headers=BROWSER_HEADERS,
        follow_redirects=True,
        verify=certifi.where(),
        timeout=httpx.Timeout(STAGE0_TIMEOUT),
    ) as client:
        async def _worker(idx: int, u: str) -> None:
            async with sem:
                try:
                    res = await asyncio.wait_for(check_single_website(client, u), timeout=20.0)
                except asyncio.TimeoutError:
                    res = WebsiteCheckResult(
                        input_url=normalize_url(u) or u,
                        stage0_status="website_down",
                        stage0_reason="timeout",
                    )
                results[idx] = res
                if on_checked is not None:
                    on_checked(res)

        await asyncio.gather(*(_worker(i, u) for i, u in enumerate(urls)))

    return [r for r in results if r is not None]
