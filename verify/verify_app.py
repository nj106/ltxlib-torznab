#!/usr/bin/env python3
"""ltxlib verify thin wrapper.

Implements the gate contract the ltxlib-torznab adapter already speaks:
  POST /ltx-gate {base, sitekey, action}  (optional Bearer GATE_API_KEY)
    -> {cookies: [{name, value, domain, path}], user_agent, expires_at}
  GET /health -> {ok, cached, cookie_names}

Flow (verified 2026-12-13): route-inject a Turnstile widget page at the
site origin, wait for the token in-browser, then fetch POST /api/verify
from the page context (credentials include). Verify must happen in the
browser; a token replayed from plain HTTP is rejected. Cookies are cached
(memory + /data) until shortly before expiry to keep verify calls rare.
Cookie values are never logged.
"""
import asyncio
import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT = int(os.environ.get('PORT', '8192'))
PROXY = os.environ.get('HTTPS_PROXY') or os.environ.get('HTTP_PROXY') or ''
GATE_API_KEY = os.environ.get('GATE_API_KEY', '')
TIMEZONE = os.environ.get('VERIFY_TIMEZONE', 'America/New_York')
LOCALE = os.environ.get('VERIFY_LOCALE', 'en-US')
HEADLESS = os.environ.get('VERIFY_HEADLESS', '1') not in ('0', 'false', 'no')
DATA_DIR = os.environ.get('DATA_DIR', '/data')
TOKEN_WAIT_S = int(os.environ.get('TOKEN_WAIT_S', '90'))

_lock = threading.Lock()
_cache = {'cookies': [], 'user_agent': '', 'expires_at': 0}


def log(*a):
    print('[ltxlib-verify]', *a, flush=True)


def _cache_path():
    return os.path.join(DATA_DIR, 'gate-cache.json')


def _load_cache():
    try:
        with open(_cache_path()) as f:
            d = json.load(f)
        _cache.update(d)
        log('cache loaded, cookies', [c.get('name') for c in _cache['cookies']])
    except Exception:
        pass


def _save_cache():
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        p = _cache_path()
        with open(p, 'w') as f:
            json.dump(_cache, f)
        os.chmod(p, 0o600)
    except Exception as e:
        log('cache save err', type(e).__name__)


def _cache_valid():
    names = [c.get('name') for c in _cache['cookies']]
    return 'ltx_pass' in names and time.time() < _cache['expires_at'] - 600


async def _solve(base, sitekey, action):
    from invisible_playwright.async_api import InvisiblePlaywright

    html = (
        '<!DOCTYPE html><html><head><meta charset="UTF-8">'
        '<script src="https://challenges.cloudflare.com/turnstile/v0/api.js" async></script>'
        '</head><body><div class="cf-turnstile" style="background:white;" '
        f'data-sitekey="{sitekey}" data-action="{action}"></div></body></html>'
    )
    kwargs = {'headless': HEADLESS, 'timezone': TIMEZONE, 'locale': LOCALE}
    if PROXY:
        kwargs['proxy'] = {'server': PROXY}
    async with InvisiblePlaywright(**kwargs) as browser:
        page = await browser.new_page()
        ctx = page.context
        await page.route(base + '/', lambda r: r.fulfill(body=html, content_type='text/html'))
        await page.goto(base + '/', timeout=60000)
        try:
            await page.wait_for_selector("iframe[src*='challenges.cloudflare.com']", timeout=20000)
        except Exception:
            log('turnstile iframe not seen in 20s, continuing to poll token')
        token = ''
        deadline = time.time() + TOKEN_WAIT_S
        clicked = False
        while time.time() < deadline:
            try:
                token = await page.input_value('[name=cf-turnstile-response]', timeout=2000)
            except Exception:
                token = ''
            if token:
                break
            if not clicked and time.time() > deadline - TOKEN_WAIT_S + 15:
                try:
                    await page.locator("//div[@class='cf-turnstile']").click(timeout=2000)
                    clicked = True
                    log('clicked turnstile widget')
                except Exception:
                    pass
            await asyncio.sleep(2)
        log('token len', len(token or ''))
        if not token:
            raise RuntimeError('no turnstile token within %ss' % TOKEN_WAIT_S)
        status, text = await page.evaluate(
            """async (t) => {
                 const r = await fetch('/api/verify', {method: 'POST', credentials: 'include',
                   headers: {'Content-Type': 'application/json'},
                   body: JSON.stringify({token: t})});
                 return [r.status, await r.text()];
               }""", token)
        log('verify status', status, 'body', str(text)[:120])
        if status != 200:
            raise RuntimeError('verify HTTP %s' % status)
        cookies = await ctx.cookies()
        ua = await page.evaluate('() => navigator.userAgent')
        return cookies, ua


