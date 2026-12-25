# ltxlib-verify

Thin wrapper that passes the ltxlib Cloudflare Turnstile gate in a real
browser (invisible-playwright engine, via the Byparr base image) and
returns the resulting cookies to the ltxlib-torznab adapter.

- `POST /ltx-gate {base, sitekey, action}` -> `{cookies, user_agent, expires_at}`
  (optional `Authorization: Bearer $GATE_API_KEY`; `force: true` bypasses cache)
- `GET /health`

The verify POST runs inside the page context; replaying a token from plain
HTTP is rejected by the site. Cookies are cached in `/data` until shortly
before expiry. LAN only; do not expose publicly.
