# super-verifier

Self-hosted email verifier on spark. Combines two best-in-class OSS engines behind a single API.

## Engines

| Engine | Strength | License | Image |
|--------|----------|---------|-------|
| [Reacher](https://github.com/reacherhq/check-if-email-exists) | SMTP catch-all, gravatar, Yahoo/Hotmail heuristics | AGPL-3.0 | `reacherhq/backend:v0.11.7` (amd64 via qemu) |
| [AfterShip/email-verifier](https://github.com/AfterShip/email-verifier) | Fast syntax/MX/disposable/role/free + typo suggest | MIT | built from source (arm64 native) |

## Architecture

```
            ┌──────────────────────────────────────┐
client ──►  │  aggregator (FastAPI, :8400)         │
            │   · syntax pre-check                 │
            │   · parallel fan-out                 │
            │   · Redis cache (cold-emailer redis) │
            │   · Postgres audit log               │
            │   · confidence merge → verdict       │
            └──────┬──────────────────┬────────────┘
                   ▼                  ▼
         ┌─────────────────┐  ┌──────────────────┐
         │ reacher :8080   │  │ aftership :8080  │
         │ amd64 (qemu)    │  │ arm64 native     │
         └─────────────────┘  └──────────────────┘
```

## API

`GET /verify?email=foo@bar.com` → `VerifyResponse` JSON

```json
{
  "email": "foo@bar.com",
  "verdict": "deliverable",
  "confidence": 92,
  "syntax_valid": true,
  "has_mx_records": true,
  "is_disposable": false,
  "is_role_account": false,
  "is_free_provider": false,
  "is_catch_all": false,
  "smtp_deliverable": "yes",
  "typo_suggestion": null,
  "gravatar_url": null,
  "engines_used": ["reacher", "aftership"],
  "latency_ms": 1843,
  "cache_hit": false,
  "raw": { "reacher": {...}, "aftership": {...} }
}
```

Verdict thresholds: `deliverable ≥ 80`, `risky 50–79`, `low_confidence 25–49`, `invalid < 25`.

Other endpoints:
- `POST /verify/bulk` body `{"emails": ["a@b.com", ...]}` (max 100)
- `GET /stats` — 24h verdict distribution + avg latency
- `GET /health`

## Verdict examples (live from spark)

```
mikee@mikee.ai              risky      conf=70  mx=true   eng=[aftership]           3002ms
info@stripe.com             risky      conf=65  role=true mx=true                   3001ms
mikee@gmial.com             invalid    conf=0   mx=false  free=true                   89ms
me@outlok.com               invalid    conf=0   typo=outlook.com                     18ms
test@mailinator.com         invalid    conf=0   disposable=true                      18ms
mikeeshattuk@gmail.com      risky      conf=70  free=true mx=true                  3003ms
ceo@stripe.com              risky      conf=65  role=true                          3001ms
foo@notarealdomain.xyz      invalid    conf=0   mx=false                             25ms
bademail                    invalid    conf=0   syntax=false                          0ms
(cache hit on repeat)                                                                  0ms
```

## Caveats

- **Outbound port 25 is blocked on spark's network.** Both engines fall back to syntax/MX/disposable/role/free/typo/gravatar — `smtp_deliverable` reports `unknown` for valid mailboxes, so the max verdict for an unverified deliverable address is `risky` (~70 confidence). Valid-domain emails cost ~3s of latency waiting for Reacher's SMTP timeout; invalid domains (no MX) and syntax failures return in <100ms.
- **To unlock SMTP probing**, route Reacher through a residential SOCKS5 proxy:
  ```yaml
  # in docker-compose.yml under reacher.environment
  RCH__PROXY__HOST: your.socks5.host
  RCH__PROXY__PORT: "1080"
  RCH__PROXY__USERNAME: "user"
  RCH__PROXY__PASSWORD: "pass"
  ```
  And flip `AFTERSHIP_ENABLE_SMTP=true` in `.env` for the AfterShip engine.
- **Datacenter IP reputation.** Even with port 25 open, Gmail/Yahoo/Hotmail block datacenter IPs. Use per-provider SOCKS5 overrides (`RCH__OVERRIDES__PROXIES__GMAIL__*`, etc).
- **No Yahoo/Hotmail B2C headless verification.** Skipped Chromium config to keep latency predictable. Set `RCH__WEBDRIVER_ADDR` to enable.

## Quick latency tuning

If you want faster responses and don't care about Reacher's bonus signals (Yahoo/Hotmail heuristics, alternate disposable list), drop ENGINE_TIMEOUT to 1s. AfterShip alone returns in 30–80ms.

## Operate

```bash
# on spark
cd ~/email-verifier-super
cp .env.example .env  # edit HELLO_NAME and FROM_EMAIL
docker compose up -d --build
docker compose logs -f aggregator
curl 'http://localhost:8400/verify?email=mikee@mikee.ai' | jq
```

## Python client

```python
import httpx
r = httpx.get("http://192.168.0.110:8400/verify", params={"email": addr}, timeout=15)
data = r.json()
if data["verdict"] in ("deliverable", "risky"):
    send_email(addr)
```
