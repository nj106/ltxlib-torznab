#!/usr/bin/env python3
"""ltxlib Torznab indexer adapter.

Wraps ltxlib.dpdns.org (all-LTX library) as a Torznab indexer for Prowlarr.
Search q -> extract movie number -> query ltxlib -> return one item with
rewritten title "<CODE>-LTX" so SakuraMedia LTX-mandatory selection hits.

Gate (Cloudflare Turnstile) must be solved in a real browser; this service
delegates to the NAS turnstile-solver via GATE_URL (see DESIGN.md §6 form A)
and reuses the returned cookies. All ltxlib traffic goes through HTTP(S)_PROXY
so gate solving and API calls share the same egress IP.

Env:
  PORT                      listen port (default 9697)
  TORZNAB_API_KEY           if set, require ?apikey= match
  LTX_BASE                  default https://ltxlib.dpdns.org
  LTX_SITEKEY               Turnstile sitekey
  GATE_URL                  solver gate endpoint, e.g. http://10.10.10.50:5077/ltx-gate
  BYPARR_URL                Byparr base, e.g. http://10.10.10.50:8191 (tried before GATE_URL)
  BYPARR_WAIT_S             seconds to let page JS finish verify (default 10)
  GATE_API_KEY              optional bearer for GATE_URL
  LTX_ACCOUNT_COOKIE        account session Cookie header value (name=value; ...);
                            when set, tried first and gate is only a fallback
  LTX_ACCOUNT_UA            optional UA matching the browser that logged in
  HTTP_PROXY/HTTPS_PROXY    egress proxy for ltxlib calls
  DATA_DIR                  cache/cookie dir (default /data)
  LTX_PLACEHOLDER_SIZE_GIB  default 6
  LTX_PLACEHOLDER_SEEDERS   default 10
  LTX_CACHE_TTL_FOUND_S     default 604800 (7d)
  LTX_CACHE_TTL_MISS_S      default 86400 (24h)
  LTX_MIN_INTERVAL_S        default 2
  PUSHOVER_USER/PUSHOVER_TOKEN[/PUSHOVER_DEVICE]: fault alerts (optional)

Health: 3 consecutive upstream failures (gate/solver/network, gate-backoff
excluded) open a 5m circuit; while down, searches answer HTTP 503 so
Prowlarr marks the indexer unavailable and its Pushover health alert
fires (shared by all four indexers). Direct Pushover here is optional;
recovery is announced the same way. True misses stay 200-empty.
"""
import base64, gzip, hashlib, json, os, re, threading, time, urllib.parse
import urllib.request, urllib.error, http.cookiejar
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs
from xml.sax.saxutils import escape

from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

PORT = int(os.environ.get('PORT', '9697'))
API_KEY = os.environ.get('TORZNAB_API_KEY', '')
BASE = os.environ.get('LTX_BASE', 'https://ltxlib.dpdns.org').rstrip('/')
SITEKEY = os.environ.get('LTX_SITEKEY', '0x4AAAAAAGBeK1fYUja428JN')
GATE_URL = os.environ.get('GATE_URL', '')
BYPARR_URL = os.environ.get('BYPARR_URL', '').rstrip('/')
BYPARR_WAIT_S = int(os.environ.get('BYPARR_WAIT_S', '10'))
ACCOUNT_COOKIE = os.environ.get('LTX_ACCOUNT_COOKIE', '').strip()
ACCOUNT_UA = os.environ.get('LTX_ACCOUNT_UA', '').strip()
GATE_API_KEY = os.environ.get('GATE_API_KEY', '')
PROXY = os.environ.get('HTTPS_PROXY') or os.environ.get('HTTP_PROXY') or ''
DATA_DIR = os.environ.get('DATA_DIR', '/data')
PLACEHOLDER_SIZE = int(float(os.environ.get('LTX_PLACEHOLDER_SIZE_GIB', '6')) * 1024**3)
PLACEHOLDER_SEEDERS = int(os.environ.get('LTX_PLACEHOLDER_SEEDERS', '10'))
TTL_FOUND = int(os.environ.get('LTX_CACHE_TTL_FOUND_S', '604800'))
TTL_MISS = int(os.environ.get('LTX_CACHE_TTL_MISS_S', '86400'))
MIN_INTERVAL = float(os.environ.get('LTX_MIN_INTERVAL_S', '2'))

def log(*a):
    print(time.strftime('%Y-%m-%d %H:%M:%S'), *a, flush=True)

