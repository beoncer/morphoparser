"""
ETH LST wallet balances — direct on-chain reads of rETH / sfrxETH / ETHx / cbETH
and each token's ETH exchange rate. Used to surface liquid-staking holdings held
directly in a wallet (not through a vault) that would otherwise be missed by our
vault-oriented aggregators.

Chain-aware: Ethereum covers rETH/sfrxETH/frxETH/ETHx; Base covers cbETH. Each call
returns per-token human-scale ETH-equivalent so callers can sum, convert to BTC via
the ETH/BTC price ratio, and display as a single portfolio row.
"""

from __future__ import annotations

import json
import os
import urllib.request
from typing import Dict, List, Optional, Tuple


# balanceOf(address) — ERC20 standard
_BALANCE_OF_SEL = "0x70a08231"

# Rocket Pool rETH (Ethereum) — has its own getExchangeRate() returning ETH per rETH.
_RETH_ADDRESS = "0xae78736Cd615f374D3085123A210448E74Fc6393"
_RETH_RATE_SEL = "0xe6aa216c"  # getExchangeRate()

# Frax sfrxETH (Ethereum) — ERC-4626 wrapper for frxETH. convertToAssets(1e18) returns
# frxETH per share; frxETH itself is ~1:1 with ETH so we treat that as ETH per sfrxETH.
_SFRXETH_ADDRESS = "0xac3E018457B222d93114458476f3E3416Abbe38F"
_FRXETH_ADDRESS = "0x5E8422345238F34275888049021821E8E08CAa1f"  # unstaked, 1:1 ETH
_ERC4626_CONVERT_TO_ASSETS_SEL = "0x07a2d13a"  # convertToAssets(uint256)

# Stader ETHx (Ethereum) — the ETH exchange rate lives on the StaderStakePoolsManager
# contract, not on the ETHx token itself. Same selector name as Rocket Pool.
_ETHX_ADDRESS = "0xA35b1B31Ce002FBF2058D22F30f95D405200A15b"
_STADER_POOLS_MGR = "0xcf5EA1b38380f6aF39068375516Daf40Ed70D299"

# Coinbase cbETH (Base) — the bridged token doesn't expose exchangeRate() on Base;
# the rate lives on the Ethereum mainnet cbETH contract and is the same for the
# bridged Base token (1 cbETH backs the same ETH globally). Read balance on Base,
# rate on Ethereum.
_CBETH_BASE_ADDRESS = "0x2ae3f1ec7f1f5012cfeab0185bfc7aa3cf0dec22"
_CBETH_ETH_ADDRESS = "0xbe9895146f7af43049ca1c1ae358b0541ea49704"
_CBETH_RATE_SEL = "0x3ba0b9a9"  # exchangeRate()


def _rpc_url(chain: str) -> str:
    if chain == "base":
        return (os.environ.get("BASE_RPC_URL") or "https://mainnet.base.org").rstrip("/")
    return (os.environ.get("ETH_RPC_URL") or "https://eth-mainnet.public.blastapi.io").rstrip("/")


def _eth_call(rpc: str, to: str, data: str, timeout: float = 10.0) -> Optional[str]:
    payload = json.dumps({
        "jsonrpc": "2.0", "id": 1, "method": "eth_call",
        "params": [{"to": to, "data": data}, "latest"],
    }).encode()
    req = urllib.request.Request(rpc, data=payload, headers={
        "content-type": "application/json",
        "user-agent": "morpho-parser/1.0",
    })
    try:
        with urllib.request.urlopen(req, timeout=timeout) as f:
            return json.loads(f.read()).get("result")
    except Exception:
        return None


def _hex_to_int(h: Optional[str]) -> int:
    if not h or h == "0x":
        return 0
    try:
        return int(h, 16)
    except (TypeError, ValueError):
        return 0


def _balance_of(rpc: str, token: str, wallet: str) -> int:
    data = _BALANCE_OF_SEL + wallet.lower().replace("0x", "").rjust(64, "0")
    return _hex_to_int(_eth_call(rpc, token, data))


