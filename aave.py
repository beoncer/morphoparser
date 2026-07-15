"""
Aave V3 on-chain readers:
  - `fetch_aave_v3_debt(wallet, asset)` — variable-debt-token balance (used by the
    leveraged-BTC-strategy aggregator to net stETH looping against WETH debt).
  - `fetch_aave_v3_supply_rate(asset)` — supply APY for the underlying asset (used on
    the markets dashboard alongside Morpho markets for comparison).
"""

from __future__ import annotations

import json
import os
import threading
import time
import urllib.request
from typing import Dict, Optional, Tuple


# Aave V3 Ethereum variable-debt tokens. Each entry: (contract_address, decimals).
# Extend as new debt tokens become relevant to portfolio strategies.
AAVE_V3_ETH_VARIABLE_DEBT: Dict[str, Tuple[str, int]] = {
    "WETH":  ("0xeA51d7853EEFb32b6ee06b1c12E6dcCA88Be0fFE", 18),
    "USDC":  ("0x72E95b8931767C79bA4EeE721354d6E99a61D004", 6),
    "USDT":  ("0x6df1C1E379bC5a00a7b4C6e67A203333772f45A8", 6),
    "WBTC":  ("0x40aAbEf1aa8f0eEc637E0E7d92fbfFB2F26A8b7B", 8),
    "DAI":   ("0xcF8d0c70c850859266f5C338b38F9D663181C314", 18),
}

_TTL_S = 120.0
_CACHE_LOCK = threading.Lock()
_CACHE: Dict[str, Tuple[float, float, Optional[str]]] = {}


def _rpc_url() -> str:
    return (os.environ.get("ETH_RPC_URL") or "https://ethereum.publicnode.com").rstrip("/")


def _eth_call(to: str, data: str) -> Optional[str]:
    payload = json.dumps({
        "jsonrpc": "2.0", "id": 1, "method": "eth_call",
        "params": [{"to": to, "data": data}, "latest"],
    }).encode()
    req = urllib.request.Request(_rpc_url(), data=payload, headers={
        "content-type": "application/json",
        "accept": "application/json",
        "user-agent": "morpho-parser/1.0",
    })
    try:
        with urllib.request.urlopen(req, timeout=10) as f:
            return json.loads(f.read()).get("result")
    except Exception:
        return None


def fetch_aave_v3_debt(wallet: str, asset_symbol: str = "WETH") -> Tuple[Optional[float], Optional[str]]:
    """Returns (debt_in_human_units, error). `asset_symbol` picks the debt token.

    Aave V3's variable-debt token exposes `balanceOf(user)` = outstanding debt including
    accrued interest, in the same decimals as the underlying (WETH → 18, USDC → 6, etc.).
    Cached 120s per (wallet, asset) so aggregation logic can call freely."""
    cfg = AAVE_V3_ETH_VARIABLE_DEBT.get(asset_symbol)
    if not cfg:
        return None, f"unknown Aave debt asset {asset_symbol!r}"

    addr = (wallet or "").strip()
    if not addr or not addr.startswith("0x"):
        return None, "wallet required"

    key = f"{addr.lower()}|{asset_symbol}"
    now = time.time()
    with _CACHE_LOCK:
        hit = _CACHE.get(key)
        if hit and (now - hit[0]) < _TTL_S:
            return hit[1], hit[2]

    debt_token, dec = cfg
    wallet_arg = addr[2:].lower().rjust(64, "0")
    result = _eth_call(debt_token, "0x70a08231" + wallet_arg)
    if not result or not result.startswith("0x"):
        return None, f"Aave RPC read failed for {asset_symbol} debt"
    try:
        raw = int(result, 16)
    except ValueError:
        return None, f"Aave RPC decode failed for {asset_symbol} debt"
    debt = raw / (10 ** dec)

    with _CACHE_LOCK:
        _CACHE[key] = (now, debt, None)
    return debt, None


# Aave V3 Ethereum Pool contract — single entry point for all reserve reads.
AAVE_V3_ETH_POOL = "0x87870Bca3F3fD6335C3F4ce8392D69350B4fA4E2"

# Underlying-asset addresses for the assets whose supply rates we surface. Lowercased.
AAVE_V3_ETH_UNDERLYING: Dict[str, str] = {
    "USDC": "0xa0b86991c6218b36c1d19d4a2e9eb0ce3606eb48",
    "USDT": "0xdac17f958d2ee523a2206206994597c13d831ec7",
    "WBTC": "0x2260fac5e5542a773aa44fbcfedf7c193bc2c599",
    "WETH": "0xc02aaa39b223fe8d0a0e5c4f27ead9083c756cc2",
    "DAI":  "0x6b175474e89094c44da98b954eedeac495271d0f",
}

_RAY = 10 ** 27
_SECONDS_PER_YEAR = 31_536_000


def fetch_aave_v3_supply_rate(asset_symbol: str = "USDC") -> Tuple[Optional[float], Optional[float], Optional[str]]:
    """Fetch Aave V3 Ethereum's live supply rate for `asset_symbol`.

    Returns (apr, apy, error). Both are decimal fractions (0.05 = 5%).
    APR is the raw `currentLiquidityRate` (ray-encoded, annualized). APY compounds
    that rate per-second across a year:  APY = (1 + APR/SECONDS_PER_YEAR)^SPY − 1.

    Uses `Pool.getReserveData(underlying)` — the returned struct is ABI-encoded with
    each field padded to a 32-byte slot. `currentLiquidityRate` is field #3 (offset 64)."""
    underlying = AAVE_V3_ETH_UNDERLYING.get(asset_symbol)
    if not underlying:
        return None, None, f"unknown Aave asset {asset_symbol!r}"

    key = f"rate|{asset_symbol}"
    now = time.time()
    with _CACHE_LOCK:
        hit = _CACHE.get(key)
        if hit and (now - hit[0]) < _TTL_S:
            # cache tuple layout for rate reads: (timestamp, apr, apy, err)
            _, apr, apy, err = hit
            return apr, apy, err

    arg = underlying[2:].lower().rjust(64, "0")
    result = _eth_call(AAVE_V3_ETH_POOL, "0x35ea6a75" + arg)  # getReserveData(address)
    if not result or not result.startswith("0x"):
        return None, None, "Aave Pool RPC read failed"
    hex_body = result[2:]
    # currentLiquidityRate = bytes 64..96 in the ABI-encoded struct.
    if len(hex_body) < 96 * 2:
        return None, None, "Aave getReserveData return too short"
    try:
        rate_ray = int(hex_body[128:192], 16)
    except ValueError:
        return None, None, "Aave getReserveData decode failed"

    apr = rate_ray / _RAY
    # Compound APR per-second to get APY. `(1 + r/n)^n − 1` with n = seconds/year.
    apy = (1.0 + apr / _SECONDS_PER_YEAR) ** _SECONDS_PER_YEAR - 1.0

    with _CACHE_LOCK:
        _CACHE[key] = (now, apr, apy, None)
    return apr, apy, None
