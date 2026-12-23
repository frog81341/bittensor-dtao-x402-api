"""Read-only Bittensor Finney diagnostics reader (P11 / reusable by P13).

Only public runtime API / storage reads are performed. No keys, no extrinsics.
If the live Finney RPC is unreachable, falls back to the newest cached snapshot.
"""
from __future__ import annotations

import json
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

FINNEY = "wss://entrypoint-finney.opentensor.ai:443"
U64F64_ONE = 2 ** 64
RAO = 1e9
SNAPSHOT_DIR = Path(__file__).resolve().parent / "snapshots"


def _val(x: Any) -> Any:
    return x.value if hasattr(x, "value") else x


def _name(x: Any) -> str:
    if isinstance(x, (list, tuple)) and all(isinstance(i, int) for i in x):
        try:
            return bytes(x).decode("utf-8", "replace").strip("\x00")
        except Exception:
            return ""
    return str(x or "")


def _fixed(x: Any) -> Optional[float]:
    """Decode U64F64-like values ({'bits': n} or int) to float."""
    if x is None:
        return None
    if isinstance(x, dict) and "bits" in x:
        x = x["bits"]
    try:
        return int(x) / U64F64_ONE
    except Exception:
        return None


class FinneyReader:
    def __init__(self, url: str = FINNEY, timeout_s: float = 30.0):
        self.url = url
        self.timeout_s = timeout_s
        self._sub = None

    def _connect(self):
        if self._sub is None:
            from async_substrate_interface import SubstrateInterface
            self._sub = SubstrateInterface(url=self.url)
        return self._sub

    def close(self) -> None:
        try:
            if self._sub is not None:
                self._sub.close()
        except Exception:
            pass
        self._sub = None

    # ------------------------------------------------------------- primitives
    def head(self):
        sub = self._connect()
        h = sub.get_block_hash(None)
        return h, sub.get_block_number(h)

    def rc(self, api: str, method: str, params: Optional[dict] = None, block_hash: Optional[str] = None):
        return _val(self._connect().runtime_call(api, method, params or {}, block_hash=block_hash))

    def tao_usd(self, block_hash: str) -> Optional[float]:
        try:
            v = _val(self._connect().query("SubtensorModule", "TaoUsdPrice", block_hash=block_hash))
            return float(v["accepted"]) / RAO
        except Exception:
            return None

    # ------------------------------------------------------------- snapshots
    def network_snapshot(self) -> Dict[str, Any]:
        """All subnets: pools, prices, emission gates, TAO/USD. One consistent block."""
        h, block = self.head()
        dyn = self.rc("SubnetInfoRuntimeApi", "get_all_dynamic_info", block_hash=h) or []
        gates = self.rc("SubnetInfoRuntimeApi", "get_all_emission_gate_info", block_hash=h) or []
        gate_by = {int(g["netuid"]): g for g in gates if isinstance(g, dict) and "netuid" in g}
        subnets = []
        for d in dyn:
            if not isinstance(d, dict):
                continue
            n = int(d["netuid"])
            tao_in = float(d.get("tao_in") or 0) / RAO
            alpha_in = float(d.get("alpha_in") or 0) / RAO
            g = gate_by.get(n, {})
            ident = d.get("subnet_identity") or {}
            subnets.append({
                "netuid": n,
                "name": (ident.get("subnet_name") if isinstance(ident, dict) else None) or _name(d.get("subnet_name")),
                "tao_in_pool": round(tao_in, 6),
                "alpha_in_pool": round(alpha_in, 6),
                "alpha_price_tao": round(tao_in / alpha_in, 9) if alpha_in else None,
                "price_gate_mult": _fixed(g.get("price_gate_mult")),
                "flow_gate_mult": _fixed(g.get("flow_gate_mult")),
                "flow_rank": g.get("flow_rank"),
                "tao_in_emission_per_block": float(d.get("tao_in_emission") or 0) / RAO,
            })
        return {"source": "live_finney", "endpoint": self.url, "block": block,
                "captured_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "tao_usd": self.tao_usd(h), "subnets": subnets}

    def root_validators(self, block_hash: str) -> List[Dict[str, Any]]:
        mg = self.rc("SubnetInfoRuntimeApi", "get_metagraph", {"netuid": 0}, block_hash=block_hash)
        out = []
        for uid, hk in enumerate(mg.get("hotkeys") or []):
            ident = (mg.get("identities") or [None] * (uid + 1))[uid] if uid < len(mg.get("identities") or []) else None
            out.append({"uid": uid, "hotkey": hk, "name": (ident or {}).get("name") if isinstance(ident, dict) else None})
        return out

    def betabasket(self, uid: int) -> Dict[str, Any]:
        h, block = self.head()
        roots = self.root_validators(h)
        if uid < 0 or uid >= len(roots):
            raise KeyError(f"root uid {uid} not found (root has {len(roots)} uids)")
        hk = roots[uid]["hotkey"]
        summary = self.rc("BetaBasketRuntimeApi", "get_validator_basket_summary", {"hotkey": hk}, block_hash=h)
        status = self.rc("BetaBasketRuntimeApi", "get_basket_trading_status", {"hotkey": hk}, block_hash=h)
        if not isinstance(summary, dict):
            raise LookupError(f"no BetaBasket summary for root uid {uid}")
        dyn = self.rc("SubnetInfoRuntimeApi", "get_all_dynamic_info", block_hash=h) or []
        names = {}
        for d in dyn:
            if isinstance(d, dict):
                ident = d.get("subnet_identity") or {}
                names[int(d["netuid"])] = (ident.get("subnet_name") if isinstance(ident, dict) else None) or _name(d.get("subnet_name"))
        tao_usd = self.tao_usd(h)
        spot = float(summary.get("spot_nav_tao") or 0) / RAO
        nav = float(summary.get("nav_tao") or 0) / RAO
        haircut = max(spot - nav, 0.0)
        leaks = []
        for hd in summary.get("holdings") or []:
            s = float(hd.get("spot_tao") or 0) / RAO
            r = float(hd.get("realizable_tao") or 0) / RAO
            leak = s - r
            if leak <= 0:
                continue
            n = int(hd["netuid"])
            leaks.append({"netuid": n, "subnet_name": names.get(n, ""), "spot_tao": round(s, 6),
                          "realizable_tao": round(r, 6), "leakage_tao": round(leak, 6),
                          "leakage_pct_of_position": round(100 * leak / s, 4) if s else None})
        leaks.sort(key=lambda x: x["leakage_tao"], reverse=True)
        st = status if isinstance(status, dict) else {}
        budget = float(st.get("budget_tao") or 0) / RAO if st else None
        avail = float(st.get("tao_available") or 0) / RAO if st else None
        used_pct = round(100 * (budget - avail) / budget, 4) if budget else (0.0 if budget == 0 else None)
        return {
            "source": "live_finney", "block": block,
            "captured_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "root_uid": uid, "validator_name": roots[uid]["name"], "hotkey": hk,
            "tao_usd": tao_usd,
            "betabasket": {
                "spot_nav_tao": round(spot, 6), "realizable_nav_tao": round(nav, 6),
                "haircut_tao": round(haircut, 6),
                "haircut_usd": round(haircut * tao_usd, 2) if tao_usd else None,
                "haircut_pct": round(100 * haircut / spot, 4) if spot else None,
                "shares": summary.get("shares"),
                "holdings_count": len(summary.get("holdings") or []),
            },
            "daily_rebalance_budget": {
                "enabled": st.get("enabled"), "frozen": st.get("frozen"),
                "refill_blocks": st.get("refill_blocks"),
                "budget_tao": round(budget, 6) if budget is not None else None,
                "tao_available": round(avail, 6) if avail is not None else None,
                "budget_used_pct": used_pct,
                "budget_unused_tao": round(avail, 6) if avail is not None else None,
            },
            "top_leakage_subnets": leaks[:10],
            "notes": [
                "haircut = spot NAV - realizable NAV of the validator's Root Reborn BetaBasket",
                "budget_used_pct = (budget_tao - tao_available) / budget_tao for the current daily refill window",
                "read-only on-chain diagnostics; not investment advice",
            ],
        }

    def emission_gate(self, netuid: int) -> Dict[str, Any]:
        h, block = self.head()
        g = self.rc("SubnetInfoRuntimeApi", "get_emission_gate_info", {"netuid": netuid}, block_hash=h)
        mg = self.rc("SubnetInfoRuntimeApi", "get_metagraph", {"netuid": netuid}, block_hash=h)
        if not isinstance(mg, dict) or not mg.get("hotkeys"):
            raise KeyError(f"subnet {netuid} not found")
        tao_usd = self.tao_usd(h)
        permits = mg.get("validator_permit") or []
        incentives = mg.get("incentives") or []
        emission = mg.get("emission") or []
        dividends = mg.get("dividends") or []
        n = len(mg["hotkeys"])
        miners = [i for i in range(n) if not (permits[i] if i < len(permits) else False)]
        zero_inc = [i for i in miners if (incentives[i] if i < len(incentives) else 0) == 0]
        zero_em = [i for i in miners if (emission[i] if i < len(emission) else 0) == 0]
        total_inc = sum(incentives) or 0
        total_em = sum(emission) or 0
        top1_inc = (max(incentives) / total_inc * 100) if total_inc else None
        top1_em = (max(emission) / total_em * 100) if total_em else None
        top1_uid = incentives.index(max(incentives)) if total_inc else (emission.index(max(emission)) if total_em else None)
        active_vals = sum(1 for i in range(n) if (permits[i] if i < len(permits) else False)
                          and (dividends[i] if i < len(dividends) else 0) > 0)
        tao_in = float(mg.get("tao_in") or 0) / RAO
        alpha_in = float(mg.get("alpha_in") or 0) / RAO
        pgm = _fixed(g.get("price_gate_mult")) if isinstance(g, dict) else None
        fgm = _fixed(g.get("flow_gate_mult")) if isinstance(g, dict) else None
        ident = mg.get("identity") or {}
        daily_tao_in = float(mg.get("tao_in_emission") or 0) / RAO * 7200
        return {
            "source": "live_finney", "block": block,
            "captured_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "netuid": netuid,
            "subnet_name": (ident.get("subnet_name") if isinstance(ident, dict) else None) or _name(mg.get("name")),
            "tao_usd": tao_usd,
            "pool": {"tao_in_pool": round(tao_in, 6), "alpha_in_pool": round(alpha_in, 6),
                     "tao_in_pool_usd": round(tao_in * tao_usd, 2) if tao_usd else None,
                     "alpha_price_tao": round(tao_in / alpha_in, 9) if alpha_in else None},
            "emission_gate": {
                "price_gate_mult": round(pgm, 6) if pgm is not None else None,
                "price_gate_reduction_pct": round(100 * (1 - pgm), 4) if pgm is not None else None,
                "flow_gate_mult": round(fgm, 6) if fgm is not None else None,
                "flow_rank": g.get("flow_rank") if isinstance(g, dict) else None,
            },
            "miners": {
                "n_uids": n, "miner_uids": len(miners),
                "zero_incentive_miners": len(zero_inc),
                "zero_incentive_miner_pct": round(100 * len(zero_inc) / len(miners), 2) if miners else None,
                "zero_emission_miners": len(zero_em),
                "zero_emission_miner_pct": round(100 * len(zero_em) / len(miners), 2) if miners else None,
            },
            "concentration": {
                "top1_uid": top1_uid,
                "top1_incentive_share_pct": round(top1_inc, 2) if top1_inc is not None else None,
                "top1_emission_share_pct": round(top1_em, 2) if top1_em is not None else None,
            },
            "validators": {"permitted": sum(1 for p in permits if p), "active_with_dividends": active_vals},
            "daily_tao_in_emission": round(daily_tao_in, 6),
            "notes": [
                "price_gate_mult is decoded from U64F64 (1.0 = no reduction)",
                "zero-reward ratios are computed over non-validator-permit UIDs",
                "read-only on-chain diagnostics; not investment advice",
            ],
        }


# ------------------------------------------------------------------ snapshot cache
def save_snapshot(kind: str, key: str, data: Dict[str, Any], directory: Optional[Path] = None) -> Path:
    directory = directory or SNAPSHOT_DIR
    directory.mkdir(parents=True, exist_ok=True)
    p = directory / f"{kind}_{key}.json"
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2, default=str))
    tmp.replace(p)
    return p


def load_snapshot(kind: str, key: str, directory: Optional[Path] = None) -> Optional[Dict[str, Any]]:
    directory = directory or SNAPSHOT_DIR
    p = directory / f"{kind}_{key}.json"
    if not p.exists():
        return None
    d = json.loads(p.read_text())
    d = dict(d)
    d["source"] = "cached_snapshot"
    d["live_source_was"] = d.get("source") if d.get("source") != "cached_snapshot" else d.get("live_source_was")
    return d


def with_fallback(kind: str, key: str, fn, reader: FinneyReader):
    t0 = time.monotonic()
    try:
        data = fn()
        data["query_ms"] = round((time.monotonic() - t0) * 1000, 1)
        save_snapshot(kind, key, data)
        return data
    except KeyError:
        raise
    except LookupError:
        raise
    except Exception as exc:
        cached = load_snapshot(kind, key)
        if cached is None:
            raise
        cached["fallback_reason"] = type(exc).__name__
        return cached
    finally:
        reader.close()
