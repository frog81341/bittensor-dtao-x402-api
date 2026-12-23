"""P11 — Bittensor dTAO / Root Reborn diagnostics micro-API with x402 (Base USDC) pay-per-call.

Endpoints
  GET /health                    free
  GET /v1/pricing                free (price list + payment requirements)
  GET /v1/betabasket/{uid}       $0.25 USDC / call (x402, Base USDC)
  GET /v1/emission-gate/{netuid} $0.25 USDC / call (x402, Base USDC)

Payment modes (env P11_PAYMENT_MODE):
  demo      (default) verified demo mode: header `X-DEMO-PAYMENT: <P11_DEMO_TOKEN>` unlocks a call.
            Real x402 payments are NOT accepted because no receiving address / facilitator is configured.
  disabled  free access (local development only)
  live      requires P11_PAY_TO (Base address) and P11_FACILITATOR_URL; verifies X-PAYMENT via the
            facilitator's /verify and settles via /settle. Not enabled in this MVP.

Run: uvicorn app:app --host 127.0.0.1 --port 8411
"""
from __future__ import annotations

import base64
import hmac
import json
import os
import threading
import time
import urllib.request
from typing import Any, Dict, Optional

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

import chain_reader as cr

PRICE_USDC = 0.25
PRICE_ATOMIC = str(int(round(PRICE_USDC * 1_000_000)))  # USDC has 6 decimals
BASE_USDC = "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913"
PLACEHOLDER_PAY_TO = "0x0000000000000000000000000000000000000000"
PROVIDER = {"name": "Frog Builds", "contact": "frog3688@proton.me"}
CACHE_TTL_S = float(os.environ.get("P11_CACHE_TTL_S", "60"))

app = FastAPI(title="Frog Builds — Bittensor dTAO / Root Reborn Diagnostics (x402 MVP)", version="0.1.0")

_cache: Dict[str, Any] = {}
_lock = threading.Lock()
_meter: list = []


def mode() -> str:
    return os.environ.get("P11_PAYMENT_MODE", "demo").lower()


def pay_to() -> str:
    return os.environ.get("P11_PAY_TO") or PLACEHOLDER_PAY_TO


def requirements(request: Request, description: str) -> Dict[str, Any]:
    return {
        "scheme": "exact",
        "network": "base",
        "maxAmountRequired": PRICE_ATOMIC,
        "asset": BASE_USDC,
        "payTo": pay_to(),
        "resource": str(request.url),
        "description": description,
        "mimeType": "application/json",
        "outputSchema": None,
        "maxTimeoutSeconds": 60,
        "extra": {"name": "USD Coin", "version": "2"},
    }


def payment_required(request: Request, description: str, error: str) -> JSONResponse:
    req = requirements(request, description)
    body = {"x402Version": 1, "error": error, "accepts": [req],
            "price": {"amount_usdc": PRICE_USDC, "asset": "USDC", "network": "base"},
            "provider": PROVIDER}
    m = mode()
    if m == "demo":
        body["demo_mode"] = {
            "enabled": True,
            "how_to_unlock": "send header X-DEMO-PAYMENT: <demo token> (local verification only, no funds move)",
            "real_payments": "not accepted yet: receiving address and facilitator are not configured",
        }
    v2 = {"x402Version": 2, "error": error,
          "resource": {"url": str(request.url), "description": description, "mimeType": "application/json"},
          "accepts": [{"scheme": "exact", "network": "eip155:8453", "amount": PRICE_ATOMIC, "asset": BASE_USDC,
                      "payTo": pay_to(), "maxTimeoutSeconds": 60, "extra": {"name": "USD Coin", "version": "2"}}]}
    headers = {
        "PAYMENT-REQUIRED": base64.b64encode(json.dumps(v2).encode()).decode(),
        "X-Payment-Required": "x402",
        "Cache-Control": "no-store",
    }
    return JSONResponse(status_code=402, content=body, headers=headers)


def _facilitator(path: str, payload: Dict[str, Any]) -> Dict[str, Any]:
    url = os.environ["P11_FACILITATOR_URL"].rstrip("/") + path
    req = urllib.request.Request(url, data=json.dumps(payload).encode(), headers={"Content-Type": "application/json"},
                                 method="POST")
    with urllib.request.urlopen(req, timeout=20) as resp:
        return json.loads(resp.read().decode())