ALERT_REPEAT = int(os.environ.get('ALERT_REPEAT_S', str(6 * 3600)))
_health = {'down': False, 'last_alert': 0.0, 'last_error': ''}
_health_lock = threading.Lock()

def pushover(title, message):
    user = os.environ.get('PUSHOVER_USER', '').strip()
    token = os.environ.get('PUSHOVER_TOKEN', '').strip()
    if not user or not token:
        log('pushover not configured, alert skipped:', title)
        return False
    fields = {'token': token, 'user': user, 'title': title, 'message': message}
    device = os.environ.get('PUSHOVER_DEVICE', '').strip()
    if device:
        fields['device'] = device
    def send():
        try:
            req = urllib.request.Request(
                'https://api.pushover.net/1/messages.json',
                data=urllib.parse.urlencode(fields).encode(),
                headers={'User-Agent': 'ltxlib-torznab'})
            with urllib.request.build_opener(
                    urllib.request.ProxyHandler()).open(req, timeout=20) as r:
                log('pushover sent', title, r.status)
        except Exception as e:  # never log fields: they carry credentials
            log('pushover send failed', title, type(e).__name__)
    threading.Thread(target=send, daemon=True).start()
    return True

def record_down(err):
    now = time.time(); alert = None
    with _health_lock:
        _health['last_error'] = f"{type(err).__name__}: {err}"[:200]
        if not _health['down'] or now - _health['last_alert'] >= ALERT_REPEAT:
            _health['last_alert'] = now
            alert = (f"连续上游查询失败（{_health['last_error']}），疑似过门求解器"
                     "或 ltxlib 上游故障。已熔断停查 5 分钟，恢复后自动通知。")
        _health['down'] = True
    if alert:
        log('upstream fault:', alert)
        pushover('ltxlib 索引器故障', alert)

def record_up():
    with _health_lock:
        was_down = _health['down']
        _health.update(down=False, last_error='')
    if was_down:
        log('upstream recovered')
        pushover('ltxlib 索引器已恢复', '上游查询恢复正常，熔断已解除。')

def b64u(b): return base64.urlsafe_b64encode(b).rstrip(b'=').decode()
def ub64(s): return base64.urlsafe_b64decode(s + '=' * (-len(s) % 4))

# ---------- cache ----------
class Cache:
    def __init__(self, path):
        self.path = path
        self.lock = threading.Lock()
        self.data = {}
        try:
            with open(path) as f:
                self.data = json.load(f)
        except Exception:
            pass
    def get(self, code):
        with self.lock:
            e = self.data.get(code)
            if not e:
                return None
            ttl = TTL_FOUND if e.get('found') else TTL_MISS
            if time.time() - e.get('ts', 0) > ttl:
                return None
            return e
    def put(self, code, entry):
        entry = dict(entry, ts=time.time())
        with self.lock:
            self.data[code] = entry
            try:
                os.makedirs(os.path.dirname(self.path), exist_ok=True)
                tmp = self.path + '.tmp'
                with open(tmp, 'w') as f:
                    json.dump(self.data, f)
                os.replace(tmp, self.path)
            except Exception as e:
                log('cache save err', type(e).__name__)
        return entry
    def found_items(self, limit=20):
        with self.lock:
            items = [(c, e) for c, e in self.data.items()
                     if e.get('found') and e.get('link')]
        items.sort(key=lambda kv: kv[1].get('ts', 0), reverse=True)
        return items[:limit]

cache = Cache(os.path.join(DATA_DIR, 'cache.json'))

# ---------- ltxlib client ----------
class GateError(Exception):
    pass

def parse_cookie_header(raw):
    out = []
    for part in raw.split(';'):
        part = part.strip()
        if '=' not in part:
            continue
        name, value = part.split('=', 1)
        name, value = name.strip(), value.strip()
        if name:
            out.append({'name': name, 'value': value,
                        'domain': urlparse(BASE).hostname, 'path': '/'})
    return out

