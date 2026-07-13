"""
Flare network position readers for Kinetic (Compound-v2 fork), SparkDEX (Uniswap-v3 fork),
and FLR-side balances (WFLR, sFLR, rFLR / RNat claimable rewards).

Pricing notes:
- ETH-equivalent tokens (WETH, flrETH) and USDC-equivalent tokens (USDC.e, USDT.e, USDT0)
  are emitted pre-denominated in the anchor unit — no extra price hop.
- FLR-side tokens (WFLR, sFLR, rFLR) are priced via CoinGecko (FLR/USD) and emitted with
  `value_usd` set so the downstream _to_anchor_units converts USD → ETH automatically.
"""

from __future__ import annotations

import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Dict, List, Optional, Tuple

import requests
from eth_abi import decode
from spark_lend import _encode_call, _eth_call_soft

FLARE_RPC_URL = (
    os.environ.get("FLARE_RPC_URL")
    or "https://flare-api.flare.network/ext/C/rpc"
).rstrip("/")

# Kinetic (Compound v2 fork) — kToken markets on Flare.
KINETIC_KTOKENS: List[Tuple[str, str]] = [
    ("ksFLR",   "0x291487beC339c2fE5D83DD45F0a15EFC9Ac45656"),
    ("kUSDC.e", "0xDEeBaBe05BDA7e8C1740873abF715f16164C29B8"),
    ("kUSDT",   "0x1e5bBC19E0B17D7d38F318C79401B3D16F2b93bb"),
    ("kwETH",   "0x5C2400019017AE61F811D517D088Df732642DbD0"),
    ("kFLRETH", "0x40eE5dfe1D4a957cA8AC4DD4ADaf8A8fA76b1C16"),
    ("kFLR",    "0xb84F771305d10607Dd086B2f89712c0CeD379407"),
    ("kUSDT0",  "0x76809aBd690B77488Ffb5277e0a8300a7e77B779"),
]

# SparkDEX (Uniswap v3 fork)
SPARKDEX_NPM = "0xEE5FF5Bc5F852764b5584d92A4d592A53DC527da"
SPARKDEX_FACTORY = "0x8A2578d23d4C532cC9A98FaD91C0523f5efDE652"

# FLR-denominated tokens to query as plain balanceOf positions for ETH-portfolio holders.
# Routed via the wallet's designated group (typically ETH) using FLR→USD→ETH pricing.
WFLR_ADDRESS = "0x1d80c49bbbcd1c0911346656b529df9e5c2f783d"  # WNat (wrapped FLR)
SFLR_ADDRESS = "0x12e605bc104e93b45e1ad99f9e555f659051c2bb"  # Sceptre staked FLR
RFLR_ADDRESS = "0x26d460c3cf931fb2014fa436a49e3af08619810e"  # RNat — Reward Flare (claimable)
# Default discount on the still-vesting (locked) portion of rFLR. The claimable portion
# counts at 1.0x. Per-wallet overrides can be specified in PORTFOLIO_WALLETS entries via
# the `rflr_locked_discount` key (different RNat sub-accounts can have different vesting
# schedules, which justifies different valuations).
DEFAULT_RFLR_LOCKED_DISCOUNT = 0.85

# Underlying tokens we route by their target group. Tokens marked as the group's "anchor
# proxy" are treated as 1:1 with the anchor unit (ETH/USDC); other tokens in the same
# group (e.g. flrETH, USDT.e) get their price relative to the anchor from the pool tick
# when they appear inside an LP.
FLARE_TOKEN_GROUP: Dict[str, str] = {
    "0x1502fa4be69d526124d453619276faccab275d3d": "eth",   # WETH (Flare)  — ETH anchor proxy
    "0x26a1fab310bd080542dc864647d05985360b16a5": "eth",   # flrETH (Flare Staked Ether)
    "0xfbda5f676cb37624f28265a144a48b0d6e87d3b6": "usdc",  # USDC.e (bridged)  — USDC anchor proxy
    "0x0b38e83b86d491735feaa0a791f65c2b99535396": "usdc",  # USDT.e (bridged)
    "0xe7cd86e13ac4309349f30b3435a9d337750fc82d": "usdc",  # USDT0 (LayerZero)
}

