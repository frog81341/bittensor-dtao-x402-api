# P11 — Bittensor dTAO / Root Reborn Diagnostics Micro-API (x402 USDC pay-per-call MVP)

Provider: **Frog Builds** — **frog3688@proton.me**. Read-only Bittensor Finney data. $0 infrastructure (runs locally).

## Endpoints

| Endpoint | Price | Returns |
|---|---|---|
| `GET /health` | free | service status, payment mode |
| `GET /v1/pricing` | free | price list and prepaid packs |
| `GET /v1/betabasket/{uid}` | $0.25 USDC / call | Root Reborn BetaBasket spot vs realizable NAV, haircut (TAO / USD / %), daily rebalance `budget_tao` and usage %, top leakage subnets |
| `GET /v1/emission-gate/{netuid}` | $0.25 USDC / call | EmissionGate `price_gate_mult` (+ reduction %), flow gate / rank, zero-reward miner ratio, Top-1 concentration, active validators, pool size |

Unpaid calls to paid endpoints return **HTTP 402** with the x402 v1 JSON body (`x402Version`, `error`, `accepts[]` with `scheme=exact`, `network=base`, `maxAmountRequired=250000` = 0.25 USDC, Base USDC asset `0x8335…2913`) and the x402 v2 `PAYMENT-REQUIRED` header (base64, `eip155:8453`).

## Payment modes (`P11_PAYMENT_MODE`)

- `demo` (default): **verified demo mode** — header `X-DEMO-PAYMENT: <P11_DEMO_TOKEN>` unlocks a call for local testing. Real x402 payments are refused because no receiving address / facilitator is configured (`payTo` is the zero-address placeholder).
- `disabled`: free access, local development only.
- `live`: requires `P11_PAY_TO` (a Base USDC receiving address) and `P11_FACILITATOR_URL`; verifies `X-PAYMENT` via facilitator `/verify` and settles via `/settle`. **Not enabled.** The production `payTo` receiving address will be enabled only after the dedicated business wallet is configured; until then every payment requirement carries the placeholder `payTo` = `0x0000000000000000000000000000000000000000`, and real payments are refused. Payment details are provided after scope confirmation.

## Data source & fallback

Live read-only runtime API calls to `wss://entrypoint-finney.opentensor.ai:443` (`BetaBasketRuntimeApi`, `SubnetInfoRuntimeApi`). Successful responses are cached to `snapshots/`; if the RPC is unreachable the newest cached snapshot is served with `"source": "cached_snapshot"`. Results are memoised for 60 s (`P11_CACHE_TTL_S`).

## Run / test

```bash
python -m uvicorn app:app --host 127.0.0.1 --port 8411
curl -i localhost:8411/v1/betabasket/1                               # 402
curl -s localhost:8411/v1/betabasket/1 -H 'X-DEMO-PAYMENT: demo-local-only'
curl -s localhost:8411/v1/emission-gate/81 -H 'X-DEMO-PAYMENT: demo-local-only'
python -m pytest -q -s tests
```

## Public status

Public source release of the MVP. Not yet deployed to a public host; the endpoints above are the API routes of a locally run service (`127.0.0.1:8411`). **No live payments are accepted yet.** The service can cache public Finney chain reads as an RPC fallback.

## Offer

- Pay-per-call: **$0.25 USDC** per diagnostic call (Base, x402)
- Prepaid packs: 100 calls **$20 USDC**, 1,000 calls **$150 USDC** (invoice / prepaid until live x402 settlement is enabled)
- Deeper one-off audits remain available via the P4/P5 diagnostic offers.

Contact: **Frog Builds** — **frog3688@proton.me**. Informational on-chain diagnostics only; not investment advice; no outcome is guaranteed.

## Request access

Open an [API access inquiry](../../issues/new?template=api-access-inquiry.yml) for prepaid packs or hosted access, or email **frog3688@proton.me**. Payment details are provided after scope confirmation.

## License

MIT © 2026 Frog Builds
