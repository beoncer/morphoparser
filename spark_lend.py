"""
SparkLend (Ethereum) supply positions via on-chain calls.

Uses Spark's PoolAddressesProvider, Pool, AaveProtocolDataProvider, and oracle
as documented at https://docs.spark.fi/dev/sparklend/core-contracts/aavedataprovider
and the user guide https://docs.spark.fi/user-guides/using-sparklend
"""

from __future__ import annotations

import math
import os
from typing import Any, Dict, List, Optional, Tuple, Union

import requests
from eth_abi import encode, decode
from eth_utils.crypto import keccak

RAY = 10**27
SPARK_POOL_ADDRESSES_PROVIDER = "0x02C3eA4e34C0cBd694D2adFa2c690EECbC1793eE"
# Spark Savings: legacy sUSDC (DeBank label "Spark USDC Vault") + Spark Vaults V2 (sp*)
# https://docs.spark.fi/user-guides/earning-savings/susdc
# https://docs.spark.fi/dev/savings/spark-vaults-v2
SPARK_SAVINGS_VAULTS_MAINNET = (
    "0xBc65ad17c5C0a2A4D159fa5a503f4992c7B545FE",  # sUSDC (legacy)
    "0x28B3a8fb53B741A8Fd78c0fb9A6B2393d896a43d",  # spUSDC
    "0xe2e7a17dFf93280dec073C995595155283e3C372",  # spUSDT
    "0xfE6eb3b609a7C8352A241f7F3A21CEA4e9209B8f",  # spETH
    "0x80128DbB9f07b93DDE62A6daeadb69ED14a7D354",  # spPYUSD
)
MAX_VAULT_APY = 0.5
SECONDS_PER_YEAR = 365 * 24 * 3600


def _addr20(addr: str) -> bytes:
    h = addr.strip().lower()
    if h.startswith("0x"):
        h = h[2:]
    if len(h) != 40:
        raise ValueError("Invalid address length")
    return bytes.fromhex(h)


def _norm_addr20(val: Union[str, bytes, bytearray]) -> bytes:
    """eth_abi may decode `address` as bytes or str depending on version."""
    if isinstance(val, (bytes, bytearray)):
        b = bytes(val)
        if len(b) == 20:
            return b
        if len(b) == 32:
            return b[12:32]
        raise ValueError("Invalid address bytes length")
    if isinstance(val, str):
        return _addr20(val)
    raise TypeError("Expected address-like value")


def _selector(sig: str) -> bytes:
    return keccak(text=sig)[:4]


def _encode_call(sig: str, types: Tuple[str, ...], args: Tuple[Any, ...]) -> str:
    sel = _selector(sig)
    body = encode(types, args) if types else b""
    return "0x" + sel.hex() + body.hex()


def _eth_call(rpc_url: str, to: str, data: str, timeout: int = 30) -> bytes:
    r = requests.post(
        rpc_url,
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "eth_call",
            "params": [{"to": to, "data": data}, "latest"],
        },
        timeout=timeout,
    )
    r.raise_for_status()
    j = r.json()
    if j.get("error"):
        raise RuntimeError(str(j["error"]))
    res = j.get("result")
    if not res or res == "0x":
        return b""
    return bytes.fromhex(res[2:])


def _eth_call_soft(rpc_url: str, to: str, data: str, timeout: int = 30) -> Optional[bytes]:
    """eth_call without raising; None on transport / JSON-RPC error / empty revert."""
    try:
        r = requests.post(
            rpc_url,
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "eth_call",
                "params": [{"to": to, "data": data}, "latest"],
            },
            timeout=timeout,
        )
        r.raise_for_status()
        j = r.json()
        if j.get("error"):
            return None
        res = j.get("result")
        if not res or res == "0x":
            return None
        return bytes.fromhex(res[2:])
    except Exception:
        return None


def _decode_address_array(raw: bytes) -> List[bytes]:
    if len(raw) < 64:
        return []
    off = int.from_bytes(raw[0:32], "big")
    if off >= len(raw):
        return []
    n = int.from_bytes(raw[off : off + 32], "big")
    out: List[bytes] = []
    for i in range(n):
        start = off + 32 + i * 32
        chunk = raw[start : start + 32]
        out.append(chunk[12:32])
    return out