def fetch_eth_lst_holdings(wallet: str, chain: str = "ethereum") -> Tuple[List[Dict[str, float]], Optional[str]]:
    """Return `[{symbol, balance, eth_per_token, eth_equivalent}, …]` for the LSTs a
    wallet holds on `chain`. Skips zero balances; returns an empty list — not an error —
    when the wallet holds none of the supported tokens.

    Supported chains: `ethereum` (rETH, sfrxETH, frxETH, ETHx), `base` (cbETH)."""
    rpc = _rpc_url(chain)

    out: List[Dict[str, float]] = []

    if chain == "ethereum":
        # rETH
        reth_bal = _balance_of(rpc, _RETH_ADDRESS, wallet)
        if reth_bal > 0:
            rate = _hex_to_int(_eth_call(rpc, _RETH_ADDRESS, _RETH_RATE_SEL))
            if rate > 0:
                balance = reth_bal / 1e18
                eth_per = rate / 1e18
                out.append({
                    "symbol": "rETH", "token_address": _RETH_ADDRESS.lower(),
                    "balance": balance, "eth_per_token": eth_per,
                    "eth_equivalent": balance * eth_per,
                })

        # sfrxETH — convertToAssets returns frxETH per share (frxETH ≈ 1:1 ETH)
        sfrx_bal = _balance_of(rpc, _SFRXETH_ADDRESS, wallet)
        if sfrx_bal > 0:
            one_share = format(int(1e18), "064x")
            rate = _hex_to_int(_eth_call(rpc, _SFRXETH_ADDRESS,
                                         _ERC4626_CONVERT_TO_ASSETS_SEL + one_share))
            if rate > 0:
                balance = sfrx_bal / 1e18
                eth_per = rate / 1e18
                out.append({
                    "symbol": "sfrxETH", "token_address": _SFRXETH_ADDRESS.lower(),
                    "balance": balance, "eth_per_token": eth_per,
                    "eth_equivalent": balance * eth_per,
                })

        # Unstaked frxETH (1:1 with ETH) — rare, but include for completeness.
        frx_bal = _balance_of(rpc, _FRXETH_ADDRESS, wallet)
        if frx_bal > 0:
            balance = frx_bal / 1e18
            out.append({
                "symbol": "frxETH", "token_address": _FRXETH_ADDRESS.lower(),
                "balance": balance, "eth_per_token": 1.0,
                "eth_equivalent": balance,
            })

        # ETHx — rate on the pools manager, not on the token itself.
        ethx_bal = _balance_of(rpc, _ETHX_ADDRESS, wallet)
        if ethx_bal > 0:
            rate = _hex_to_int(_eth_call(rpc, _STADER_POOLS_MGR, _RETH_RATE_SEL))
            if rate > 0:
                balance = ethx_bal / 1e18
                eth_per = rate / 1e18
                out.append({
                    "symbol": "ETHx", "token_address": _ETHX_ADDRESS.lower(),
                    "balance": balance, "eth_per_token": eth_per,
                    "eth_equivalent": balance * eth_per,
                })

    elif chain == "base":
        # cbETH on Base — balance from Base, rate from Ethereum mainnet cbETH contract
        # (bridged Base token has no exchangeRate() view; rate is the same globally).
        cbeth_bal = _balance_of(rpc, _CBETH_BASE_ADDRESS, wallet)
        if cbeth_bal > 0:
            eth_rpc = _rpc_url("ethereum")
            rate = _hex_to_int(_eth_call(eth_rpc, _CBETH_ETH_ADDRESS, _CBETH_RATE_SEL))
            if rate > 0:
                balance = cbeth_bal / 1e18
                eth_per = rate / 1e18
                out.append({
                    "symbol": "cbETH", "token_address": _CBETH_BASE_ADDRESS.lower(),
                    "balance": balance, "eth_per_token": eth_per,
                    "eth_equivalent": balance * eth_per,
                })

    return out, None
