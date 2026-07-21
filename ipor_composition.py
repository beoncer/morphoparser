"""
IPOR PlasmaVault composition reader — on-chain per-market allocation.

Each PlasmaVault exposes `totalAssetsInMarket(uint256 marketId)` returning the vault's
currently-deployed asset balance in that market. Summing across all its `marketIds`
gives roughly `totalAssets`. Dividing gives allocation fractions per underlying market.

We map IPOR's internal market IDs to human protocol names via `_MARKET_ID_PROTOCOL`
(curated from IPOR's contract deployments and their S3 `fusion/markets/{chain}/{proto}/…`
naming). Unknown IDs surface as "IPOR (market #N)" so we never silently drop allocation.

Used by `_compute_group_concentrations` to split each IPOR vault row across the
protocols it actually deploys to, instead of lumping everything into "IPOR Fusion".
"""

from __future__ import annotations

import json
import os
import threading
import time
import urllib.request
from typing import Dict, List, Optional, Tuple

from eth_abi import decode as abi_decode
from eth_abi import encode as abi_encode

# Multicall3 — same deterministic deployment used by ipor.py.
MULTICALL3 = "0xca11bde05977b3631167028862be2a173976ca11"
MULTICALL3_AGG3_SELECTOR = "0x82ad56cb"

# IPOR internal market IDs → human protocol name, KEYED PER CHAIN because IPOR reuses
# the same integer for a different underlying market on each chain. Only entries
# VERIFIED against a live vault's totalAssetsInMarket() result vs the vault's advertised
# strategy are included here. Unknown IDs surface as "IPOR (market #N)".
#
# Verified so far (Ethereum, chainId=1):
#   • mid=1  → Aave V3 (base rate in every "IPOR * Lending Optimizer" vault)
#   • mid=11 → Morpho Blue (12% of USDC Lending Optimizer allocation)
#   • mid=14 → Aave V3 Lido (88% of USDC Lending Optimizer allocation)
_MARKET_ID_PROTOCOL_BY_CHAIN: Dict[int, Dict[int, str]] = {
    1: {   # Ethereum
        1:  "Aave V3",
        11: "Morpho Blue",
        14: "Aave V3 Lido",
    },
    # Base, Arbitrum, Unichain, Plasma: no entries confirmed yet — every unknown mid
    # surfaces as "IPOR (market #N)" until validated against a live vault.
}

# Some IPOR vaults list this max-uint256 value as a sentinel marketId (typically for
# "flash-loan / native / substrate" fuses that don't own balance). We skip it.
_MARKET_ID_SENTINEL = (1 << 256) - 1

_TTL_S = 300.0
_CACHE_LOCK = threading.Lock()
# cache key: (chain_id, vault_address_lower) → (timestamp, {protocol: fraction})
_CACHE: Dict[Tuple[int, str], Tuple[float, Dict[str, float]]] = {}


CHAIN_RPCS: Dict[int, Tuple[str, str]] = {
    1:     ("ETH_RPC_URL",      "https://ethereum.publicnode.com"),
    42161: ("ARBITRUM_RPC_URL", "https://arb1.arbitrum.io/rpc"),
    8453:  ("BASE_RPC_URL",     "https://mainnet.base.org"),
    130:   ("UNICHAIN_RPC_URL", "https://mainnet.unichain.org"),
    9745:  ("PLASMA_RPC_URL",   "https://rpc.plasma.to"),
}


def _rpc_url(chain_id: int) -> Optional[str]:
    cfg = CHAIN_RPCS.get(chain_id)
    if not cfg:
        return None
    env_var, fallback = cfg
    return (os.environ.get(env_var) or fallback).rstrip("/")


def _eth_call(rpc: str, to: str, data: str, timeout: float = 10.0) -> Optional[str]:
    payload = json.dumps({
        "jsonrpc": "2.0", "id": 1, "method": "eth_call",
        "params": [{"to": to, "data": data}, "latest"],
    }).encode()
    req = urllib.request.Request(rpc, data=payload, headers={
        "content-type": "application/json",
        "accept": "application/json",
        "user-agent": "morpho-parser/1.0",
    })
    try:
        with urllib.request.urlopen(req, timeout=timeout) as f:
            return json.loads(f.read()).get("result")
    except Exception:
        return None