GROUP_ANCHOR_TOKEN: Dict[str, str] = {
    "eth":  "0x1502fa4be69d526124d453619276faccab275d3d",  # WETH
    "usdc": "0xfbda5f676cb37624f28265a144a48b0d6e87d3b6",  # USDC.e
}

_TTL_S = 60.0
_CACHE_LOCK = threading.Lock()
_CACHE: Dict[str, Tuple[float, Any]] = {}


def _cache_get(key: str) -> Optional[Any]:
    now = time.time()
    with _CACHE_LOCK:
        hit = _CACHE.get(key)
        if hit and (now - hit[0]) < _TTL_S:
            return hit[1]
    return None


def _cache_put(key: str, value: Any) -> None:
    with _CACHE_LOCK:
        _CACHE[key] = (time.time(), value)


def _u256(addr: str, sig: str, types: Tuple[str, ...] = (), args: Tuple[Any, ...] = ()) -> Optional[int]:
    raw = _eth_call_soft(FLARE_RPC_URL, addr, _encode_call(sig, types, args))
    if not raw or len(raw) < 32:
        return None
    return int.from_bytes(raw[-32:], "big")


def _addr(addr: str, sig: str, types: Tuple[str, ...] = (), args: Tuple[Any, ...] = ()) -> Optional[str]:
    raw = _eth_call_soft(FLARE_RPC_URL, addr, _encode_call(sig, types, args))
    if not raw or len(raw) < 32:
        return None
    return "0x" + raw[-20:].hex()


def _str(addr: str, sig: str) -> Optional[str]:
    raw = _eth_call_soft(FLARE_RPC_URL, addr, _encode_call(sig, (), ()))
    if not raw or len(raw) < 64:
        return None
    try:
        return decode(["string"], raw)[0]
    except Exception:
        return None


def fetch_kinetic_positions(wallet: str) -> List[Dict[str, Any]]:
    """Per-market Kinetic positions (supply + borrow, net) for a wallet."""
    key = f"kinetic|{wallet.lower()}"
    hit = _cache_get(key)
    if hit is not None:
        return hit

    rows: List[Dict[str, Any]] = []
    for label, kt in KINETIC_KTOKENS:
        ct_bal = _u256(kt, "balanceOf(address)", ("address",), (wallet,)) or 0
        bor_bal = _u256(kt, "borrowBalanceStored(address)", ("address",), (wallet,)) or 0
        if ct_bal == 0 and bor_bal == 0:
            continue
        underlying = _addr(kt, "underlying()")
        if not underlying:
            continue
        und_dec = _u256(underlying, "decimals()") or 18
        und_sym = _str(underlying, "symbol()") or "?"
        rate = _u256(kt, "exchangeRateStored()") or 0
        supply_raw = (ct_bal * rate) // (10 ** 18) if ct_bal and rate else 0
        supply_h = supply_raw / (10 ** und_dec)
        borrow_h = bor_bal / (10 ** und_dec) if bor_bal else 0.0
        net = supply_h - borrow_h
        if abs(net) < 1e-12:
            continue
        rows.append({
            "kToken": kt,
            "kToken_label": label,
            "underlying_address": underlying.lower(),
            "underlying_symbol": und_sym,
            "supply_human": supply_h,
            "borrow_human": borrow_h,
            "net_human": net,
        })
    _cache_put(key, rows)
    return rows