def _erc20_decimals(rpc_url: str, token: bytes) -> int:
    d = _encode_call("decimals()", (), ())
    raw = _eth_call(rpc_url, "0x" + token.hex(), d)
    if len(raw) < 32:
        return 18
    return int.from_bytes(raw[-32:], "big")


def _erc20_symbol(rpc_url: str, token: bytes) -> str:
    return _erc20_string_field(rpc_url, token, "symbol()")


def _erc20_string_field(rpc_url: str, token: bytes, method_sig: str) -> str:
    d = _encode_call(method_sig, (), ())
    raw = _eth_call(rpc_url, "0x" + token.hex(), d)
    if len(raw) < 96:
        return "?"
    try:
        off = int.from_bytes(raw[0:32], "big")
        ln = int.from_bytes(raw[off : off + 32], "big")
        s_b = raw[off + 32 : off + 32 + ln]
        return s_b.decode("utf-8", errors="replace")
    except Exception:
        return "?"


def _erc20_balance_of(rpc_url: str, token: bytes, owner: bytes) -> int:
    raw = _eth_call(
        rpc_url,
        "0x" + token.hex(),
        _encode_call("balanceOf(address)", ("address",), (owner,)),
    )
    if len(raw) < 32:
        return 0
    return int.from_bytes(raw[-32:], "big")


def _per_second_ray_to_apy(rate_ray: int) -> float:
    """Maker-style per-second rate in RAY → annualized APY (compound)."""
    if rate_ray <= 0:
        return 0.0
    r = rate_ray / float(RAY)
    if r <= 0 or r > 1.5:
        return 0.0
    apy = math.expm1(math.log(r) * SECONDS_PER_YEAR)
    return float(min(max(apy, 0.0), MAX_VAULT_APY))


def _vault_savings_apy(rpc_url: str, vault_hex: str) -> float:
    """Spark Vault V2 uses `vsr`; legacy sUSDC uses Sky `ssr` (same RAY semantics)."""
    raw_v = _eth_call_soft(rpc_url, vault_hex, _encode_call("vsr()", (), ()))
    if raw_v and len(raw_v) >= 32:
        vsr = int.from_bytes(raw_v[-32:], "big")
        if vsr > 0:
            return _per_second_ray_to_apy(vsr)
    raw_s = _eth_call_soft(rpc_url, vault_hex, _encode_call("ssr()", (), ()))
    if raw_s and len(raw_s) >= 32:
        ssr = int.from_bytes(raw_s[-32:], "big")
        if ssr > 0:
            return _per_second_ray_to_apy(ssr)
    return 0.0


def _liquidity_rate_to_supply_apy_decimal(liquidity_rate: int) -> float:
    """Spark/Aave store annualized supply component in RAY on this deployment (matches ~4% UI)."""
    return min(float(liquidity_rate) / float(RAY), 5.0)