def _multicall3(rpc: str, calls: List[Tuple[str, str]]) -> Optional[List[Tuple[bool, bytes]]]:
    if not calls:
        return []
    encoded = [
        (t, True, bytes.fromhex(d[2:] if d.startswith("0x") else d))
        for t, d in calls
    ]
    try:
        arg = abi_encode(["(address,bool,bytes)[]"], [encoded])
    except Exception:
        return None
    raw = _eth_call(rpc, MULTICALL3, MULTICALL3_AGG3_SELECTOR + arg.hex())
    if not raw or not raw.startswith("0x") or len(raw) <= 2:
        return None
    try:
        return abi_decode(["(bool,bytes)[]"], bytes.fromhex(raw[2:]))[0]
    except Exception:
        return None


# `totalAssetsInMarket(uint256)` selector = keccak256("totalAssetsInMarket(uint256)")[:4]
# = 0x3887fd78.
_TOTAL_ASSETS_IN_MARKET_SELECTOR = "0x3887fd78"


def _protocol_label(chain_id: int, market_id: int) -> str:
    per_chain = _MARKET_ID_PROTOCOL_BY_CHAIN.get(chain_id) or {}
    return per_chain.get(market_id, f"IPOR (market #{market_id})")


# Fallback market IDs to probe when the vault isn't in IPOR's registry (e.g. curated
# Tesseract PlasmaVault clones). Union of known IDs across mainnet vaults observed via
# the registry sweep + a few extras. Each probed via a single Multicall3 batch, so the
# cost is one RPC round-trip regardless of how many we try.
_FALLBACK_PROBE_IDS: List[int] = [1, 3, 5, 11, 12, 14, 19]


def fetch_vault_composition(
    vault_addr: str,
    chain_id: int,
    market_ids: Optional[List[int]] = None,
) -> Dict[str, float]:
    """Read `totalAssetsInMarket(id)` for each market_id via Multicall3, sum, and return
    a `{protocol_name: fraction}` map where fractions sum to ≈ 1.0.

    When `market_ids` is None or empty, probe a fixed fallback set (`_FALLBACK_PROBE_IDS`)
    — useful for curated PlasmaVault clones that aren't in IPOR's public registry.
    Returns an empty dict on failure (caller should fall back to a single-bucket label)."""
    if not market_ids:
        market_ids = list(_FALLBACK_PROBE_IDS)
    key = (chain_id, vault_addr.lower())
    now = time.time()
    with _CACHE_LOCK:
        hit = _CACHE.get(key)
        if hit and (now - hit[0]) < _TTL_S:
            return dict(hit[1])

    rpc = _rpc_url(chain_id)
    if not rpc:
        return {}

    calls = []
    kept_ids: List[int] = []
    for mid in market_ids:
        mid = int(mid)
        if mid == _MARKET_ID_SENTINEL or mid < 0 or mid >> 256:
            continue  # skip the "any / flash" placeholder — not a real market
        arg = format(mid, "064x")
        calls.append((vault_addr, _TOTAL_ASSETS_IN_MARKET_SELECTOR + arg))
        kept_ids.append(mid)
    results = _multicall3(rpc, calls)
    if not results:
        return {}

    balances: List[Tuple[int, int]] = []
    total = 0
    for mid, (ok, ret) in zip(kept_ids, results):
        if not ok or len(ret) < 32:
            continue
        v = int.from_bytes(ret[-32:], "big")
        if v <= 0:
            continue  # skip markets with dust or no live allocation
        balances.append((int(mid), v))
        total += v

    if total <= 0:
        return {}

    out: Dict[str, float] = {}
    for mid, bal in balances:
        label = _protocol_label(chain_id, mid)
        out[label] = out.get(label, 0.0) + (bal / total)

    with _CACHE_LOCK:
        _CACHE[key] = (now, dict(out))
    return out
