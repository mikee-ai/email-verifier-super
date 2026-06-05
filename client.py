"""Drop-in client for super-verifier — usable from coldpitch-sender, listbuildomatic, etc.

Usage:
    from client import verify, verify_bulk, is_safe_to_send
    r = verify("mikee@mikee.ai")
    if is_safe_to_send(r):
        send(...)
"""
from __future__ import annotations

import os
from typing import Any

import httpx

BASE_URL = os.environ.get("VERIFIER_URL", "http://192.168.0.110:8400")
TIMEOUT = float(os.environ.get("VERIFIER_TIMEOUT", "15"))


def verify(email: str) -> dict[str, Any]:
    r = httpx.get(f"{BASE_URL}/verify", params={"email": email}, timeout=TIMEOUT)
    r.raise_for_status()
    return r.json()


def verify_bulk(emails: list[str]) -> list[dict[str, Any]]:
    """Up to 100 emails per call."""
    out: list[dict[str, Any]] = []
    for i in range(0, len(emails), 100):
        batch = emails[i : i + 100]
        r = httpx.post(f"{BASE_URL}/verify/bulk", json={"emails": batch}, timeout=TIMEOUT * 2)
        r.raise_for_status()
        out.extend(r.json())
    return out


def is_safe_to_send(result: dict[str, Any], min_confidence: int = 50,
                    allow_role: bool = False, allow_free: bool = True,
                    allow_disposable: bool = False) -> bool:
    """Opinionated gate for cold-email sending."""
    if result["verdict"] in ("invalid", "low_confidence"):
        return False
    if result["confidence"] < min_confidence:
        return False
    if not allow_role and result.get("is_role_account"):
        return False
    if not allow_free and result.get("is_free_provider"):
        return False
    if not allow_disposable and result.get("is_disposable"):
        return False
    return True


if __name__ == "__main__":
    import json
    import sys

    if len(sys.argv) < 2:
        print("usage: python client.py <email> [more emails...]")
        sys.exit(1)
    if len(sys.argv) == 2:
        print(json.dumps(verify(sys.argv[1]), indent=2))
    else:
        for r in verify_bulk(sys.argv[1:]):
            print(json.dumps(r))
