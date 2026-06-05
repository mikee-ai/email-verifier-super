import asyncio
import json
import logging
import os
import re
import time
from contextlib import asynccontextmanager
from typing import Any

import httpx
import psycopg
import redis.asyncio as aioredis
from fastapi import FastAPI, HTTPException, Query
from pydantic import BaseModel, EmailStr, Field

REACHER_URL = os.environ["REACHER_URL"].rstrip("/")
AFTERSHIP_URL = os.environ["AFTERSHIP_URL"].rstrip("/")
REDIS_URL = os.environ["REDIS_URL"]
POSTGRES_DSN = os.environ["POSTGRES_DSN"]
CACHE_TTL_VALID = int(os.environ.get("CACHE_TTL_VALID", "604800"))
CACHE_TTL_INVALID = int(os.environ.get("CACHE_TTL_INVALID", "86400"))
ENGINE_TIMEOUT = float(os.environ.get("ENGINE_TIMEOUT", "8"))

logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"))
log = logging.getLogger("aggregator")

SCHEMA = """
CREATE TABLE IF NOT EXISTS verifications (
  id BIGSERIAL PRIMARY KEY,
  email TEXT NOT NULL,
  email_domain TEXT NOT NULL,
  verdict TEXT NOT NULL,
  confidence INT NOT NULL,
  reacher_result JSONB,
  aftership_result JSONB,
  merged JSONB NOT NULL,
  latency_ms INT NOT NULL,
  cache_hit BOOLEAN NOT NULL DEFAULT FALSE,
  created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS verifications_email_idx ON verifications(email);
CREATE INDEX IF NOT EXISTS verifications_domain_idx ON verifications(email_domain);
CREATE INDEX IF NOT EXISTS verifications_created_idx ON verifications(created_at DESC);
"""


@asynccontextmanager
async def lifespan(app: FastAPI):
    app.state.http = httpx.AsyncClient(timeout=ENGINE_TIMEOUT)
    app.state.redis = aioredis.from_url(REDIS_URL, decode_responses=True)
    try:
        with psycopg.connect(POSTGRES_DSN, autocommit=True, connect_timeout=5) as conn:
            conn.execute(SCHEMA)
        log.info("postgres schema ready")
    except Exception as e:
        log.warning("postgres init deferred: %s", e)
    log.info("aggregator ready")
    yield
    await app.state.http.aclose()
    await app.state.redis.aclose()


app = FastAPI(title="Super Email Verifier", version="1.0.0", lifespan=lifespan)


class VerifyResponse(BaseModel):
    email: str
    verdict: str = Field(description="deliverable | risky | low_confidence | invalid")
    confidence: int = Field(ge=0, le=100)
    syntax_valid: bool
    has_mx_records: bool | None
    is_disposable: bool | None
    is_role_account: bool | None
    is_free_provider: bool | None
    is_catch_all: bool | None
    smtp_deliverable: str | None = Field(description="yes | no | unknown")
    typo_suggestion: str | None
    gravatar_url: str | None
    engines_used: list[str]
    latency_ms: int
    cache_hit: bool
    raw: dict[str, Any]


EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}$")


def basic_syntax_ok(email: str) -> bool:
    return bool(EMAIL_RE.match(email))


async def call_reacher(client: httpx.AsyncClient, email: str) -> dict | None:
    try:
        r = await client.post(
            f"{REACHER_URL}/v0/check_email",
            json={"to_email": email},
            timeout=ENGINE_TIMEOUT,
        )
        r.raise_for_status()
        return r.json()
    except Exception as e:
        log.warning("reacher failed for %s: %s", email, e)
        return None


async def call_aftership(client: httpx.AsyncClient, email: str) -> dict | None:
    try:
        r = await client.get(f"{AFTERSHIP_URL}/v1/{email}/verification", timeout=ENGINE_TIMEOUT)
        r.raise_for_status()
        return r.json()
    except Exception as e:
        log.warning("aftership failed for %s: %s", email, e)
        return None