def _fetch_flr_usd_price() -> Optional[float]:
    """FLR/USD price via CoinGecko's free endpoint. Cached for the module TTL."""
    key = "flr_usd_price"
    hit = _cache_get(key)
    if hit is not None:
        return hit
    price: Optional[float] = None
    try:
        r = requests.get(
            "https://api.coingecko.com/api/v3/simple/price",
            params={"ids": "flare-networks", "vs_currencies": "usd"},
            timeout=6,
            headers={"accept": "application/json"},
        )
        if r.status_code == 200:
            data = r.json() or {}
            v = (data.get("flare-networks") or {}).get("usd")
            if v is not None:
                price = float(v)
    except (requests.RequestException, ValueError, TypeError):
        price = None
    _cache_put(key, price)
    return price


def fetch_flr_balances(wallet: str) -> List[Dict[str, Any]]:
    """Plain balances on FLR-denominated tokens (WFLR + sFLR + rFLR). Returns one row per
    non-zero balance, in FLR-equivalent human units (sFLR converted via Sceptre's share rate)."""
    key = f"flr-balances|{wallet.lower()}"
    hit = _cache_get(key)
    if hit is not None:
        return hit

    rows: List[Dict[str, Any]] = []

    # WFLR — 1 WFLR = 1 FLR exact.
    wbal = _u256(WFLR_ADDRESS, "balanceOf(address)", ("address",), (wallet,)) or 0
    if wbal > 0:
        rows.append({
            "symbol": "WFLR",
            "flr_human": wbal / 1e18,
        })

    # sFLR — Sceptre's liquid-staked FLR. Probe its `getPooledFlrByShares(uint256)` (Lido-style)
    # or `pricePerShare()` to get the FLR/sFLR rate. Fall back to 1:1 if neither responds.
    sbal = _u256(SFLR_ADDRESS, "balanceOf(address)", ("address",), (wallet,)) or 0
    if sbal > 0:
        rate_e18 = (
            _u256(SFLR_ADDRESS, "getPooledFlrByShares(uint256)", ("uint256",), (10**18,))
            or _u256(SFLR_ADDRESS, "pricePerShare()", (), ())
            or _u256(SFLR_ADDRESS, "convertToAssets(uint256)", ("uint256",), (10**18,))
        )
        rate = (rate_e18 / 1e18) if rate_e18 else 1.0
        rows.append({
            "symbol": "sFLR",
            "flr_human": (sbal / 1e18) * rate,
        })

    # rFLR — RNat's `getBalancesOf(address)` returns (totalBalance, wNatBalance, lockedBalance).
    # Claimable = wNat - locked (already vested + not-yet-claimed). Locked is still vesting.
    # We return raw claimable/locked figures here and let the caller apply the multiplier
    # (so different wallets can use different discounts).
    raw = _eth_call_soft(
        FLARE_RPC_URL, RFLR_ADDRESS,
        _encode_call("getBalancesOf(address)", ("address",), (wallet,)),
    )
    if raw and len(raw) >= 96:
        try:
            total_b, wnat_b, locked_b = decode(["uint256", "uint256", "uint256"], raw)
            locked_raw = int(locked_b)
            claimable_raw = max(int(wnat_b) - locked_raw, 0)
            if claimable_raw > 0 or locked_raw > 0:
                rows.append({
                    "symbol": "rFLR",
                    "claimable_human": claimable_raw / 1e18,
                    "locked_human": locked_raw / 1e18,
                    "total_human": int(total_b) / 1e18,
                })
        except Exception:
            pass

    _cache_put(key, rows)
    return rows


def fetch_routed_wallet_balances(wallet: str) -> List[Dict[str, Any]]:
    """Plain ERC-20 wallet balances on Flare for tokens routed in FLARE_TOKEN_GROUP.
    Catches things like 1.37 WETH(layerzero) sitting in the wallet — not in any protocol."""
    key = f"routed-wallet|{wallet.lower()}"
    hit = _cache_get(key)
    if hit is not None:
        return hit

    rows: List[Dict[str, Any]] = []
    for token_addr, group in FLARE_TOKEN_GROUP.items():
        bal = _u256(token_addr, "balanceOf(address)", ("address",), (wallet,)) or 0
        if bal == 0:
            continue
        dec = _u256(token_addr, "decimals()") or 18
        sym = _str(token_addr, "symbol()") or "?"
        rows.append({
            "token_address": token_addr,
            "symbol": sym,
            "decimals": dec,
            "amount_human": bal / (10 ** dec),
            "group": group,
        })
    _cache_put(key, rows)
    return rows


