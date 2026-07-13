"""
Canonical LST/LRT → ETH exchange rates, read directly from each protocol's
contract on Ethereum mainnet. This matches Debank's pricing for liquid staking
tokens, which use redemption-value rates rather than DEX spot prices.

Each function returns "ETH per 1 token" as a float, or None if the address is
not a known LST (caller should fall back to market-price-based conversion).
"""

from __future__ import annotations

import threading
import time
from typing import Optional, Tuple

from spark_lend import _encode_call, _eth_call_soft

# Lowercase Ethereum mainnet contract addresses.
WETH = "0xc02aaa39b223fe8d0a0e5c4f27ead9083c756cc2"
STETH = "0xae7ab96520de3a18e5e111b5eaab095312d7fe84"
WSTETH = "0x7f39c581f595b53c5cb19bd0b3f8da6c935e2ca0"
RETH = "0xae78736cd615f374d3085123a210448e74fc6393"
WEETH = "0xcd5fe23c85820f7b72d0926fc9b05b43e359b7ee"
SFRXETH = "0xac3e018457b222d93114458476f3e3416abbe38f"
ETHX = "0xa35b1b31ce002fbf2058d22f30f95d405200a15b"
# Coinbase cbETH: canonical rate lives on Ethereum mainnet. Same instrument is bridged
# to Base/Optimism with different addresses; we map all of them to the mainnet contract.
CBETH_ETHEREUM = "0xbe9895146f7af43049ca1c1ae358b0541ea49704"
CBETH_BASE = "0x2ae3f1ec7f1f5012cfeab0185bfc7aa3cf0dec22"
CBETH_OPTIMISM = "0xaddb6a0412de1ba0f936dcaeb8aaa24578dcf3b2"
CBETH_ADDRESSES = {CBETH_ETHEREUM, CBETH_BASE, CBETH_OPTIMISM}

_RATE_TTL_S = 300.0
_RATE_LOCK = threading.Lock()
_RATE_CACHE: dict = {}  # key=(addr, rpc) -> (ts, rate)


def _u256(b: bytes) -> int:
    if not b or len(b) < 32:
        return 0
    return int.from_bytes(b[-32:], "big")


def _call_scaled(rpc_url: str, addr: str, sig: str) -> Optional[float]:
    """Call a no-arg view returning a 1e18-scaled integer. None on any failure."""
    try:
        raw = _eth_call_soft(rpc_url, addr, _encode_call(sig, (), ()))
    except Exception:
        return None
    if not raw:
        return None
    v = _u256(raw)
    if v == 0:
        return None
    return v / 1e18


def get_lst_eth_rate(address: str, rpc_url: str) -> Optional[float]:
    """ETH per 1 token, from the LST's own contract. None if not a known LST.

    Returned rates correspond to the redemption value (what Debank uses):
      - WETH, stETH: hard-coded 1.0 (stETH:ETH peg drift is < 0.1% and rebases handle yield)
      - wstETH:  stEthPerToken()         (stETH per wstETH, ≈ stETH price ≈ ETH price)
      - rETH:    getExchangeRate()       (ETH per rETH)
      - weETH:   getRate()               (eETH per weETH ≈ ETH per weETH)
      - sfrxETH: pricePerShare()         (frxETH per sfrxETH ≈ ETH per sfrxETH)
      - ETHx:    getExchangeRate()       (ETH per ETHx; Stader)
    """
    a = (address or "").strip().lower()
    if not a or not rpc_url:
        return None

    if a in (WETH, STETH):
        return 1.0

    key = (a, rpc_url)
    now = time.time()
    with _RATE_LOCK:
        hit = _RATE_CACHE.get(key)
        if hit and (now - hit[0]) < _RATE_TTL_S:
            return hit[1]

    rate: Optional[float]
    if a == WSTETH:
        rate = _call_scaled(rpc_url, WSTETH, "stEthPerToken()")
    elif a == RETH:
        rate = _call_scaled(rpc_url, RETH, "getExchangeRate()")
    elif a == WEETH:
        rate = _call_scaled(rpc_url, WEETH, "getRate()")
    elif a == SFRXETH:
        rate = _call_scaled(rpc_url, SFRXETH, "pricePerShare()")
    elif a == ETHX:
        rate = _call_scaled(rpc_url, ETHX, "getExchangeRate()")
    elif a in CBETH_ADDRESSES:
        # Always read the canonical mainnet cbETH contract regardless of which chain
        # the position lives on (rpc_url here is the mainnet RPC).
        rate = _call_scaled(rpc_url, CBETH_ETHEREUM, "exchangeRate()")
    else:
        rate = None

    if rate is not None:
        with _RATE_LOCK:
            _RATE_CACHE[key] = (now, rate)
    return rate
