"""
Avalanche on-chain reader for select Tesseract positions.

Currently covers:
- IPOR Fusion vaults (ERC-4626) — e.g. Tesseract AVAX Looping (BTC.b underlying).
- Avant Protocol savBTC (ERC-4626 over avBTC, 1:1 BTC-backed).

Each position is read directly via Avalanche RPC and emitted as an Evaluations row in
the BTC group. USD value is computed via the WBTC USD price (BTC.b and avBTC are both
BTC-pegged 1:1 by design).
"""

from __future__ import annotations

import json
import os
import threading
import time
import urllib.request
from typing import Any, Dict, List, Optional, Tuple

# WBTC on Ethereum — used as the BTC USD price reference, since BTC.b and avBTC are both
# 1:1 BTC-pegged. We never call this address on-chain; it's only a pricing key.
WBTC_ETH_ADDRESS = "0x2260fac5e5542a773aa44fbcfedf7c193bc2c599"

# WAVAX on Avalanche — pricing key for native AVAX dust rows. Native AVAX (via
# eth_getBalance) shares its USD price with WAVAX 1:1.
WAVAX_AVAX_ADDRESS = "0xb31f66aa3c1e785363f0875a1b74e27b85fd66c7"

# Below this native-AVAX balance we skip emitting the dust row (gas fumes only).
_AVAX_DUST_MIN = 0.001

# Each entry is a Tesseract-monitored ERC-4626 position on Avalanche. Add new vaults here
# as they come online — the reader is generic across IPOR Fusion / Avant / any 4626.
# `pricing_ref_address` is the Ethereum-side token whose USD price is used to value this
# position. BTC.b and avBTC are both 1:1 BTC-backed, so we use WBTC's USD price as the
# reference — and because that's also the BTC group's anchor, `_to_anchor_units` converts
# the row to exact 1:1 BTC with no drift.
AVAX_POSITIONS: List[Dict[str, Any]] = [
    {
        "address": "0xbCbEd2f9A037DC7E0B2Bda17a0cD0E43E563BCE9",
        "name": "Tesseract AVAX Looping",
        "source": "IPOR Fusion",
        "underlying_symbol": "BTC.b",
        "underlying_decimals": 8,
        "pricing_ref_address": WBTC_ETH_ADDRESS,
        "group": "btc",
    },
    {
        "address": "0x649342c6bff544d82DF1B2bA3C93e0C22cDeBa84",
        "name": "Avant savBTC",
        "source": "Avant",
        "underlying_symbol": "avBTC",
        "underlying_decimals": 18,
        "pricing_ref_address": WBTC_ETH_ADDRESS,
        "group": "btc",
        # Avant charges a 0.05% (5 bps) fee at the avBTC → BTC.b redemption gate. Post-fee
        # value matches what app.avantprotocol.com shows in its Redeem UI (e.g. 3.52757 avBTC
        # → 3.52581 BTC.b). We apply this so the row reflects realistic exit value.
        "redemption_fee_bps": 5,
    },
]

_TTL_S = 120.0
_CACHE_LOCK = threading.Lock()
_CACHE: Dict[Tuple[str, str], Tuple[float, Tuple[int, int, Optional[str]]]] = {}


def _rpc_url() -> str:
    return (os.environ.get("AVALANCHE_RPC_URL") or "https://api.avax.network/ext/bc/C/rpc").rstrip("/")


