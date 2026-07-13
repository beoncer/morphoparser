"""
Bitcoin (native chain) balance reader.

Live balance comes from Blockstream's public API (`/api/address/{addr}`). For addresses
whose Zerion/Debank UI shows a balance the on-chain UTXO set doesn't reflect (custody
attribution, cold-storage labels), `BITCOIN_OVERRIDES` lets us hardcode a value that
the live read can't see. Update overrides when balances change.
"""

from __future__ import annotations

import json
import threading
import time
import urllib.request
from typing import Dict, Optional, Tuple

BLOCKSTREAM_BASE = "https://blockstream.info/api"

# address → BTC amount (manual override). Used when the on-chain UTXO sum at this
# address doesn't match the wallet's tracked balance — e.g. when a portfolio aggregator
# attributes balance from off-chain custody to a labeled deposit address.
BITCOIN_OVERRIDES: Dict[str, float] = {
    # Last verified 2026-06-04 via Zerion UI: 2.17212804 BTC.
    # On-chain Blockstream shows 0 (4.86 BTC total received, all spent). Update manually
    # when balance changes — replace the float and bump the date.
    "bc1qnj3cpj53r8pm7tx492rekd2thawrn07gjus5wz": 2.17212804,
}

_TTL_S = 300.0
_CACHE_LOCK = threading.Lock()
_CACHE: Dict[str, Tuple[float, float, Optional[str]]] = {}


def _blockstream_balance_btc(address: str) -> Tuple[float, Optional[str]]:
    """Live BTC balance via Blockstream's /api/address. Returns (btc, error)."""
    url = f"{BLOCKSTREAM_BASE}/address/{address}"
    req = urllib.request.Request(url, headers={"accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=20) as f:
            data = json.loads(f.read())
    except Exception as e:
        return 0.0, f"Blockstream: {e}"
    cs = data.get("chain_stats") or {}
    ms = data.get("mempool_stats") or {}
    try:
        sats = (
            int(cs.get("funded_txo_sum") or 0)
            - int(cs.get("spent_txo_sum") or 0)
            + int(ms.get("funded_txo_sum") or 0)
            - int(ms.get("spent_txo_sum") or 0)
        )
    except (TypeError, ValueError) as e:
        return 0.0, f"Blockstream parse: {e}"
    return sats / 1e8, None


def fetch_bitcoin_balance(address: str) -> Tuple[float, Optional[str]]:
    """Returns (btc_amount, error). Prefers the manual override (when set), otherwise
    queries Blockstream. We default to the override because the most common reason
    to register a BTC address here is exactly that the on-chain UTXOs don't match the
    tracked balance — using Blockstream would silently zero out the row."""
    addr = (address or "").strip()
    if not addr:
        return 0.0, "address required"

    now = time.time()
    with _CACHE_LOCK:
        hit = _CACHE.get(addr)
        if hit and (now - hit[0]) < _TTL_S:
            return hit[1], hit[2]

    override = BITCOIN_OVERRIDES.get(addr)
    if override is not None:
        result = (float(override), None)
    else:
        btc, err = _blockstream_balance_btc(addr)
        result = (btc, err)

    with _CACHE_LOCK:
        _CACHE[addr] = (now, *result)
    return result
