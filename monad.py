"""
Monad chain on-chain reader for select Tesseract positions.

Zerion's `/wallets/{addr}/positions` doesn't index Monad, so plain ERC-20 balances on
that chain (e.g. cbBTC sitting in the wallet after being withdrawn from a Morpho V2
vault) are invisible unless we probe them directly. This module reads specific token
balances via Monad RPC and emits Evaluations rows.

Add a new entry to `MONAD_TOKENS` when a new asset becomes relevant. Rows route to
the group named by `group` and price against `pricing_ref_address` (typically an
Ethereum-side token that IS in the price_map so `_to_anchor_units` gets an exact 1:1
cancellation when the Monad asset is pegged to it).
"""

from __future__ import annotations

import json
import os
import threading
import time
import urllib.request
from typing import Any, Dict, List, Optional, Tuple

# WBTC on Ethereum — used as the BTC USD price reference for cbBTC on Monad (both are
# 1:1 BTC-pegged, so pricing the row through the same anchor cancels source drift).
WBTC_ETH_ADDRESS = "0x2260fac5e5542a773aa44fbcfedf7c193bc2c599"

# Tokens we probe directly on Monad. Each entry:
#   address: ERC-20 contract on Monad
#   symbol: display symbol
#   decimals: token decimals
#   pricing_ref_address: Ethereum-side asset whose USD price we use (via `asset_address`
#     pinning, so `_to_anchor_units` cancels the anchor-price ratio exactly)
#   group: portfolio group (usdc / eth / btc)
MONAD_TOKENS: List[Dict[str, Any]] = [
    {
        "address": "0xd18B7EC58Cdf4876f6AFebd3Ed1730e4Ce10414b",
        "symbol": "cbBTC",
        "decimals": 8,
        "pricing_ref_address": WBTC_ETH_ADDRESS,
        "group": "btc",
    },
]

_TTL_S = 120.0
_CACHE_LOCK = threading.Lock()
_CACHE: Dict[Tuple[str, str], Tuple[float, int, Optional[str]]] = {}


def _rpc_url() -> str:
    return (os.environ.get("MONAD_RPC_URL") or "https://rpc.monad.xyz").rstrip("/")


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
        with urllib.request.urlopen(req, timeout=15) as f:
            return json.loads(f.read()).get("result")
    except Exception:
        return None


def _read_balance(wallet: str, token_addr: str) -> Tuple[int, Optional[str]]:
    """Returns (balance_raw, error). Cached 120s per (wallet, token)."""
    key = (wallet.lower(), token_addr.lower())
    now = time.time()
    with _CACHE_LOCK:
        hit = _CACHE.get(key)
        if hit and (now - hit[0]) < _TTL_S:
            return hit[1], hit[2]

    arg = wallet[2:].lower().rjust(64, "0")
    result = _eth_call(token_addr, "0x70a08231" + arg)
    if not result or not result.startswith("0x") or len(result) <= 2:
        with _CACHE_LOCK:
            _CACHE[key] = (now, 0, "Monad RPC read failed")
        return 0, "Monad RPC read failed"
    try:
        bal = int(result, 16)
    except ValueError:
        with _CACHE_LOCK:
            _CACHE[key] = (now, 0, "Monad RPC decode failed")
        return 0, "Monad RPC decode failed"

    with _CACHE_LOCK:
        _CACHE[key] = (now, bal, None)
    return bal, None


def fetch_monad_evaluations_rows(wallet: str) -> Tuple[List[Dict[str, Any]], Optional[str]]:
    """Returns (rows, error). One row per `MONAD_TOKENS` entry with non-zero balance."""
    addr = (wallet or "").strip()
    if not addr or not addr.startswith("0x"):
        return [], "wallet required"

    rows: List[Dict[str, Any]] = []
    errs: List[str] = []
    for tok in MONAD_TOKENS:
        bal, err = _read_balance(addr, tok["address"])
        if err:
            errs.append(f"{tok['symbol']}: {err}")
            continue
        if bal == 0:
            continue
        amt = bal / (10 ** tok["decimals"])
        rows.append({
            "source": "Wallet",
            "vault": tok["address"].lower(),
            "share_token": tok["address"].lower(),
            "holder": addr,
            "strategy_name": f"{tok['symbol']} balance (Monad)",
            "asset_symbol": tok["symbol"],
            "asset_address": tok["pricing_ref_address"],
            "assets_human": amt,
            "chain": "monad",
            "_group": tok["group"],
        })

    return rows, ("; ".join(errs) if errs else None)