def _rpc_call(to: str, data: str) -> Optional[str]:
    body = json.dumps({
        "jsonrpc": "2.0", "id": 1, "method": "eth_call",
        "params": [{"to": to, "data": data}, "latest"],
    }).encode()
    req = urllib.request.Request(_rpc_url(), data=body, headers={"content-type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=20) as f:
            return json.loads(f.read()).get("result")
    except Exception:
        return None


def _rpc_get_balance(wallet: str) -> Optional[int]:
    """Native AVAX balance via eth_getBalance. Returns None on RPC failure."""
    body = json.dumps({
        "jsonrpc": "2.0", "id": 1, "method": "eth_getBalance",
        "params": [wallet, "latest"],
    }).encode()
    req = urllib.request.Request(_rpc_url(), data=body, headers={"content-type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=20) as f:
            r = json.loads(f.read()).get("result")
        if not r or not r.startswith("0x"):
            return None
        return int(r, 16)
    except Exception:
        return None


def _hex_int(h: Optional[str]) -> int:
    if not h or not h.startswith("0x"):
        return 0
    return int(h, 16)


def _read_4626_position(wallet: str, vault_addr: str) -> Tuple[int, int, Optional[str]]:
    """Returns (shares_raw, assets_raw, error). assets_raw is convertToAssets(shares)."""
    key = (wallet.lower(), vault_addr.lower())
    now = time.time()
    with _CACHE_LOCK:
        hit = _CACHE.get(key)
        if hit and (now - hit[0]) < _TTL_S:
            return hit[1]

    wallet_arg = wallet[2:].lower().rjust(64, "0")
    bal_raw = _rpc_call(vault_addr, "0x70a08231" + wallet_arg)  # balanceOf
    if bal_raw is None:
        return 0, 0, "AVAX RPC: balanceOf returned no data"
    bal = _hex_int(bal_raw)
    if bal == 0:
        result = (0, 0, None)
    else:
        cta_raw = _rpc_call(vault_addr, "0x07a2d13a" + format(bal, "064x"))  # convertToAssets
        if cta_raw is None:
            result = (bal, 0, "AVAX RPC: convertToAssets returned no data")
        else:
            result = (bal, _hex_int(cta_raw), None)

    with _CACHE_LOCK:
        _CACHE[key] = (now, result)
    return result


def fetch_avalanche_evaluations_rows(
    wallet: str,
) -> Tuple[List[Dict[str, Any]], Optional[str]]:
    """Returns (rows, error). One row per Tesseract-monitored Avalanche position with non-zero balance.

    Each row sets `asset_address` to the position's `pricing_ref_address` (WBTC on Ethereum
    for BTC-pegged underlyings). `_to_anchor_units` then prices the row at the SAME USD value
    the BTC group's anchor uses, so the conversion to BTC cancels to exact 1:1 with no drift
    from price-source mismatch."""
    addr = (wallet or "").strip()
    if not addr or not addr.startswith("0x"):
        return [], "wallet required"

    rows: List[Dict[str, Any]] = []
    errs: List[str] = []
    for p in AVAX_POSITIONS:
        shares, assets, err = _read_4626_position(addr, p["address"])
        if err:
            errs.append(f"{p['name']}: {err}")
            continue
        if shares == 0:
            continue
        fair_amount = assets / (10 ** p["underlying_decimals"])
        # Apply the protocol's own redemption fee (e.g. Avant charges 0.05% at the
        # avBTC → BTC.b gate). This drops fair value to realistic exit value; the
        # `assets_human_fair` / `offboarding_fee_pct` fields expose both numbers so
        # the tooltip can show the delta.
        fee_bps = int(p.get("redemption_fee_bps") or 0)
        assets_human = fair_amount * (1.0 - fee_bps / 10000.0) if fee_bps > 0 else fair_amount
        row = {
            "source": p["source"],
            "vault": p["address"].lower(),
            "share_token": p["address"].lower(),
            "holder": addr,
            "strategy_name": p["name"],
            "asset_symbol": p["underlying_symbol"],
            "asset_address": p["pricing_ref_address"],
            "assets_human": assets_human,
            "chain": "avalanche",
            "_group": p["group"],
        }
        if fee_bps > 0:
            row["assets_human_fair"] = fair_amount
            row["offboarding_fee_pct"] = fee_bps / 100.0
        rows.append(row)

    # Native AVAX dust — reward/leftover balance held directly by the wallet. AVAX/USD
    # price is fetched inline via Zerion (WAVAX-on-Avalanche = 1:1 native AVAX). We set
    # `value_usd` on the row so `_to_anchor_units` divides by WBTC's USD price to yield
    # BTC-equivalent — no dependence on evaluations.py's per-row price-fetch loop, which
    # doesn't reach rows sourced from this module.
    avax_raw = _rpc_get_balance(addr)
    if avax_raw is not None:
        avax_human = avax_raw / 1e18
        if avax_human >= _AVAX_DUST_MIN:
            from zerion import fetch_token_price_usd
            avax_usd = fetch_token_price_usd(WAVAX_AVAX_ADDRESS, chain="avalanche")
            if avax_usd is None or avax_usd <= 0:
                errs.append("Rewards/dust (native AVAX): no AVAX/USD price")
            else:
                rows.append({
                    "source": "Wallet",
                    "vault": "",
                    "share_token": f"avax-native:{addr.lower()}",
                    "holder": addr,
                    "strategy_name": "Rewards/dust (native AVAX)",
                    "asset_symbol": "AVAX",
                    "asset_address": WAVAX_AVAX_ADDRESS,
                    "assets_human": avax_human,
                    "value_usd": avax_human * float(avax_usd),
                    "chain": "avalanche",
                    "_group": "btc",
                })

    return rows, ("; ".join(errs) if errs else None)