def fetch_spark_savings_vault_positions(
    user_address: str,
    rpc_url: Optional[str] = None,
) -> Tuple[List[Dict[str, Any]], Optional[str]]:
    """
    Spark Savings ERC-4626-style vaults (legacy sUSDC + sp* V2): share balanceOf → convertToAssets.
    Rows align with SparkLend portfolio dicts; spark_kind == 'savings'.
    """
    rpc = (rpc_url or os.environ.get("ETH_RPC_URL") or "https://ethereum.publicnode.com").strip()
    user = _addr20(user_address)
    pap = SPARK_POOL_ADDRESSES_PROVIDER

    try:
        oracle_raw = decode(
            ["address"],
            _eth_call(rpc, pap, _encode_call("getPriceOracle()", (), ())),
        )[0]
        oracle_b = _norm_addr20(oracle_raw)
        oracle = "0x" + oracle_b.hex()
    except Exception as e:
        return [], str(e)

    rows: List[Dict[str, Any]] = []
    for vault_hex in SPARK_SAVINGS_VAULTS_MAINNET:
        vh = vault_hex.strip().lower()
        if not vh.startswith("0x") or len(vh) != 42:
            continue
        try:
            shares_raw = _erc20_balance_of(rpc, bytes.fromhex(vh[2:]), user)
            if shares_raw <= 0:
                continue

            assets_raw_b = _eth_call(
                rpc,
                vh,
                _encode_call("convertToAssets(uint256)", ("uint256",), (shares_raw,)),
            )
            if len(assets_raw_b) < 32:
                continue
            assets_raw = int.from_bytes(assets_raw_b[-32:], "big")

            asset_raw = decode(
                ["address"],
                _eth_call(rpc, vh, _encode_call("asset()", (), ())),
            )[0]
            asset_b = _norm_addr20(asset_raw)

            dec = _erc20_decimals(rpc, asset_b)
            if dec <= 0 or dec > 36:
                dec = 6
            human = float(assets_raw) / float(10**dec)

            sym = _erc20_symbol(rpc, asset_b)
            vault_name = _erc20_string_field(rpc, bytes.fromhex(vh[2:]), "name()")
            if not vault_name or vault_name == "?":
                vault_name = sym + " savings"

            price_raw = int.from_bytes(
                _eth_call(
                    rpc,
                    oracle,
                    _encode_call("getAssetPrice(address)", ("address",), (asset_b,)),
                ),
                "big",
            )
            supply_usd = (
                float(assets_raw) * float(price_raw) / (10.0 ** (dec + 8)) if price_raw else 0.0
            )

            total_a_b = _eth_call_soft(rpc, vh, _encode_call("totalAssets()", (), ()))
            total_a = int.from_bytes(total_a_b[-32:], "big") if total_a_b and len(total_a_b) >= 32 else 0
            idle_raw = _erc20_balance_of(rpc, asset_b, bytes.fromhex(vh[2:]))
            util = 0.0
            if total_a > 0:
                out = max(0, total_a - idle_raw)
                util = min(1.0, float(out) / float(total_a))

            idle_human = float(idle_raw) / float(10**dec)
            loan_sym = sym.upper()
            supply_apy = _vault_savings_apy(rpc, vh)
            idle_usd = (
                float(idle_raw) * float(price_raw) / (10.0 ** (dec + 8)) if price_raw else 0.0
            )

            row: Dict[str, Any] = {
                "uniqueKey": "spark-savings:" + vh,
                "marketId": vh,
                "chainId": 1,
                "collateralSymbol": sym,
                "loanSymbol": vault_name,
                "loanAddress": vh,
                "loanDecimals": dec,
                "supplyUsd": supply_usd,
                "supplyAssets": human,
                "supplyApy": supply_apy,
                "borrowApy": 0.0,
                "utilization": util,
                "marketSupplyUsd": 0.0,
                "marketBorrowUsd": 0.0,
                "marketTvlUsd": 0.0,
                "lltvPct": None,
                "liquidityLoanHuman": idle_human,
                "liquidityAssetsUsd": idle_usd,
                "liquidityUsdc": idle_human if loan_sym == "USDC" else None,
                "appUrl": "https://app.spark.fi/ethereum/savings",
                "supplyApyAvg3d": None,
                "supplyApyAvg7d": None,
                "supplyApyAvg30d": None,
                "weight_pct": 0.0,
                "spark_kind": "savings",
            }
            rows.append(row)
        except Exception:
            continue

    return rows, None