def merge(email: str, reacher: dict | None, aftership: dict | None) -> dict:
    syntax_valid = basic_syntax_ok(email)
    has_mx = None
    is_disposable = None
    is_role = None
    is_free = None
    is_catch_all = None
    smtp_deliverable: str | None = None
    typo = None
    gravatar = None

    if aftership:
        syntax_valid = bool(aftership.get("syntax", {}).get("valid", syntax_valid))
        has_mx = aftership.get("has_mx_records")
        is_disposable = aftership.get("disposable")
        is_role = aftership.get("role_account")
        is_free = aftership.get("free")
        typo = aftership.get("suggestion") or None
        as_grav = aftership.get("gravatar")
        if isinstance(as_grav, dict):
            gravatar = as_grav.get("gravatar_url") or None
        elif isinstance(as_grav, str) and as_grav:
            gravatar = as_grav
        reach = aftership.get("reachable")
        if reach == "yes":
            smtp_deliverable = "yes"
        elif reach == "no":
            smtp_deliverable = "no"
        elif reach == "unknown":
            smtp_deliverable = "unknown"

    if reacher:
        syn = reacher.get("syntax") or {}
        syntax_valid = bool(syn.get("is_valid_syntax", syntax_valid))
        if syn.get("suggestion"):
            typo = syn.get("suggestion")
        mx = reacher.get("mx") or {}
        if mx.get("accepts_mail") is not None:
            has_mx = bool(mx.get("accepts_mail"))
        smtp = reacher.get("smtp") or {}
        if smtp.get("is_catch_all") is not None:
            is_catch_all = bool(smtp.get("is_catch_all"))
        if smtp.get("is_deliverable") is True:
            smtp_deliverable = "yes"
        elif smtp.get("is_disabled") is True:
            smtp_deliverable = "no"
        elif smtp_deliverable is None and smtp.get("can_connect_smtp") is False:
            smtp_deliverable = "unknown"
        misc = reacher.get("misc") or {}
        if misc.get("is_disposable") is not None:
            is_disposable = is_disposable or bool(misc.get("is_disposable"))
        if misc.get("is_role_account") is not None:
            is_role = is_role or bool(misc.get("is_role_account"))
        if misc.get("gravatar_url") and not gravatar:
            gravatar = misc.get("gravatar_url")
        reach = reacher.get("is_reachable")
        if reach == "safe" and smtp_deliverable is None:
            smtp_deliverable = "yes"
        elif reach == "invalid":
            smtp_deliverable = "no"
        elif reach == "unknown" and smtp_deliverable is None:
            smtp_deliverable = "unknown"

    score = 0
    if syntax_valid:
        score += 25
    else:
        return _verdict(email, 0, "invalid", syntax_valid, has_mx, is_disposable,
                        is_role, is_free, is_catch_all, smtp_deliverable, typo, gravatar)
    if has_mx:
        score += 25
    elif has_mx is False:
        score = 0
        return _verdict(email, score, "invalid", syntax_valid, has_mx, is_disposable,
                        is_role, is_free, is_catch_all, smtp_deliverable, typo, gravatar)
    if is_disposable is False:
        score += 15
    elif is_disposable is True:
        score -= 20
    if smtp_deliverable == "yes":
        score += 30
    elif smtp_deliverable == "no":
        score -= 40
    elif smtp_deliverable == "unknown":
        score += 5
    if is_catch_all is True:
        score -= 5
    if is_role is True:
        score -= 5
    score = max(0, min(100, score))

    if score >= 80:
        verdict = "deliverable"
    elif score >= 50:
        verdict = "risky"
    elif score >= 25:
        verdict = "low_confidence"
    else:
        verdict = "invalid"

    return _verdict(email, score, verdict, syntax_valid, has_mx, is_disposable,
                    is_role, is_free, is_catch_all, smtp_deliverable, typo, gravatar)


def _verdict(email, score, verdict, syntax_valid, has_mx, is_disposable, is_role,
             is_free, is_catch_all, smtp_deliverable, typo, gravatar) -> dict:
    return {
        "email": email,
        "verdict": verdict,
        "confidence": score,
        "syntax_valid": syntax_valid,
        "has_mx_records": has_mx,
        "is_disposable": is_disposable,
        "is_role_account": is_role,
        "is_free_provider": is_free,
        "is_catch_all": is_catch_all,
        "smtp_deliverable": smtp_deliverable,
        "typo_suggestion": typo or None,
        "gravatar_url": gravatar,
    }


