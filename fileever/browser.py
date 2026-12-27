from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urljoin

from . import progress
from . import solvers
from .errors import Challenge, NotFound
from .http import DEFAULT_UA, cookie_header

try:
    from patchright.sync_api import sync_playwright as _sync_playwright
    _BROWSER_LIB = "patchright"
except ImportError:  # pragma: no cover - fallback for local installs
    try:
        from playwright.sync_api import sync_playwright as _sync_playwright
        _BROWSER_LIB = "playwright"
    except ImportError:
        _sync_playwright = None
        _BROWSER_LIB = None


CF_TITLE_MARKERS = (
    "just a moment",
    "attention required",
    "checking your browser",
    "请稍候",
    "请稍后",
    "正在验证",
    "ddos protection",
)
CF_BODY_MARKERS = (
    "just a moment",
    "attention required",
    "checking your browser",
    "enable javascript and cookies to continue",
    "cf-chl",
    "cf_chl_opt",
)


@dataclass
class DirectLink:
    host: str
    file_id: str
    url: str
    headers: dict[str, str] = field(default_factory=dict)
    name: str | None = None
    size: int | None = None
    expires_at: str | None = None
    fingerprint: str | None = None


class BrowserMinter:
    """Patchright-driven browser that only mints direct links.

    The browser never downloads file bytes. It clears the challenge, then reads
    the signed URL from the page or from an in-page fetch. The caller streams the
    file with httpx Range requests.
    """

    def __init__(self, config):
        if _sync_playwright is None:
            raise RuntimeError(
                "patchright/playwright is not installed. Run: pip install patchright"
            )
        self.config = config
        browser_cfg = config.browser
        self.headless = bool(browser_cfg.get("headless", False))
        self.preferred_channel = str(browser_cfg.get("channel") or "chrome")
        self.timeout_ms = int(float(browser_cfg.get("timeout_seconds") or 90) * 1000)
        profile = Path(browser_cfg.get("profile_dir") or ".browser-profile")
        if not profile.is_absolute():
            profile = config.data_dir.parent / profile
        self.profile_dir = profile
        self.profile_dir.mkdir(parents=True, exist_ok=True)
        self._pw = None
        self._ctx = None
        self._channel_used: str | None = None

    def __enter__(self) -> "BrowserMinter":
        self.start()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.stop()

    def start(self) -> None:
        if self._ctx is not None:
            return
        self._pw = _sync_playwright().start()
        last_error: Exception | None = None
        channels = [self.preferred_channel] + [c for c in ("chrome", "msedge") if c != self.preferred_channel]
        for channel in channels:
            try:
                kwargs: dict[str, Any] = {
                    "user_data_dir": str(self.profile_dir),
                    "channel": channel,
                    "headless": self.headless,
                    "args": ["--disable-blink-features=AutomationControlled"],
                }
                if not self.headless:
                    kwargs["no_viewport"] = True
                proxy = self.config.proxy()
                if proxy:
                    kwargs["proxy"] = {"server": proxy}
                self._ctx = self._pw.chromium.launch_persistent_context(**kwargs)
                self._channel_used = channel
                return
            except Exception as exc:  # noqa: BLE001 - try next installed channel
                last_error = exc
        try:
            self._pw.stop()
        except Exception:
            pass
        raise RuntimeError(f"No usable Chrome/Edge channel: {last_error}")

    def stop(self) -> None:
        for closer in (
            lambda: self._ctx.close() if self._ctx else None,
            lambda: self._pw.stop() if self._pw else None,
        ):
            try:
                closer()
            except Exception:
                pass
        self._ctx = None
        self._pw = None

    @property
    def channel(self) -> str:
        return self._channel_used or self.preferred_channel

    def _new_page(self):
        if self._ctx is None:
            self.start()
        assert self._ctx is not None
        page = self._ctx.new_page()
        page.set_default_timeout(min(20000, self.timeout_ms))
        return page

    @staticmethod
    def _absolute(url: str, base: str) -> str:
        return urljoin(base, url)

    @staticmethod
    def _looks_like_cdn(url: str) -> bool:
        return bool(url) and "buzzheavier.com" in url and ("/d/" in url or "download" in url.lower())

    @staticmethod
    def _page_is_cf_challenge(page) -> bool:
        try:
            title = (page.title() or "").lower()
        except Exception:
            return True
        if any(marker in title for marker in CF_TITLE_MARKERS):
            return True
        try:
            content = (page.content() or "")[:12000].lower()
        except Exception:
            content = ""
        return any(marker in content for marker in CF_BODY_MARKERS)

    @staticmethod
    def _click_turnstile(page) -> bool:
        """Best-effort click on an interactive Turnstile checkbox.

        This is browser automation, not token forgery: the widget still performs
        its own verification. Managed challenges usually clear without a click.
        """
        try:
            for frame in page.frames:
                if "challenges.cloudflare.com" not in (frame.url or ""):
                    continue
                for selector in ("input[type=checkbox]", "label", "[id^='turnstile']"):
                    try:
                        locator = frame.locator(selector)
                        if locator.count() > 0:
                            locator.first.click(timeout=1200)
                            return True
                    except Exception:
                        continue
        except Exception:
            pass
        try:
            for selector in (".cf-turnstile", "iframe[src*='challenges.cloudflare.com']"):
                locator = page.locator(selector)
                if locator.count() > 0:
                    locator.first.click(timeout=1200)
                    return True
        except Exception:
            pass
        return False

    def _wait_for(
        self,
        page,
        ready: Callable[[], bool],
        timeout_seconds: float = 60.0,
        click_interval: float = 1.2,
        do_click: bool = True,
    ) -> bool:
        deadline = time.time() + timeout_seconds
        while time.time() < deadline:
            try:
                if ready():
                    return True
            except Exception:
                pass
            if do_click:
                try:
                    self._click_turnstile(page)
                except Exception:
                    pass
            try:
                page.wait_for_timeout(int(click_interval * 1000))
            except Exception:
                time.sleep(click_interval)
        try:
            return ready()
        except Exception:
            return False

    def _wait_cf_clear(self, page, timeout_seconds: float = 45.0) -> bool:
        return self._wait_for(
            page,
            lambda: not self._page_is_cf_challenge(page),
            timeout_seconds=timeout_seconds,
            click_interval=0.8,
        )

    # ------------------------------------------------------------------
    # Turnstile widget handling (per-page tokens: ZeroFS / VikingFile)
    #
    # Community rules that matter: poll the token, do NOT hammer the
    # checkbox (repeated clicks reset the verification loop), click at
    # most once, and wait patiently (widgets can take 30-90 s on
    # datacenter IPs). Optional solver-API injection as fallback.
    # ------------------------------------------------------------------

    def _eval_main_world(self, page, expression: str, arg=None):
        """Evaluate in the page main world (site globals) with a fallback."""
        try:
            return page.evaluate(expression, arg, isolated_context=False)
        except TypeError:
            try:
                return page.evaluate(expression, arg)
            except Exception:
                return None
        except Exception:
            return None

    def _turnstile_token(self, page) -> str:
        """Read the widget token from the site DOM (shared across worlds)."""
        try:
            return page.evaluate(
                "() => { const el = document.querySelector("
                "'input[name=\"cf-turnstile-response\"], textarea[name=\"cf-turnstile-response\"]');"
                " return el ? (el.value || '') : ''; }"
            ) or ""
        except Exception:
            return ""

    def _click_turnstile_checkbox_once(self, page) -> bool:
        """One click on the widget checkbox; patchright reads the closed
        shadow DOM, so get_by_role('checkbox') works inside the CF frame."""
        try:
            for frame in page.frames:
                if "challenges.cloudflare.com" not in (frame.url or ""):
                    continue
                try:
                    loc = frame.get_by_role("checkbox")
                    if loc.count() > 0:
                        loc.first.click(timeout=3000)
                        return True
                except Exception:
                    continue
        except Exception:
            pass
        try:
            for sel in (".cf-turnstile", "iframe[src*='challenges.cloudflare.com']"):
                loc = page.locator(sel)
                if loc.count() > 0:
                    loc.first.click(timeout=3000)
                    return True
        except Exception:
            pass
        return False

    def _wait_turnstile_token(self, page, timeout_seconds: float = 90.0, click_after: float = 5.0) -> str:
        started = time.time()
        clicked = False
        while time.time() - started < timeout_seconds:
            token = self._turnstile_token(page)
            if token:
                return token
            if not clicked and time.time() - started >= click_after:
                clicked = self._click_turnstile_checkbox_once(page)
            try:
                page.wait_for_timeout(1000)
            except Exception:
                time.sleep(1.0)
        return self._turnstile_token(page)

    def _inject_turnstile_token(self, page, token: str) -> None:
        """Insert a solver token and fire the site callback when exposed."""
        self._eval_main_world(
            page,
            """(t) => {
                let ok = false;
                document.querySelectorAll(
                    'input[name="cf-turnstile-response"], textarea[name="cf-turnstile-response"]'
                ).forEach((el) => { el.value = t; ok = true; });
                return ok;
            }""",
            token,
        )
        # ZeroFS/VikingFile wire their callback as a global function.
        self._eval_main_world(
            page,
            """(t) => {
                if (typeof cloudflareCallback === 'function') { cloudflareCallback(t); return true; }
                return false;
            }""",
            token,
        )

    def _solve_turnstile(self, page, timeout_seconds: float = 90.0) -> None:
        """Free path first (token poll + single click), then solver injection."""
        token = self._wait_turnstile_token(page, timeout_seconds=timeout_seconds)
        if token:
            return
        if not solvers.solver_configured():
            return
        html = ""
        try:
            html = page.content() or ""
        except Exception:
            pass
        sitekey = solvers.extract_sitekey(html)
        if not sitekey:
            return
        progress.echo(f"[solver] requesting Turnstile token for {sitekey[:12]}...")
        token = solvers.get_turnstile_token(sitekey, page.url)
        if token:
            self._inject_turnstile_token(page, token)

    def _headers_from_page(self, page) -> dict[str, str]:
        headers = {"Referer": page.url}
        try:
            headers["User-Agent"] = page.evaluate("navigator.userAgent")
        except Exception:
            pass
        try:
            cookies = self._ctx.cookies([page.url]) if self._ctx else []
            cookie = cookie_header(cookies)
            if cookie:
                headers["Cookie"] = cookie
        except Exception:
            pass
        return headers

    # ------------------------------------------------------------------
    # Host-specific minting
    # ------------------------------------------------------------------

    def mint_buzzheavier(self, file_id: str) -> DirectLink:
        fast = _fast_buzzheavier(file_id)
        if fast is not None:
            return fast
        page = self._new_page()
        try:
            response = page.goto(f"https://buzzheavier.com/{file_id}", wait_until="domcontentloaded", timeout=self.timeout_ms)
            if response is not None and response.status in (404, 410):
                raise NotFound(f"Buzzheavier file {file_id} not found", status_code=response.status)
            if not self._wait_cf_clear(page, timeout_seconds=45.0):
                raise Challenge("Buzzheavier Cloudflare challenge did not clear")
            page.wait_for_selector('a[hx-get*="download"]', timeout=15000)
            link = page.locator('a[hx-get*="download"]').first
            hx_get = link.get_attribute("hx-get")
            if not hx_get:
                raise Challenge("Buzzheavier download link not found")
            name = None
            try:
                name = (page.title() or "").strip() or None
            except Exception:
                pass
            size = None
            try:
                text = link.inner_text() or ""
                match = re.search(r"([0-9.]+\s*(?:B|KB|MB|GB|TB))", text, re.IGNORECASE)
                if match:
                    size = _size_to_bytes(match.group(1))
            except Exception:
                pass

            current = self._absolute(hx_get, page.url)
            direct = None
            for _ in range(4):
                result = page.evaluate(
                    """async (u) => {
                        try {
                            const r = await fetch(u, {headers: {'HX-Request': 'true'}});
                            return {status: r.status,
                                    hxRedirect: r.headers.get('hx-redirect'),
                                    location: r.headers.get('location')};
                        } catch (e) {
                            return {status: 0, error: String(e)};
                        }
                    }""",
                    current,
                )
                status = int(result.get("status") or 0)
                if status in (403, 429, 503):
                    raise Challenge(f"Buzzheavier challenge during token step (HTTP {status})")
                candidate = result.get("hxRedirect") or result.get("location")
                if candidate and self._looks_like_cdn(candidate):
                    direct = self._absolute(candidate, page.url)
                    break
                if status in (301, 302, 303, 307, 308) and result.get("location"):
                    current = self._absolute(result["location"], page.url)
                    continue
                break
            if not direct:
                raise Challenge("Buzzheavier did not return a direct CDN URL")
            return DirectLink(
                host="buzzheavier",
                file_id=file_id,
                url=direct,
                headers=self._headers_from_page(page),
                name=name,
                size=size,
                fingerprint=f"browser:{self.channel}",
            )
        finally:
            try:
                page.close()
            except Exception:
                pass

    def mint_zerofs(self, file_id: str) -> DirectLink:
        page = self._new_page()
        try:
            response = page.goto(f"https://zerofs.link/f/{file_id}/", wait_until="domcontentloaded", timeout=self.timeout_ms)
            if response is not None and response.status in (404, 410):
                raise NotFound(f"ZeroFS file {file_id} not found", status_code=response.status)
            self._solve_turnstile(page, timeout_seconds=90.0)
            ready = self._wait_for(
                page,
                lambda: (
                    page.locator("#download-btn").count() > 0
                    and not page.locator("#download-btn").first.is_disabled()
                ),
                timeout_seconds=45.0,
                do_click=False,
            )
            if not ready:
                raise Challenge("ZeroFS Turnstile did not enable the download button")
            with page.expect_response(
                lambda r: r.request.method == "POST" and "/download" in r.url,
                timeout=90000,
            ) as response_info:
                page.locator("#download-btn").first.click(timeout=10000)
            response = response_info.value
            data = response.json()
            direct = data.get("url")
            if not direct:
                raise Challenge(f"ZeroFS download response has no url: {str(data)[:200]}")
            name = None
            size = None
            try:
                name = (page.title() or "").split("|")[0].strip() or None
                text = page.inner_text("body")
                match = re.search(r"([0-9.]+\s*(?:bytes|B|KB|MB|GB|TB))", text, re.IGNORECASE)
                if match:
                    size = _size_to_bytes(match.group(1))
            except Exception:
                pass
            return DirectLink(
                host="zerofs",
                file_id=file_id,
                url=direct,
                headers=self._headers_from_page(page),
                name=name,
                size=size,
                fingerprint=f"browser:{self.channel}",
            )
        finally:
            try:
                page.close()
            except Exception:
                pass

    def _event(self, message: str) -> None:
        """Lifecycle event for CI logs (evidence, not guesses)."""
        progress.echo(f"[vikingfile {time.strftime('%H:%M:%S')}] {message}")

    def _raw_click_checkbox(self, page, box: dict) -> None:
        """One human-like raw click at the checkbox centre.

        Geometry comes from the live element box (never hardcoded). Raw mouse
        input bypasses locator actionability checks that time out on the
        animated widget.
        """
        cx = box["x"] + box["width"] / 2
        cy = box["y"] + box["height"] / 2
        for dx, dy in ((-18, 3), (-8, 1), (-3, 0)):
            page.mouse.move(cx + dx, cy + dy)
            page.wait_for_timeout(120)
        page.mouse.move(cx, cy)
        page.wait_for_timeout(200)
        page.mouse.down()
        page.wait_for_timeout(130)
        page.mouse.up()

    def mint_vikingfile(self, file_id: str) -> DirectLink:
        page = self._new_page()
        try:
            response = page.goto(f"https://vikingfile.com/f/{file_id}", wait_until="domcontentloaded", timeout=self.timeout_ms)
            if response is not None and response.status in (404, 410):
                raise NotFound(f"VikingFile file {file_id} not found", status_code=response.status)
            self._event("page loaded")
            # Early interaction: the widget's interactive window is early and
            # short; a late click lands on a post-auto-verify, locked checkbox
            # (evidence: zero visual response on every late click). Poll for the
            # CF frame and click its checkbox the instant it renders; one click
            # per frame instance; a rebuilt frame gets one more. Token polling
            # continues across rebuilds.
            clicked: set[str] = set()
            token = ""
            deadline = time.time() + 90.0
            while time.time() < deadline and not token:
                for frame in [f for f in page.frames if "challenges.cloudflare.com" in (f.url or "")]:
                    if frame.url in clicked:
                        continue
                    box = None
                    try:
                        box = frame.get_by_role("checkbox").first.bounding_box(timeout=400)
                    except Exception:
                        box = None
                    if box:
                        clicked.add(frame.url)
                        self._raw_click_checkbox(page, box)
                        self._event(f"clicked checkbox (frame {frame.url[:36]})")
                token = self._turnstile_token(page)
                if token:
                    break
                page.wait_for_timeout(250)
            if not token:
                raise Challenge("VikingFile Turnstile did not produce a token")
            self._event("token received")
            ready = self._wait_for(
                page,
                lambda: bool(page.evaluate(
                    """() => {
                        const a = document.querySelector('#download-link');
                        return !!(a && a.href && !a.classList.contains('hidden'));
                    }"""
                )),
                timeout_seconds=45.0,
                do_click=False,
            )
            if not ready:
                raise Challenge("VikingFile Turnstile did not produce a download link")
            href = page.get_attribute("#download-link", "href")
            if not href:
                raise Challenge("VikingFile download link is empty")
            direct = self._absolute(href, page.url)
            name = None
            size = None
            try:
                name = page.inner_text("#filename").strip() or None
            except Exception:
                pass
            try:
                text = page.inner_text("#size").strip()
                size = _size_to_bytes(text)
            except Exception:
                pass
            return DirectLink(
                host="vikingfile",
                file_id=file_id,
                url=direct,
                headers=self._headers_from_page(page),
                name=name,
                size=size,
                fingerprint=f"browser:{self.channel}",
            )
        finally:
            try:
                page.close()
            except Exception:
                pass

    def mint(self, host: str, file_id: str) -> DirectLink:
        last: Challenge | None = None
        for attempt in range(2):
            try:
                return self._mint_once(host, file_id)
            except Challenge as exc:
                last = exc
                if attempt == 0:
                    time.sleep(2.0)
        assert last is not None
        raise last

    def _mint_once(self, host: str, file_id: str) -> DirectLink:
        if host == "buzzheavier":
            return self.mint_buzzheavier(file_id)
        if host == "zerofs":
            return self.mint_zerofs(file_id)
        if host == "vikingfile":
            return self.mint_vikingfile(file_id)
        raise ValueError(f"Unsupported host: {host}")