def fetch_sparkdex_lp_positions(wallet: str) -> List[Dict[str, Any]]:
    """Uniswap-v3-style LP NFTs held by wallet, with current amount0/amount1 computed
    from the pool's current sqrtPriceX96 and the position's tick range."""
    key = f"sparkdex|{wallet.lower()}"
    hit = _cache_get(key)
    if hit is not None:
        return hit

    n = _u256(SPARKDEX_NPM, "balanceOf(address)", ("address",), (wallet,)) or 0
    if n == 0:
        _cache_put(key, [])
        return []

    pos_types = [
        "uint96", "address", "address", "address", "uint24", "int24", "int24",
        "uint128", "uint256", "uint256", "uint128", "uint128",
    ]
    Q96 = 2 ** 96

    def _sqrt_at_tick(t: int) -> int:
        return int((1.0001 ** (t / 2)) * Q96)

    rows: List[Dict[str, Any]] = []
    for i in range(n):
        tid = _u256(
            SPARKDEX_NPM, "tokenOfOwnerByIndex(address,uint256)", ("address", "uint256"), (wallet, i),
        )
        if tid is None:
            continue
        raw = _eth_call_soft(
            FLARE_RPC_URL, SPARKDEX_NPM, _encode_call("positions(uint256)", ("uint256",), (tid,)),
        )
        if not raw or len(raw) < 384:
            continue
        vals = decode(pos_types, raw)
        _, _, t0, t1, fee, tick_l, tick_u, liq, _, _, owed0, owed1 = vals
        t0 = "0x" + bytes(t0)[-20:].hex() if isinstance(t0, (bytes, bytearray)) else t0
        t1 = "0x" + bytes(t1)[-20:].hex() if isinstance(t1, (bytes, bytearray)) else t1
        # Drop LPs where neither token is routable (filters spam/scam pairs).
        if t0.lower() not in FLARE_TOKEN_GROUP and t1.lower() not in FLARE_TOKEN_GROUP:
            continue
        # Drop fully-withdrawn LP NFTs (zero liquidity and zero uncollected fees).
        if liq == 0 and int(owed0) == 0 and int(owed1) == 0:
            continue

        t0_sym = _str(t0, "symbol()") or "?"
        t1_sym = _str(t1, "symbol()") or "?"
        t0_dec = _u256(t0, "decimals()") or 18
        t1_dec = _u256(t1, "decimals()") or 18

        pool = _addr(
            SPARKDEX_FACTORY, "getPool(address,address,uint24)",
            ("address", "address", "uint24"), (t0, t1, fee),
        )
        s0 = _eth_call_soft(FLARE_RPC_URL, pool, _encode_call("slot0()", (), ()))
        if not s0 or len(s0) < 64:
            continue
        sqrt_x96 = int.from_bytes(s0[0:32], "big")
        cur_tick = int.from_bytes(s0[32:64], "big", signed=True)

        sq_a = _sqrt_at_tick(tick_l)
        sq_b = _sqrt_at_tick(tick_u)
        if sqrt_x96 <= sq_a:
            amt0 = liq * (sq_b - sq_a) // (sq_a * sq_b // Q96)
            amt1 = 0
        elif sqrt_x96 < sq_b:
            amt0 = liq * (sq_b - sqrt_x96) // (sqrt_x96 * sq_b // Q96)
            amt1 = liq * (sqrt_x96 - sq_a) // Q96
        else:
            amt0 = 0
            amt1 = liq * (sq_b - sq_a) // Q96

        rows.append({
            "tokenId": tid,
            "pool": pool,
            "fee": fee,
            "current_tick": cur_tick,
            "token0": t0.lower(),
            "token0_symbol": t0_sym,
            "token0_decimals": t0_dec,
            "amount0_human": (amt0 + owed0) / (10 ** t0_dec),
            "token1": t1.lower(),
            "token1_symbol": t1_sym,
            "token1_decimals": t1_dec,
            "amount1_human": (amt1 + owed1) / (10 ** t1_dec),
        })
    _cache_put(key, rows)
    return rows