def fetch_spark_supply_positions(
    user_address: str,
    rpc_url: Optional[str] = None,
) -> Tuple[List[Dict[str, Any]], Optional[str]]:
    """
    Returns rows shaped like Morpho portfolio rows where possible:
    collateralSymbol = underlying symbol, loanSymbol = 'SparkLend', supplyUsd, supplyApy, utilization, etc.
    """
    rpc = (rpc_url or os.environ.get("ETH_RPC_URL") or "https://ethereum.publicnode.com").strip()
    user = _addr20(user_address)
    pap = SPARK_POOL_ADDRESSES_PROVIDER

    try:
        pool = decode(
            ["address"],
            _eth_call(rpc, pap, _encode_call("getPool()", (), ())),
        )[0]
        dp = decode(
            ["address"],
            _eth_call(rpc, pap, _encode_call("getPoolDataProvider()", (), ())),
        )[0]
        oracle = decode(
            ["address"],
            _eth_call(rpc, pap, _encode_call("getPriceOracle()", (), ())),
        )[0]

        reserves_raw = _eth_call(rpc, pool, _encode_call("getReservesList()", (), ()))
        assets = _decode_address_array(reserves_raw)
    except Exception as e:
        return [], str(e)

    rows: List[Dict[str, Any]] = []
    for asset in assets:
        try:
            udata = _eth_call(
                rpc,
                dp,
                _encode_call(
                    "getUserReserveData(address,address)",
                    ("address", "address"),
                    (asset, user),
                ),
            )
            if len(udata) < 32 * 8:
                continue
            uvals = decode(
                [
                    "uint256",
                    "uint256",
                    "uint256",
                    "uint256",
                    "uint256",
                    "uint256",
                    "uint256",
                    "uint40",
                    "bool",
                ],
                udata,
            )
            a_bal = int(uvals[0])
            if a_bal <= 0:
                continue

            rdata = _eth_call(
                rpc,
                dp,
                _encode_call("getReserveData(address)", ("address",), (asset,)),
            )
            rv = decode(
                ["uint256"] * 11 + ["uint40"],
                rdata,
            )
            total_a = int(rv[2])
            total_stable = int(rv[3])
            total_var = int(rv[4])
            liq_rate = int(rv[5])

            cdata = _eth_call(
                rpc,
                dp,
                _encode_call("getReserveConfigurationData(address)", ("address",), (asset,)),
            )
            cfg = decode(
                [
                    "uint256",
                    "uint256",
                    "uint256",
                    "uint256",
                    "uint256",
                    "bool",
                    "bool",
                    "bool",
                    "bool",
                    "bool",
                ],
                cdata,
            )
            decimals = int(cfg[0])
            ltv_bps = int(cfg[1])
            usage_collateral = bool(cfg[5])

            sym = _erc20_symbol(rpc, asset)
            dec = _erc20_decimals(rpc, asset)
            if dec <= 0 or dec > 36:
                dec = decimals if decimals else 18

            price_raw = int.from_bytes(
                _eth_call(
                    rpc,
                    oracle,
                    _encode_call("getAssetPrice(address)", ("address",), (asset,)),
                ),
                "big",
            )
            human = float(a_bal) / float(10**dec)
            supply_usd = float(a_bal) * float(price_raw) / (10.0 ** (dec + 8))

            util = 0.0
            if total_a > 0:
                util = float(total_stable + total_var) / float(total_a)
            util = max(0.0, min(util, 1.0))

            avail_raw = total_a - total_stable - total_var
            avail_raw = max(0, avail_raw)
            avail_human = float(avail_raw) / float(10**dec)

            lltv_pct: Optional[float]
            if usage_collateral and ltv_bps > 0:
                lltv_pct = round(ltv_bps / 100.0, 2)
            else:
                lltv_pct = None

            loan_sym = sym.upper()
            row: Dict[str, Any] = {
                "uniqueKey": "spark:" + "0x" + asset.hex(),
                "marketId": "0x" + asset.hex(),
                "chainId": 1,
                "collateralSymbol": sym,
                "loanSymbol": "SparkLend",
                "loanAddress": "0x" + asset.hex(),
                "loanDecimals": dec,
                "supplyUsd": supply_usd,
                "supplyAssets": float(a_bal),
                "supplyApy": _liquidity_rate_to_supply_apy_decimal(liq_rate),
                "borrowApy": 0.0,
                "utilization": util,
                "marketSupplyUsd": 0.0,
                "marketBorrowUsd": 0.0,
                "marketTvlUsd": 0.0,
                "lltvPct": lltv_pct,
                "liquidityLoanHuman": avail_human,
                "liquidityAssetsUsd": float(avail_raw) * float(price_raw) / (10.0 ** (dec + 8))
                if price_raw
                else 0.0,
                "liquidityUsdc": avail_human if loan_sym == "USDC" else None,
                "appUrl": f"https://app.spark.fi/ethereum/reserve-overview/{'0x'+asset.hex()}",
                "supplyApyAvg3d": None,
                "supplyApyAvg7d": None,
                "supplyApyAvg30d": None,
                "weight_pct": 0.0,
                "spark_kind": "lend",
            }
            rows.append(row)
        except Exception:
            continue

    return rows, None