class LtxClient:
    """Encrypted-session client; gate cookies delegated to solver."""
    def __init__(self):
        self.lock = threading.Lock()
        self.cookies = []
        self.ua = 'Mozilla/5.0'
        self.cookie_expires = 0
        self.sid = None
        self.aes = None
        self.last_call = 0.0
        self.gate_backoff_until = 0.0
        self.circuit_until = 0.0
        self.fail_streak = 0
        self._op = None
        self.account_mode = bool(ACCOUNT_COOKIE)
        self._load_cookies()
        if self.account_mode:
            self.cookies = parse_cookie_header(ACCOUNT_COOKIE)
            if ACCOUNT_UA:
                self.ua = ACCOUNT_UA
            # Account session expiry is unknown; trust it until the server
            # rejects it (403 verify), then fall back to gate.
            self.cookie_expires = time.time() + 365 * 86400
            log('account cookie mode, cookies', len(self.cookies))

    def _cookie_path(self):
        return os.path.join(DATA_DIR, 'gate-cookies.json')

    def _load_cookies(self):
        try:
            with open(self._cookie_path()) as f:
                d = json.load(f)
            self.cookies = d.get('cookies', [])
            self.ua = d.get('user_agent') or self.ua
            self.cookie_expires = d.get('expires_at', 0)
        except Exception:
            pass

    def _save_cookies(self):
        try:
            os.makedirs(DATA_DIR, exist_ok=True)
            p = self._cookie_path()
            with open(p, 'w') as f:
                json.dump({'cookies': self.cookies, 'user_agent': self.ua,
                           'expires_at': self.cookie_expires}, f)
            os.chmod(p, 0o600)
        except Exception as e:
            log('cookie save err', type(e).__name__)

    def _opener(self):
        # Must reuse one opener/CookieJar: the crypto-session response sets
        # cookies that the query request has to carry, else server replies
        # 428 cryptoSession (verified 2026-12-13).
        if self._op is not None:
            return self._op
        cj = http.cookiejar.CookieJar()
        for c in self.cookies:
            cj.set_cookie(http.cookiejar.Cookie(
                0, c['name'], c['value'], None, False,
                c.get('domain') or urlparse(BASE).hostname, True, False,
                c.get('path') or '/', True, False, None, False, None, None, {}))
        handlers = [urllib.request.ProxyHandler(
            {'https': PROXY, 'http': PROXY} if PROXY else {}),
            urllib.request.HTTPCookieProcessor(cj)]
        self._op = urllib.request.build_opener(*handlers)
        return self._op

    def _byparr_gate(self):
        """Open ltxlib via Byparr (page-type solver); reuse returned cookies.

        The homepage JS runs Turnstile + POST /api/verify itself; if that
        completed, returned cookies include ltx_pass. If not, raise with
        cookie names only (never values) so caller can fall back loudly.
        """
        body = json.dumps({'cmd': 'request.get', 'url': BASE + '/',
                           'maxTimeout': 120000,
                           'waitInSeconds': BYPARR_WAIT_S}).encode()
        req = urllib.request.Request(BYPARR_URL + '/v1', data=body,
                                     headers={'Content-Type': 'application/json'})
        with urllib.request.urlopen(req, timeout=150) as r:
            d = json.load(r)
        sol = d.get('solution') or {}
        cookies = sol.get('cookies') or []
        names = sorted(c.get('name', '?') for c in cookies)
        log('byparr status', d.get('status'), 'http', sol.get('status'),
            'cookie names', names)
        if not any(c.get('name') == 'ltx_pass' for c in cookies):
            raise GateError('byparr returned no ltx_pass, cookies=' + ','.join(names))
        self.cookies = [{'name': c['name'], 'value': c['value'],
                         'domain': (c.get('domain') or urlparse(BASE).hostname).lstrip('.'),
                         'path': c.get('path') or '/'} for c in cookies]
        self.ua = sol.get('userAgent') or self.ua
        exp = [c.get('expiry') or c.get('expires') for c in cookies
               if c.get('name') == 'ltx_pass']
        self.cookie_expires = exp[0] if exp and exp[0] else time.time() + 3600
        self.sid = None
        self._op = None
        self._save_cookies()
        log('byparr gate ok, cookies', len(cookies))

    def _gate(self):
        """Pass gate: Byparr first, legacy turnstile-solver as fallback."""
        if BYPARR_URL:
            if time.time() < self.gate_backoff_until:
                raise GateError('gate backoff')
            try:
                return self._byparr_gate()
            except Exception as e:
                log('byparr gate failed:', type(e).__name__, str(e)[:160])
                if not GATE_URL:
                    self.gate_backoff_until = time.time() + 300
                    pushover('ltxlib Byparr 过门失败',
                             'Byparr 未拿到 ltx_pass（%s）。请检查 Stack 238，'
                             '或填 LTX_ACCOUNT_COOKIE 走账号路线。' % str(e)[:120])
                    raise GateError('byparr gate failed: ' + str(e)[:120])
                log('falling back to legacy GATE_URL solver')
        if not GATE_URL:
            raise GateError('GATE_URL not configured')
        if time.time() < self.gate_backoff_until:
            raise GateError('gate backoff')
        body = json.dumps({'base': BASE, 'sitekey': SITEKEY, 'action': 'gate'}).encode()
        headers = {'Content-Type': 'application/json'}
        if GATE_API_KEY:
            headers['Authorization'] = 'Bearer ' + GATE_API_KEY
        d = None
        for attempt in range(2):
            req = urllib.request.Request(GATE_URL, data=body, headers=headers)
            try:
                with urllib.request.urlopen(req, timeout=180) as r:
                    d = json.load(r)
                break
            except Exception as e:
                # Solver occasionally returns no turnstile token; one
                # internal retry absorbs that transient failure.
                log('gate attempt', attempt, 'failed', type(e).__name__)
                if attempt == 1:
                    self.gate_backoff_until = time.time() + 300
                    raise GateError('gate request failed: ' + type(e).__name__)
                time.sleep(5)
        cookies = d.get('cookies') or []
        if not cookies:
            self.gate_backoff_until = time.time() + 300
            raise GateError('gate returned no cookies')
        self.cookies = cookies
        self.ua = d.get('user_agent') or self.ua
        # expires_at: epoch seconds; default assume 1h if absent
        self.cookie_expires = d.get('expires_at') or (time.time() + 3600)
        self.sid = None
        self._op = None
        self._save_cookies()
        log('gate ok, cookies', len(cookies))

    def _ensure_gate(self):
        if self.account_mode and self.cookies:
            return
        if not self.cookies or time.time() > self.cookie_expires - 600:
            self._gate()

    def _new_session(self):
        priv = ec.generate_private_key(ec.SECP256R1())
        pub = priv.public_key().public_bytes(
            serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
        req = urllib.request.Request(
            BASE + '/api/crypto/session',
            data=json.dumps({'v': 1, 'publicKey': b64u(pub)}).encode(),
            headers={'Content-Type': 'application/json', 'User-Agent': self.ua,
                     'Origin': BASE, 'Referer': BASE + '/'})
        try:
            with self._opener().open(req, timeout=30) as r:
                d = json.load(r)
        except urllib.error.HTTPError as e:
            if e.code in (401, 403) and self.account_mode:
                log('account cookie rejected at crypto session', e.code,
                    'falling back to gate; refresh LTX_ACCOUNT_COOKIE')
                pushover('ltxlib 账号会话失效',
                         '账号 cookie 建会话被拒，已回退过门求解器。'
                         '请重新登录 ltxlib 并更新 Portainer Stack 236 的 LTX_ACCOUNT_COOKIE。')
                self.account_mode = False
                self.cookies = []
                self._op = None
                self._gate()
                return self._new_session()
            raise
        self.sid = d['sid']
        sp = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), ub64(d['publicKey']))
        key = HKDF(hashes.SHA256(), 32, ub64(d['salt']),
                   ('ltx-api-response-v1:' + self.sid).encode()).derive(
                       priv.exchange(ec.ECDH(), sp))
        self.aes = AESGCM(key)

    def _call(self, path, body):
        rid = b64u(os.urandom(16))
        req = urllib.request.Request(
            BASE + path, data=json.dumps(body).encode(), method='POST',
            headers={'Content-Type': 'application/json', 'User-Agent': self.ua,
                     'Origin': BASE, 'Referer': BASE + '/',
                     'X-LTX-Session': self.sid, 'X-LTX-Request': rid})
        try:
            with self._opener().open(req, timeout=30) as r:
                status, raw = r.status, r.read()
        except urllib.error.HTTPError as e:
            status, raw = e.code, e.read()
        env = json.loads(raw)
        if 'body' not in env:
            return status, env
        aad = json.dumps(['ltx-api-response-v1', self.sid, rid, 'POST', path,
                          status, env['encoding']], separators=(',', ':')).encode()
        pt = self.aes.decrypt(ub64(env['iv']), ub64(env['body']), aad)
        if env['encoding'] == 'gzip':
            pt = gzip.decompress(pt)
        return status, json.loads(pt)

    def query(self, code):
        """Return cache-entry dict {found, linkType, link, chinese?}."""
        hit = cache.get(code)
        if hit is not None:
            return hit
        with self.lock:
            hit = cache.get(code)
            if hit is not None:
                return hit
            if time.time() < self.circuit_until:
                log('circuit open, skip', code)
                return {'found': False, 'ts': time.time(), 'circuit': True, 'down': True}
            wait = MIN_INTERVAL - (time.time() - self.last_call)
            if wait > 0:
                time.sleep(wait)
            try:
                entry = self._query_remote(code)
                self.fail_streak = 0
                record_up()
            except Exception as e:
                # Gate backoff is already rate-limited by gate_backoff_until;
                # counting it here opened a 30m circuit on top of a transient
                # solver failure and hid in-stock titles (JUL-959, 2026-12-13).
                if 'gate backoff' not in str(e):
                    self.fail_streak += 1
                log('query err', code, type(e).__name__, str(e)[:120])
                down = False
                if self.fail_streak >= 3:
                    self.circuit_until = time.time() + 300
                    self.fail_streak = 0
                    down = True
                    log('circuit open 5m')
                    record_down(e)
                # do not cache failures as miss
                return {'found': False, 'ts': time.time(), 'error': True, 'down': down}
            finally:
                self.last_call = time.time()
            return cache.put(code, entry)

    def _query_remote(self, code):
        for attempt in range(2):
            self._ensure_gate()
            if not self.sid:
                self._new_session()
            st, d = self._call('/api/items/query',
                               {'wantCodes': [code], 'status': 'all',
                                'metadata': True, 'limit': 4})
            if st == 200:
                break
            if st in (401, 403, 428):
                log('gate/session rejected', st, 're-gate')
                if self.account_mode:
                    log('account cookie rejected, falling back to gate; '
                        'refresh LTX_ACCOUNT_COOKIE in Portainer Stack env')
                    pushover('ltxlib 账号会话失效',
                             '账号 cookie 被拒，已回退过门求解器。'
                             '请重新登录 ltxlib 并更新 Portainer Stack 236 的 LTX_ACCOUNT_COOKIE。')
                    self.account_mode = False
                self.cookies = []
                self.sid = None
                self._op = None
                if attempt == 1:
                    raise GateError('rejected after re-gate')
                continue
            raise GateError('query status %s' % st)
        items = d.get('items', []) if isinstance(d, dict) else []
        pick = None
        for it in items:
            c = (it.get('code') or it.get('movieNumber') or it.get('number') or '').upper()
            if c and c != code:
                continue
            if not it.get('link'):
                continue
            # support both magnet and ed2k; prefer magnet when both
            # exist (SakuraMedia candidate submit still rejects ed2k,
            # issue #9), ed2k-only passes through as-is.
            if it.get('linkType') == 'magnet' or it['link'].startswith('magnet:'):
                pick = it
                break
            if pick is None and it['link'].startswith('ed2k://'):
                pick = it
        if not pick:
            return {'found': False}
        entry = {'found': True, 'linkType': pick.get('linkType') or 'magnet',
                 'link': pick['link']}
        # chinese-subtitle marker only if metadata clearly says so; never guess
        meta = json.dumps(pick, ensure_ascii=False)
        if re.search(r'中字|中文|chinese|subtitle.{0,8}zh', meta, re.I):
            entry['chinese'] = True
        return entry