def check_payment(request: Request, description: str) -> Optional[JSONResponse]:
    """Return None if the request may proceed, else a 402 response."""
    m = mode()
    if m == "disabled":
        return None
    if m == "demo":
        tok = request.headers.get("x-demo-payment")
        expected = os.environ.get("P11_DEMO_TOKEN", "demo-local-only")
        if tok is not None and hmac.compare_digest(tok, expected):
            return None
        if request.headers.get("x-payment") or request.headers.get("payment-signature"):
            return payment_required(request, description,
                                    "demo mode: real x402 payments are not accepted; use X-DEMO-PAYMENT")
        return payment_required(request, description, "X-PAYMENT header is required")
    if m == "live":
        if not os.environ.get("P11_PAY_TO") or not os.environ.get("P11_FACILITATOR_URL"):
            return payment_required(request, description, "payment backend not configured")
        pay = request.headers.get("x-payment")
        if not pay:
            return payment_required(request, description, "X-PAYMENT header is required")
        try:
            payload = json.loads(base64.b64decode(pay).decode())
            reqs = requirements(request, description)
            v = _facilitator("/verify", {"x402Version": 1, "paymentPayload": payload, "paymentRequirements": reqs})
            if not v.get("isValid"):
                return payment_required(request, description, f"invalid payment: {v.get('invalidReason')}")
            s = _facilitator("/settle", {"x402Version": 1, "paymentPayload": payload, "paymentRequirements": reqs})
            if not s.get("success"):
                return payment_required(request, description, "settlement failed")
            request.state.settlement = s
            return None
        except Exception as exc:
            return payment_required(request, description, f"payment verification error: {type(exc).__name__}")
    return payment_required(request, description, "unknown payment mode")


def _cached(key: str, kind: str, skey: str, fn):
    now = time.monotonic()
    with _lock:
        hit = _cache.get(key)
        if hit and now - hit[0] < CACHE_TTL_S:
            d = dict(hit[1])
            d["served_from_cache"] = True
            return d
    reader = cr.FinneyReader()
    d = cr.with_fallback(kind, skey, fn_with_reader(fn, reader), reader)
    with _lock:
        _cache[key] = (now, d)
    return d


def fn_with_reader(fn, reader):
    return lambda: fn(reader)


def _meter_log(endpoint: str, status: int) -> None:
    _meter.append({"endpoint": endpoint, "status": status, "mode": mode(), "t": time.time()})


@app.get("/health")
def health() -> Dict[str, Any]:
    return {"status": "ok", "service": "bittensor-dtao-diagnostics-x402-mvp", "payment_mode": mode(),
            "price_usdc_per_call": PRICE_USDC, "read_only": True, "provider": PROVIDER}


@app.get("/v1/pricing")
def pricing() -> Dict[str, Any]:
    return {"currency": "USDC", "network": "base", "protocol": "x402",
            "endpoints": {"/health": 0, "/v1/pricing": 0,
                          "/v1/betabasket/{uid}": PRICE_USDC, "/v1/emission-gate/{netuid}": PRICE_USDC},
            "prepaid_packs": [{"calls": 100, "price_usdc": 20}, {"calls": 1000, "price_usdc": 150}],
            "provider": PROVIDER}


def _int_param(v: str, lo: int, hi: int) -> Optional[int]:
    try:
        i = int(v)
    except ValueError:
        return None
    return i if lo <= i <= hi else None


@app.get("/v1/betabasket/{uid}")
def betabasket(uid: str, request: Request):
    desc = "Root Reborn BetaBasket haircut, daily budget usage and top leakage subnets for a root validator UID"
    denied = check_payment(request, desc)
    if denied is not None:
        _meter_log("betabasket", 402)
        return denied
    i = _int_param(uid, 0, 4096)
    if i is None:
        return JSONResponse(status_code=422, content={"error": "uid must be an integer between 0 and 4096"})
    try:
        data = _cached(f"bb:{i}", "betabasket", str(i), lambda r: r.betabasket(i))
    except (KeyError, LookupError) as exc:
        return JSONResponse(status_code=404, content={"error": str(exc).strip("'")})
    except Exception as exc:
        return JSONResponse(status_code=503, content={"error": "finney unavailable and no cached snapshot",
                                                      "detail": type(exc).__name__})
    _meter_log("betabasket", 200)
    resp = JSONResponse(content=data)
    if getattr(request.state, "settlement", None):
        resp.headers["X-PAYMENT-RESPONSE"] = base64.b64encode(json.dumps(request.state.settlement).encode()).decode()
    return resp


@app.get("/v1/emission-gate/{netuid}")
def emission_gate(netuid: str, request: Request):
    desc = "EmissionGate price_gate_mult, zero-reward miner ratio and Top-1 concentration for a subnet"
    denied = check_payment(request, desc)
    if denied is not None:
        _meter_log("emission-gate", 402)
        return denied
    i = _int_param(netuid, 0, 65535)
    if i is None:
        return JSONResponse(status_code=422, content={"error": "netuid must be an integer between 0 and 65535"})
    try:
        data = _cached(f"eg:{i}", "emission_gate", str(i), lambda r: r.emission_gate(i))
    except (KeyError, LookupError) as exc:
        return JSONResponse(status_code=404, content={"error": str(exc).strip("'")})
    except Exception as exc:
        return JSONResponse(status_code=503, content={"error": "finney unavailable and no cached snapshot",
                                                      "detail": type(exc).__name__})
    _meter_log("emission-gate", 200)
    return JSONResponse(content=data)
