"""P11 automated tests: 402 challenge, demo unlock, schema, live Finney read-only queries, fallback, real HTTP server."""
import base64
import json
import os
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ["P11_PAYMENT_MODE"] = "demo"

import app as appmod  # noqa: E402
import chain_reader as cr  # noqa: E402

client = TestClient(appmod.app)
DEMO = {"X-DEMO-PAYMENT": "demo-local-only"}


def decode_pr(resp):
    return json.loads(base64.b64decode(resp.headers["payment-required"]).decode())


# ------------------------------------------------------------------ free endpoints
def test_health_free():
    r = client.get("/health")
    assert r.status_code == 200
    j = r.json()
    assert j["status"] == "ok" and j["read_only"] is True and j["price_usdc_per_call"] == 0.25


def test_pricing_free():
    r = client.get("/v1/pricing")
    assert r.status_code == 200
    assert r.json()["endpoints"]["/v1/betabasket/{uid}"] == 0.25


# ------------------------------------------------------------------ 402 challenge
@ \
pytest.mark.parametrize("path", ["/v1/betabasket/1", "/v1/emission-gate/81"])
def test_402_challenge_when_unpaid(path):
    r = client.get(path)
    assert r.status_code == 402
    j = r.json()
    assert j["x402Version"] == 1 and j["error"] == "X-PAYMENT header is required"
    acc = j["accepts"][0]
    for k in ("scheme", "network", "maxAmountRequired", "asset", "payTo", "resource", "description",
              "maxTimeoutSeconds"):
        assert k in acc, k
    assert acc["scheme"] == "exact" and acc["network"] == "base"
    assert acc["maxAmountRequired"] == "250000"
    assert acc["asset"] == appmod.BASE_USDC
    assert "payment-required" in r.headers
    v2 = decode_pr(r)
    assert v2["x402Version"] == 2 and v2["accepts"][0]["network"] == "eip155:8453"
    assert v2["accepts"][0]["amount"] == "250000"


def test_wrong_demo_token_rejected():
    r = client.get("/v1/betabasket/1", headers={"X-DEMO-PAYMENT": "wrong"})
    assert r.status_code == 402


def test_real_xpayment_not_accepted_in_demo_mode():
    r = client.get("/v1/emission-gate/81", headers={"X-PAYMENT": base64.b64encode(b"{}").decode()})
    assert r.status_code == 402
    assert "demo mode" in r.json()["error"]


def test_live_mode_without_config_fails_closed(monkeypatch):
    monkeypatch.setenv("P11_PAYMENT_MODE", "live")
    monkeypatch.delenv("P11_PAY_TO", raising=False)
    r = client.get("/v1/betabasket/1", headers=DEMO)
    assert r.status_code == 402


# ------------------------------------------------------------------ paid (demo) live queries
def test_betabasket_uid1_live_schema():
    r = client.get("/v1/betabasket/1", headers=DEMO)
    assert r.status_code == 200, r.text
    j = r.json()
    assert j["source"] in ("live_finney", "cached_snapshot")
    assert j["root_uid"] == 1 and isinstance(j["block"], int)
    bb = j["betabasket"]
    for k in ("spot_nav_tao", "realizable_nav_tao", "haircut_tao", "haircut_pct"):
        assert isinstance(bb[k], (int, float)), k
    assert bb["haircut_tao"] >= 0
    bud = j["daily_rebalance_budget"]
    assert "budget_tao" in bud and "budget_used_pct" in bud
    assert isinstance(j["top_leakage_subnets"], list)
    leaks = [x["leakage_tao"] for x in j["top_leakage_subnets"]]
    assert leaks == sorted(leaks, reverse=True)
    print("\nLIVE betabasket uid1:", j["source"], "block", j["block"], j["validator_name"],
          "haircut_tao", bb["haircut_tao"], "haircut_pct", bb["haircut_pct"],
          "budget_used_pct", bud["budget_used_pct"], "top", j["top_leakage_subnets"][:1])


def test_emission_gate_sn81_live_schema():
    r = client.get("/v1/emission-gate/81", headers=DEMO)
    assert r.status_code == 200, r.text
    j = r.json()
    eg = j["emission_gate"]
    assert j["netuid"] == 81
    assert eg["price_gate_mult"] is None or 0 <= eg["price_gate_mult"] <= 1.0001
    assert 0 <= j["miners"]["zero_incentive_miner_pct"] <= 100
    assert 0 <= j["concentration"]["top1_incentive_share_pct"] <= 100
    print("\nLIVE emission-gate SN81:", j["source"], "block", j["block"], j["subnet_name"], eg,
          "zero_inc_pct", j["miners"]["zero_incentive_miner_pct"], "top1", j["concentration"])


def test_cache_second_call():
    r = client.get("/v1/emission-gate/81", headers=DEMO)
    assert r.status_code == 200 and r.json().get("served_from_cache") is True


def test_invalid_params():
    assert client.get("/v1/betabasket/abc", headers=DEMO).status_code == 422
    assert client.get("/v1/emission-gate/-3", headers=DEMO).status_code in (404, 422)


def test_unknown_root_uid_404():
    r = client.get("/v1/betabasket/4090", headers=DEMO)
    assert r.status_code in (404, 422)


# ------------------------------------------------------------------ snapshot fallback
def test_snapshot_fallback_when_rpc_down(monkeypatch, tmp_path):
    monkeypatch.setattr(cr, "SNAPSHOT_DIR", tmp_path)
    live = cr.FinneyReader()
    data = live.emission_gate(81)
    live.close()
    cr.save_snapshot("emission_gate", "81", data, tmp_path)

    def boom():
        raise ConnectionError("rpc down")
    out = cr.with_fallback("emission_gate", "81", boom, cr.FinneyReader(url="wss://127.0.0.1:1"))
    assert out["source"] == "cached_snapshot" and out["fallback_reason"] == "ConnectionError"
    assert out["netuid"] == 81


def test_live_snapshots_saved():
    assert (ROOT / "snapshots" / "betabasket_1.json").exists()
    assert (ROOT / "snapshots" / "emission_gate_81.json").exists()


# ------------------------------------------------------------------ real uvicorn HTTP server (started & stopped here)
def _free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def _get(url, headers=None):
    req = urllib.request.Request(url, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return r.status, dict(r.headers), json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers), json.loads(e.read())


def test_real_http_server_roundtrip():
    port = _free_port()
    proc = subprocess.Popen([sys.executable, "-m", "uvicorn", "app:app", "--host", "127.0.0.1", "--port", str(port),
                             "--log-level", "warning"], cwd=str(ROOT), stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        for _ in range(60):
            try:
                st, _, j = _get(f"http://127.0.0.1:{port}/health")
                break
            except Exception:
                time.sleep(0.5)
        else:
            pytest.fail("server did not start")
        assert st == 200 and j["status"] == "ok"
        st, hd, j = _get(f"http://127.0.0.1:{port}/v1/betabasket/1")
        assert st == 402 and any(k.lower() == "payment-required" for k in hd)
        st, _, j = _get(f"http://127.0.0.1:{port}/v1/emission-gate/81", DEMO)
        assert st == 200 and j["netuid"] == 81
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
    assert proc.poll() is not None