client = LtxClient()

# ---------- torznab ----------
CODE_RE = re.compile(r'(FC2(?:-PPV)?-\d{5,8}|[A-Za-z]{2,10}-?\d{2,6})', re.I)

def extract_code(q):
    if not q:
        return None
    m = CODE_RE.search(q.strip())
    if not m:
        return None
    raw = m.group(1).upper()
    if raw.startswith('FC2'):
        digits = re.sub(r'\D', '', raw[3:])
        return 'FC2-PPV-' + digits
    m2 = re.match(r'^([A-Z]+)-?(\d+)$', raw)
    if not m2:
        return None
    return '%s-%s' % (m2.group(1), m2.group(2))

def caps_xml():
    return ('<?xml version="1.0" encoding="UTF-8"?>\n'
            '<caps><server version="1.0" title="ltxlib"/>'
            '<limits max="100" default="50"/>'
            '<searching><search available="yes" supportedParams="q"/>'
            '<tv-search available="yes" supportedParams="q"/>'
            '<movie-search available="yes" supportedParams="q"/></searching>'
            '<categories><category id="6000" name="XXX">'
            '<subcat id="6010" name="XXX/DVD"/></category></categories></caps>')

def search_xml(code, entry):
    head = ('<?xml version="1.0" encoding="UTF-8"?>\n'
            '<rss version="2.0" xmlns:atom="http://www.w3.org/2005/Atom" '
            'xmlns:torznab="http://torznab.com/schemas/2015/feed">'
            '<channel><title>ltxlib</title>'
            '<link>%s</link><description>ltxlib LTX indexer</description>'
            % escape(BASE))
    tail = '</channel></rss>'
    if code is None and entry is None:
        # Empty-q search (Prowlarr indexer test): return cached hits so
        # the test sees results instead of failing the indexer.
        items = [(c, e) for c, e in cache.found_items()
                 if (e.get('link') or '').startswith(('magnet:', 'ed2k://'))]
        if not items:
            seed = os.environ.get('LTX_TEST_CODE', 'SNOS-494')
            entry = client.query(seed)
            if entry.get('found'):
                items = [(seed, entry)]
        return head + ''.join(item_xml(c, e) for c, e in items) + tail
    if not code or not entry or not entry.get('found'):
        return head + tail
    return head + item_xml(code, entry) + tail

