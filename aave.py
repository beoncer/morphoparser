"""
Aave V3 on-chain debt reader.

Read the wallet's variable-debt-token balance for a given asset — `balanceOf` on the
Aave V3 variable-debt token returns the current outstanding debt (including accrued
interest). Used by the leveraged-BTC-strategy aggregator in `evaluations.py` to net
the wallet's Aave WETH debt against its stETH-looping position.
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