def gate(base, sitekey, action, force=False):
    with _lock:
        if not force and _cache_valid():
            log('cache hit, cookies', [c.get('name') for c in _cache['cookies']])
            _save_cache()
            return dict(_cache)
        # The US egress pool rotates IPs between connections; the engine's
        # drift guard aborts before any token exists, so retrying the whole
        # session is cheap and does not burn verify calls.
        last = None
        for attempt in range(5):
            try:
                cookies, ua = asyncio.run(_solve(base, sitekey, action))
                break
            except Exception as e:
                last = e
                log('solve attempt', attempt, 'failed', type(e).__name__, str(e)[:120])
                if 'token' in str(e) or 'verify HTTP' in str(e):
                    raise
        else:
            raise last
        names = [c.get('name') for c in cookies]
        log('solved cookies', names)
        if 'ltx_pass' not in names:
            raise RuntimeError('no ltx_pass in cookies: ' + ','.join(names))
        out = []
        expires = 0
        for c in cookies:
            out.append({'name': c['name'], 'value': c['value'],
                        'domain': c.get('domain', ''), 'path': c.get('path', '/')})
            if c['name'] == 'ltx_pass' and c.get('expires', -1) > 0:
                expires = int(c['expires'])
        _cache.update({'cookies': out, 'user_agent': ua,
                       'expires_at': expires or int(time.time()) + 3600})
        _save_cache()
        return dict(_cache)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def _send(self, obj, status=200):
        body = json.dumps(obj).encode()
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == '/health':
            self._send({'ok': True, 'cached': _cache_valid(),
                        'cookie_names': [c.get('name') for c in _cache['cookies']]})
        else:
            self._send({'error': 'not found'}, 404)

    def do_POST(self):
        if self.path != '/ltx-gate':
            self._send({'error': 'not found'}, 404)
            return
        if GATE_API_KEY and self.headers.get('Authorization') != 'Bearer ' + GATE_API_KEY:
            self._send({'error': 'unauthorized'}, 401)
            return
        try:
            n = int(self.headers.get('Content-Length') or 0)
            req = json.loads(self.rfile.read(n) or b'{}')
        except Exception:
            self._send({'error': 'bad json'}, 400)
            return
        base = (req.get('base') or 'https://ltxlib.dpdns.org').rstrip('/')
        sitekey = req.get('sitekey') or ''
        action = req.get('action') or 'gate'
        if not sitekey:
            self._send({'error': 'sitekey required'}, 400)
            return
        try:
            self._send(gate(base, sitekey, action, force=bool(req.get('force'))))
        except Exception as e:
            log('gate failed', type(e).__name__, str(e)[:200])
            self._send({'error': '%s: %s' % (type(e).__name__, str(e)[:200])}, 502)


if __name__ == '__main__':
    _load_cache()
    log('listening on', PORT, 'proxy', bool(PROXY), 'tz', TIMEZONE,
        'locale', LOCALE, 'headless', HEADLESS)
    ThreadingHTTPServer(('0.0.0.0', PORT), Handler).serve_forever()