def item_xml(code, entry):
    title = '%s-LTX%s' % (code, '-C' if entry.get('chinese') else '')
    link = entry['link']
    enc_type = 'application/x-bittorrent'
    guid = link if link.startswith('ed2k://') else 'ltxlib:%s' % code
    pub = time.strftime('%a, %d %b %Y %H:%M:%S +0000',
                        time.gmtime(entry.get('ts') or time.time()))
    item = (
        '<item><title>%s</title>'
        '<guid isPermaLink="false">%s</guid>'
        '<link>%s</link>'
        '<comments>%s/movie/%s</comments>'
        '<pubDate>%s</pubDate>'
        '<size>%d</size>'
        '<enclosure url="%s" length="%d" type="%s"/>'
        '<torznab:attr name="category" value="6000"/>'
        '<torznab:attr name="size" value="%d"/>'
        '<torznab:attr name="seeders" value="%d"/>'
        '<torznab:attr name="peers" value="%d"/>'
        '<torznab:attr name="downloadvolumefactor" value="0"/>'
        '<torznab:attr name="uploadvolumefactor" value="1"/>'
        '</item>'
    ) % (escape(title), escape(guid), escape(link), escape(BASE), escape(code),
         pub, PLACEHOLDER_SIZE, escape(link, {'"': '&quot;'}), PLACEHOLDER_SIZE,
         enc_type, PLACEHOLDER_SIZE, PLACEHOLDER_SEEDERS, PLACEHOLDER_SEEDERS)
    return item