async def log_to_pg(email: str, verdict: dict, reacher: dict | None,
                    aftership: dict | None, latency_ms: int, cache_hit: bool) -> None:
    try:
        domain = email.split("@", 1)[1].lower() if "@" in email else ""
        with psycopg.connect(POSTGRES_DSN, autocommit=True) as conn:
            conn.execute(
                """INSERT INTO verifications
                   (email, email_domain, verdict, confidence, reacher_result,
                    aftership_result, merged, latency_ms, cache_hit)
                   VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                (
                    email,
                    domain,
                    verdict["verdict"],
                    verdict["confidence"],
                    json.dumps(reacher) if reacher else None,
                    json.dumps(aftership) if aftership else None,
                    json.dumps(verdict),
                    latency_ms,
                    cache_hit,
                ),
            )
    except Exception as e:
        log.warning("pg log failed: %s", e)


async def verify_one(email: str) -> VerifyResponse:
    email = email.strip().lower()
    start = time.perf_counter()
    redis = app.state.redis
    cache_key = f"verify:{email}"
    cached = await redis.get(cache_key)
    if cached:
        data = json.loads(cached)
        data["cache_hit"] = True
        data["latency_ms"] = int((time.perf_counter() - start) * 1000)
        return VerifyResponse(**data)

    if not basic_syntax_ok(email):
        verdict = merge(email, None, None)
        latency = int((time.perf_counter() - start) * 1000)
        resp = VerifyResponse(
            **verdict,
            engines_used=[],
            latency_ms=latency,
            cache_hit=False,
            raw={"reacher": None, "aftership": None},
        )
        await redis.setex(cache_key, CACHE_TTL_INVALID, resp.model_dump_json())
        return resp

    client = app.state.http
    reacher_task = asyncio.create_task(call_reacher(client, email))
    aftership_task = asyncio.create_task(call_aftership(client, email))
    reacher_result, aftership_result = await asyncio.gather(reacher_task, aftership_task)

    engines = []
    if reacher_result:
        engines.append("reacher")
    if aftership_result:
        engines.append("aftership")

    verdict = merge(email, reacher_result, aftership_result)
    latency = int((time.perf_counter() - start) * 1000)
    resp = VerifyResponse(
        **verdict,
        engines_used=engines,
        latency_ms=latency,
        cache_hit=False,
        raw={"reacher": reacher_result, "aftership": aftership_result},
    )

    ttl = CACHE_TTL_VALID if verdict["verdict"] in ("deliverable", "risky") else CACHE_TTL_INVALID
    await redis.setex(cache_key, ttl, resp.model_dump_json())
    await log_to_pg(email, verdict, reacher_result, aftership_result, latency, False)
    return resp


@app.get("/health")
async def health() -> dict:
    return {"status": "ok"}


@app.get("/verify", response_model=VerifyResponse)
async def verify_get(email: str = Query(..., min_length=3, max_length=254)) -> VerifyResponse:
    return await verify_one(email)


class BulkRequest(BaseModel):
    emails: list[str] = Field(min_length=1, max_length=100)


@app.post("/verify/bulk")
async def verify_bulk(req: BulkRequest) -> list[VerifyResponse]:
    results = await asyncio.gather(*(verify_one(e) for e in req.emails))
    return results


@app.get("/stats")
async def stats() -> dict:
    try:
        with psycopg.connect(POSTGRES_DSN, autocommit=True) as conn:
            cur = conn.execute(
                """SELECT verdict, COUNT(*)::int
                   FROM verifications
                   WHERE created_at > now() - interval '24 hours'
                   GROUP BY verdict"""
            )
            by_verdict = {row[0]: row[1] for row in cur.fetchall()}
            cur = conn.execute("SELECT COUNT(*)::int FROM verifications")
            total = cur.fetchone()[0]
            cur = conn.execute(
                "SELECT AVG(latency_ms)::int FROM verifications "
                "WHERE created_at > now() - interval '1 hour'"
            )
            avg_latency = cur.fetchone()[0]
        return {"total_all_time": total, "last_24h_by_verdict": by_verdict,
                "avg_latency_ms_last_1h": avg_latency}
    except Exception as e:
        raise HTTPException(500, str(e))