def fetch_flare_evaluations_rows(
    wallet: str,
    rflr_locked_discount: float = DEFAULT_RFLR_LOCKED_DISCOUNT,
    flr_rewards_group: str = "eth",
) -> Tuple[List[Dict[str, Any]], Optional[str]]:
    """Combined Kinetic + SparkDEX rows in Evaluations row shape, pre-denominated in the
    target group's anchor unit (ETH or USDC). Each row carries `_group` for routing."""
    if not FLARE_RPC_URL:
        return [], "FLARE_RPC_URL not set"
    try:
        with ThreadPoolExecutor(max_workers=4) as pool:
            f_k = pool.submit(fetch_kinetic_positions, wallet)
            f_s = pool.submit(fetch_sparkdex_lp_positions, wallet)
            f_f = pool.submit(fetch_flr_balances, wallet)
            f_w = pool.submit(fetch_routed_wallet_balances, wallet)
            kinetic = f_k.result()
            sparkdex = f_s.result()
            flr_balances = f_f.result()
            wallet_balances = f_w.result()
    except Exception as e:
        return [], f"Flare RPC error: {e}"

    rows: List[Dict[str, Any]] = []

    # Plain wallet balances on routed ETH/USDC-equivalent Flare tokens (e.g. WETH(layerzero),
    # flrETH, USDC.e). 1:1 in their anchor unit.
    for wb in wallet_balances:
        anchor_unit = "ETH" if wb["group"] == "eth" else "USDC"
        rows.append({
            "source": "Wallet",
            "vault": f"flare-wallet:{wb['token_address']}",
            "share_token": f"flare-wallet:{wb['token_address']}",
            "holder": wallet,
            "strategy_name": f"{wb['symbol']} balance (Flare)",
            "asset_symbol": anchor_unit,
            "asset_address": "",
            "assets_human": wb["amount_human"],
            "chain": "flare",
            "_group": wb["group"],
        })

    # FLR-denominated balances (WFLR / sFLR / rFLR). Priced via CoinGecko FLR/USD and emitted
    # with value_usd set — _to_anchor_units will divide by anchor (WETH) USD price to land
    # them in ETH-equivalent units for the ETH portfolio total.
    if flr_balances:
        flr_usd = _fetch_flr_usd_price()
        for b in flr_balances:
            label = f"{b['symbol']} balance (Flare)"
            breakdown = None
            # rFLR uses the per-wallet locked-discount multiplier; WFLR/sFLR count at 1.0x.
            if b["symbol"] == "rFLR" and b.get("total_human") is not None:
                claim = float(b.get("claimable_human") or 0)
                locked = float(b.get("locked_human") or 0)
                amt = claim + locked * float(rflr_locked_discount)
                if amt <= 0:
                    continue
                disc_pct = int(round(rflr_locked_discount * 100))
                label = "rFLR rewards (Flare)"
                breakdown = (
                    f"Claimable {claim:,.2f} FLR (x1.0) · "
                    f"Locked {locked:,.2f} FLR (x{rflr_locked_discount:.2f}) · "
                    f"Total allocated {b.get('total_human', 0):,.2f} FLR · "
                    f"Valued at {amt:,.2f} FLR ({disc_pct}% on locked)"
                )
            else:
                amt = float(b.get("flr_human") or 0)
                if amt <= 0:
                    continue
            usd = amt * flr_usd if flr_usd else None
            row = {
                "source": "Flare",
                "vault": f"flare-flr:{b['symbol'].lower()}:{wallet.lower()}",
                "share_token": f"flare-flr:{b['symbol'].lower()}:{wallet.lower()}",
                "holder": wallet,
                "strategy_name": label,
                "asset_symbol": b["symbol"],
                "asset_address": "",
                "assets_human": amt,
                "value_usd": usd,
                "chain": "flare",
                "_group": flr_rewards_group,
            }
            if breakdown:
                row["rewards_breakdown"] = breakdown
            rows.append(row)

    # Kinetic: one row per market, net = supply - borrow, denominated in anchor unit.
    for k in kinetic:
        und = k["underlying_address"]
        group = FLARE_TOKEN_GROUP.get(und)
        if not group:
            continue
        anchor_unit = "ETH" if group == "eth" else "USDC"
        rows.append({
            "source": "Kinetic",
            "vault": f"flare-kinetic:{k['kToken'].lower()}",
            "share_token": f"flare-kinetic:{k['kToken'].lower()}",
            "holder": wallet,
            "strategy_name": f"Kinetic {k['underlying_symbol']} supply (Flare)",
            "asset_symbol": anchor_unit,
            "asset_address": "",
            "assets_human": k["net_human"],
            "chain": "flare",
            "_group": group,
            "rewards_breakdown": f"Supply {k['supply_human']:,.4f} {k['underlying_symbol']}"
                                  + (f" · Borrow {k['borrow_human']:,.4f} {k['underlying_symbol']}"
                                     if k["borrow_human"] > 0 else ""),
        })

    # SparkDEX: one row per LP NFT, denominated in the group's anchor token.
    # Inside the pair, the anchor proxy (WETH for ETH, USDC.e for USDC) counts 1:1; the
    # other leg is priced via the pool's current tick (1.0001^tick = token1/token0 ratio,
    # adjusted for decimal disparity). This properly accounts for e.g. flrETH trading at a
    # premium to WETH.
    for sp in sparkdex:
        g0 = FLARE_TOKEN_GROUP.get(sp["token0"])
        g1 = FLARE_TOKEN_GROUP.get(sp["token1"])
        if not (g0 and g1 and g0 == g1):
            # Mixed-group LPs (e.g. WETH/USDC.e) and any unrouted-pair LPs are dropped.
            continue
        group = g0
        anchor_token = GROUP_ANCHOR_TOKEN.get(group)
        anchor_unit = "ETH" if group == "eth" else "USDC"
        dec_diff = sp["token0_decimals"] - sp["token1_decimals"]
        # price_token1_per_token0 in human units: how many token1_human per 1 token0_human
        try:
            price_t1_per_t0 = (1.0001 ** sp["current_tick"]) * (10 ** dec_diff)
        except OverflowError:
            price_t1_per_t0 = None

        if sp["token0"] == anchor_token and price_t1_per_t0:
            # token0 is anchor; convert token1 → anchor
            t1_in_anchor = sp["amount1_human"] / price_t1_per_t0 if price_t1_per_t0 > 0 else 0
            total = sp["amount0_human"] + t1_in_anchor
        elif sp["token1"] == anchor_token and price_t1_per_t0:
            # token1 is anchor; convert token0 → anchor
            t0_in_anchor = sp["amount0_human"] * price_t1_per_t0
            total = sp["amount1_human"] + t0_in_anchor
        else:
            # Neither token is the canonical anchor — fall back to direct sum (1:1).
            total = sp["amount0_human"] + sp["amount1_human"]
        rows.append({
            "source": "SparkDEX",
            "vault": f"flare-sparkdex:{sp['tokenId']}",
            "share_token": f"flare-sparkdex:{sp['tokenId']}",
            "holder": wallet,
            "strategy_name": f"SparkDEX LP {sp['token0_symbol']}/{sp['token1_symbol']} (NFT #{sp['tokenId']})",
            "asset_symbol": anchor_unit,
            "asset_address": "",
            "assets_human": total,
            "chain": "flare",
            "_group": group,
            "rewards_breakdown": f"{sp['amount0_human']:,.4f} {sp['token0_symbol']} + {sp['amount1_human']:,.4f} {sp['token1_symbol']}",
        })

    return rows, None
