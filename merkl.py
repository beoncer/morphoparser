"""
Merkl rewards client (https://api.merkl.xyz/docs).

Returns claimable on-chain reward balances per wallet. Unlike Zerion, Merkl already
includes USD prices in the response, so no separate pricing lookup is needed.
"""

from __future__ import annotations

import threading
import time
from typing import Any, Dict, List, Optional, Tuple

import requests

MERKL_BASE = "https://api.merkl.xyz/v4"
MERKL_TIMEOUT_S = 8.0
_TTL_S = 120.0
_CACHE_LOCK = threading.Lock()
_CACHE: Dict[str, Tuple[float, List[Dict[str, Any]], Optional[str]]] = {}


def fetch_merkl_rewards(
    address: str,
    chain_id: int = 1,
) -> Tuple[List[Dict[str, Any]], Optional[str]]:
    """Return (rewards, error). Each row has symbol, address, decimals, unclaimed_human,
    pending_human, price_usd, usd_value. Filters out fully-claimed rows (unclaimed <= 0)."""
    a = (address or "").strip().lower()
    if not a:
        return [], "address required"
    key = f"{a}|{chain_id}"
    now = time.time()
    with _CACHE_LOCK:
        hit = _CACHE.get(key)
        if hit and (now - hit[0]) < _TTL_S:
            return list(hit[1]), hit[2]

    try:
        r = requests.get(
            f"{MERKL_BASE}/users/{address}/rewards",
            params={"chainId": chain_id},
            timeout=MERKL_TIMEOUT_S,
            headers={"accept": "application/json"},
        )
    except requests.RequestException as e:
        return [], f"Merkl error: {e}"
    if r.status_code != 200:
        return [], f"Merkl HTTP {r.status_code}"
    try:
        data = r.json()
    except ValueError as e:
        return [], f"Merkl parse error: {e}"

    rows: List[Dict[str, Any]] = []
    for chain_block in data or []:
        chain = chain_block.get("chain") or {}
        if chain.get("id") != chain_id:
            continue
        for rw in chain_block.get("rewards") or []:
            tok = rw.get("token") or {}
            try:
                amount = int(rw.get("amount") or 0)
                claimed = int(rw.get("claimed") or 0)
                pending = int(rw.get("pending") or 0)
            except (TypeError, ValueError):
                continue
            unclaimed = amount - claimed
            if unclaimed <= 0:
                continue
            try:
                dec = int(tok.get("decimals") or 18)
            except (TypeError, ValueError):
                dec = 18
            scale = 10 ** dec
            try:
                price = float(tok.get("price") or 0)
            except (TypeError, ValueError):
                price = 0.0
            unclaimed_h = unclaimed / scale
            usd = unclaimed_h * price if price else 0.0
            rows.append({
                "symbol": tok.get("symbol") or "?",
                "address": (tok.get("address") or "").lower(),
                "decimals": dec,
                "unclaimed_raw": str(unclaimed),
                "unclaimed_human": unclaimed_h,
                "pending_raw": str(pending),
                "pending_human": pending / scale,
                "price_usd": price,
                "usd_value": usd,
            })

    with _CACHE_LOCK:
        _CACHE[key] = (now, rows, None)
    return rows, None