_FAST_SESSION = None


def _fast_buzzheavier(file_id: str) -> DirectLink | None:
    """Try the curl_cffi fast path before paying for a browser launch."""
    global _FAST_SESSION
    try:
        from curl_cffi import requests as cffi_requests
    except ImportError:
        return None
    try:
        if _FAST_SESSION is None:
            session = cffi_requests.Session(impersonate="chrome")
            session.get("https://buzzheavier.com/", timeout=15)
            _FAST_SESSION = session
        session = _FAST_SESSION
        response = session.get(f"https://buzzheavier.com/{file_id}", timeout=20)
        if response.status_code != 200:
            return None
        html = response.text or ""
        match = re.search(
            r'<a[^>]*hx-get=["\']([^"\']*download[^"\']*)["\'][^>]*>(.*?)</a>',
            html,
            re.DOTALL | re.IGNORECASE,
        )
        if not match:
            return None
        hx_get = match.group(1)
        token_link = urljoin("https://buzzheavier.com/", hx_get)
        hop = session.get(
            token_link,
            headers={
                "HX-Request": "true",
                "Referer": f"https://buzzheavier.com/{file_id}",
            },
            allow_redirects=False,
            timeout=20,
        )
        direct = hop.headers.get("hx-redirect") or hop.headers.get("location")
        if not direct or not BrowserMinter._looks_like_cdn(direct):
            return None
        name = None
        title = re.search(r"<title>([^<]+)</title>", html, re.IGNORECASE)
        if title:
            value = title.group(1).strip()
            if value not in ("Buzzheavier", "Just a moment...", "buzzheavier.com"):
                name = value
        size = None
        size_match = re.search(r"([0-9.]+\s*(?:B|KB|MB|GB|TB))", match.group(2), re.IGNORECASE)
        if size_match:
            size = _size_to_bytes(size_match.group(1))
        return DirectLink(
            host="buzzheavier",
            file_id=file_id,
            url=direct,
            headers={
                "User-Agent": DEFAULT_UA,
                "Referer": f"https://buzzheavier.com/{file_id}",
            },
            name=name,
            size=size,
            fingerprint="curl_cffi:chrome",
        )
    except Exception:
        return None


def _size_to_bytes(text: str) -> int | None:
    match = re.search(r"([0-9.]+)\s*(B|KB|MB|GB|TB)", text.strip(), re.IGNORECASE)
    if not match:
        return None
    value = float(match.group(1))
    unit = match.group(2).upper()
    factor = {"B": 1, "KB": 1024, "MB": 1024 ** 2, "GB": 1024 ** 3, "TB": 1024 ** 4}[unit]
    return int(value * factor)