class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        log(self.address_string(), fmt % args)

    def _send(self, body, ctype='application/xml; charset=utf-8', status=200):
        b = body.encode() if isinstance(body, str) else body
        self.send_response(status)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def do_GET(self):
        u = urlparse(self.path)
        qs = {k: v[0] for k, v in parse_qs(u.query).items()}
        if u.path == '/healthz':
            return self._send('ok', 'text/plain')
        if API_KEY and qs.get('apikey') != API_KEY:
            return self._send('<?xml version="1.0"?><error code="100" '
                              'description="Invalid API Key"/>', status=401)
        t = (qs.get('t') or '').lower()
        if t == 'caps':
            return self._send(caps_xml())
        if t in ('search', 'tvsearch', 'movie'):
            code = extract_code(qs.get('q', ''))
            if not code:
                if time.time() < client.circuit_until:
                    return self._send('<?xml version="1.0"?><error code="900" '
                                      'description="ltxlib upstream fault (circuit open)"/>',
                                      status=503)
                return self._send(search_xml(None, None))
            entry = client.query(code)
            log('search', code, 'found' if entry.get('found') else 'miss')
            if entry.get('down'):
                return self._send('<?xml version="1.0"?><error code="900" '
                                  'description="ltxlib upstream fault"/>', status=503)
            return self._send(search_xml(code, entry))
        return self._send('<?xml version="1.0"?><error code="202" '
                          'description="No such function"/>', status=400)

if __name__ == '__main__':
    os.makedirs(DATA_DIR, exist_ok=True)
    log('ltxlib-torznab listening on', PORT, 'byparr', bool(BYPARR_URL), 'gate', bool(GATE_URL),
        'proxy', bool(PROXY),
        'pushover', bool(os.environ.get('PUSHOVER_TOKEN')))
    ThreadingHTTPServer(('0.0.0.0', PORT), Handler).serve_forever()
