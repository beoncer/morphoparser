"""
Dinero / Pirex ETH pending-redemption reader.

When a user calls `initiateRedemption` on PirexEth, pxETH is burned and an ERC-1155
"upxETH" token is minted to the user. Each redemption batch is its own tokenId (one
per validator-exit batch). The aggregate upxETH balance represents the user's pending
claim on ETH from the protocol — payable 1:1 in ETH once validators exit.

Approach: read PirexEth's current `batchId` counter (the next batch number to be issued),
then probe `upxETH.balanceOfBatch(wallet, [batchId-N..batchId-1])` for the wallet across
the last N batches in a single RPC call. No `eth_getLogs` needed — this works on any RPC
including ones with strict block-range limits (Ankr free tier).
"""

from __future__ import annotations

import os
import threading
import time
from typing import Dict, List, Optional, Tuple

from eth_abi import decode, encode

from spark_lend import _encode_call, _eth_call_soft

PIREX_ETH_ADDRESS = "0xD664b74274DfEB538d9baC494F3a4760828B02b0"
UPX_ETH_ADDRESS = "0x5bf2419a33f82f4c1f075b4006d7fc4104c43868"
# We probe the last N batchIds back from PirexEth's current counter. 200 covers ~6 months
# of redemptions on the current cadence; bump if a stuck redemption ever sits longer.
_LOOKBACK_BATCHES = 200

_TTL_S = 300.0
_CACHE_LOCK = threading.Lock()
_CACHE: Dict[str, Tuple[float, float, Optional[str]]] = {}


def _rpc_url() -> str:
    return (os.environ.get("ETH_RPC_URL") or "https://ethereum.publicnode.com").rstrip("/")


def _u256_call(addr: str, sig: str, types=(), args=()) -> Optional[int]:
    raw = _eth_call_soft(_rpc_url(), addr, _encode_call(sig, types, args))
    if not raw or len(raw) < 32:
        return None
    return int.from_bytes(raw[-32:], "big")


def fetch_pending_redemption(wallet: str) -> Tuple[float, Optional[str]]:
    """Returns (total_upxETH_human, error). upxETH redeems 1:1 to ETH at validator exit."""
    addr = (wallet or "").strip()
    if not addr or not addr.startswith("0x"):
        return 0.0, "wallet required"
    key = addr.lower()
    now = time.time()
    with _CACHE_LOCK:
        hit = _CACHE.get(key)
        if hit and (now - hit[0]) < _TTL_S:
            return hit[1], hit[2]

    # 1. Read PirexEth's current batchId. batchId is the NEXT batch to be created, so the
    #    highest existing batch is batchId - 1.
    cur = _u256_call(PIREX_ETH_ADDRESS, "batchId()")
    if cur is None or cur <= 0:
        return 0.0, "Dinero: couldn't read PirexEth.batchId"

    # 2. Build the (wallet, tokenId) pairs for the last N batches.
    lo = max(cur - _LOOKBACK_BATCHES, 0)
    ids: List[int] = list(range(lo, cur))  # cur exclusive — that ID doesn't exist yet
    if not ids:
        with _CACHE_LOCK:
            _CACHE[key] = (now, 0.0, None)
        return 0.0, None

    accounts = [addr] * len(ids)

    # 3. Single eth_call to ERC-1155 balanceOfBatch returns all balances at once.
    try:
        call_data = _encode_call(
            "balanceOfBatch(address[],uint256[])",
            ("address[]", "uint256[]"),
            (accounts, ids),
        )
        raw = _eth_call_soft(_rpc_url(), UPX_ETH_ADDRESS, call_data)
        if not raw:
            return 0.0, "Dinero: balanceOfBatch returned no data"
        balances = decode(["uint256[]"], raw)[0]
    except Exception as e:
        return 0.0, f"Dinero: balanceOfBatch decode failed: {e}"

    total_raw = sum(int(b) for b in balances)
    total_human = total_raw / 1e18

    with _CACHE_LOCK:
        _CACHE[key] = (now, total_human, None)
    return total_human, None
