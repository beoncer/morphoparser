"""
Zerion API client: fetch fungible positions for a wallet on a given chain.

Auth is HTTP Basic with the API key as username and an empty password.
Set ZERION_API_KEY in the environment.
"""

from __future__ import annotations

import os
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

import requests

ZERION_BASE = (os.environ.get("ZERION_API_BASE") or "https://api.zerion.io/v1").rstrip("/")
ZERION_TIMEOUT_S = 10.0
_TTL_S = 60.0
_CACHE_LOCK = threading.Lock()
_CACHE: Dict[str, Tuple[float, Optional[List[Dict[str, Any]]]]] = {}


def _api_key() -> Optional[str]:
    k = (os.environ.get("ZERION_API_KEY") or "").strip()
    return k or None


def _impl_for_chain(fungible_info: Dict[str, Any], chain: str) -> Optional[Dict[str, Any]]:
    chain = (chain or "ethereum").lower()
    for impl in (fungible_info or {}).get("implementations") or []:
        if (impl.get("chain_id") or "").lower() == chain:
            return impl
    return None


# Aave V3 aTokens are rebasing supply receipts — their balance is *always* 1:1 with the
# underlying (aEthWBTC has the same economic value as WBTC). But Zerion sometimes reports
# the aToken's USD price from a slightly different source than the underlying's price,
# creating a tiny ratio drift (e.g. 0.21% for aEthWBTC → WBTC) when `_to_anchor_units`
# divides value_usd (numerator uses aToken price) by the anchor price (denominator uses
# underlying price).
#
# Pinning `asset_address` on these rows to the UNDERLYING address forces `_to_anchor_units`
# to use `price_map[underlying]` for the numerator too — so the ratio cancels to exact 1:1.
# Same trick we use for BTC.b / avBTC / sentBTC.
#
# When a new aToken appears in a portfolio, add its (aToken → underlying) mapping here.
A_TOKEN_UNDERLYING: Dict[str, str] = {
    # Aave V3 Ethereum aTokens
    "0x5ee5bf7ae06d1be5997a1a72006fe6c607ec6de8": "0x2260fac5e5542a773aa44fbcfedf7c193bc2c599",  # aEthWBTC → WBTC
    "0x4d5f47fa6a74757f35c14fd3a6ef8e3c9bc514e8": "0xc02aaa39b223fe8d0a0e5c4f27ead9083c756cc2",  # aEthWETH → WETH
    "0x98c23e9d8f34fefb1b7bd6a91b7ff122f4e16f5c": "0xa0b86991c6218b36c1d19d4a2e9eb0ce3606eb48",  # aEthUSDC → USDC
    "0x23878914efe38d27c4d67ab83ed1b93a74d4086a": "0xdac17f958d2ee523a2206206994597c13d831ec7",  # aEthUSDT → USDT
    "0x018008bfb33d285247a21d44e50697654f754e63": "0x6b175474e89094c44da98b954eedeac495271d0f",  # aEthDAI → DAI
    "0x4f5923fc5fd4a93352581b38b7cd26943012decf": "0x4c9edd5852cd905f086c759e8383e09bff1e68b3",  # aEthUSDe → USDe
    "0x0b925ed163218f6662a35e0f0371ac234f9e9371": "0x7f39c581f595b53c5cb19bd0b3f8da6c935e2ca0",  # aEthwstETH → wstETH
}


def _normalize(item: Dict[str, Any], chain: str = "ethereum") -> Optional[Dict[str, Any]]:
    """Reduce a Zerion `data[i]` into the row shape used by the Evaluations page.

    Returns None for positions we can't represent (missing fungible info, no impl on the
    requested chain, etc.).
    """
    attrs = item.get("attributes") or {}
    fi = attrs.get("fungible_info") or {}
    impl = _impl_for_chain(fi, chain)
    if not impl:
        return None
    qty = attrs.get("quantity") or {}
    try:
        amount = float(qty.get("float")) if qty.get("float") is not None else None
    except (TypeError, ValueError):
        amount = None
    value_usd = attrs.get("value")
    share_price = attrs.get("price")
    impl_addr_raw = impl.get("address") or ""
    impl_addr_lower = impl_addr_raw.lower()
    # Pin aToken rows to their underlying so `_to_anchor_units` doesn't apply the tiny
    # Zerion price-source drift between aToken and underlying (see A_TOKEN_UNDERLYING).
    # We must ALSO clear the row's value_usd + share_price (Zerion set them via the
    # aToken price), otherwise `_to_anchor_units` uses value_usd directly and the drift
    # comes right back. With both cleared, Path 2 falls through to the asset_address
    # price lookup — which resolves to the underlying's price, cancelling the ratio.
    asset_address = A_TOKEN_UNDERLYING.get(impl_addr_lower, "")
    if asset_address:
        value_usd = None
        share_price = None
    return {
        "source": "Wallet",
        "vault": impl_addr_lower,
        "vault_native_case": impl_addr_raw,
        "holder": "",  # filled in by caller (Zerion response doesn't repeat the wallet address)
        "share_token": impl_addr_lower,
        "strategy_name": fi.get("name") or fi.get("symbol") or "",
        "vault_name": fi.get("name") or "",
        "symbol": fi.get("symbol") or "",
        "asset_symbol": fi.get("symbol") or "",
        "asset_address": asset_address,
        "shares_human": amount,
        "assets_human": amount,
        "share_price": share_price,
        "share_price_source": "zerion",
        "value_usd": value_usd,
        "position_type": attrs.get("position_type"),
        "protocol": attrs.get("protocol"),
        "chain": chain,
        "vmap": {"apy_net": None, "apy_supply": None, "apy_borrow": None, "apy_dest": None, "latest_hour": None},
        "error": None,
    }


def fetch_wallet_positions(
    address: str,
    chain: str = "ethereum",
    currency: str = "usd",
    include_trash: bool = False,
) -> Tuple[List[Dict[str, Any]], Optional[str]]:
    """Return (positions, error). On any failure, positions is [] and error is a short message."""
    key = _api_key()
    if not key:
        return [], "ZERION_API_KEY not set"
    a_display = (address or "").strip()
    a = a_display.lower()
    if not a:
        return [], "address required"

    cache_key = f"{a}|{chain}|{currency}|{include_trash}"
    now = time.time()
    with _CACHE_LOCK:
        hit = _CACHE.get(cache_key)
        if hit and (now - hit[0]) < _TTL_S:
            return list(hit[1] or []), None

    params = {
        "currency": currency,
        "filter[chain_ids]": chain,
        # Use no_filter: Zerion's only_non_trash filter is stricter than the is_trash flag
        # (it also requires the verified flag). Newer protocol share tokens like IPOR's
        # fusnstETH are not verified yet, so only_non_trash hides them even though they
        # are real positions. Our explicit per-group token allowlist is the gate.
        "filter[trash]": "no_filter",
        "sort": "value",
    }
    url = f"{ZERION_BASE}/wallets/{a_display}/positions/"
    data = None
    delay = 1.0
    last_status = None
    # 6 attempts with exponential backoff capped at 8s, plus Retry-After honored up to 10s.
    # Worst case ≈ 30s total wait, which still fits under the EB 30s gateway when only one
    # or two wallets get throttled (the rest were already served by parallel siblings).
    for attempt in range(6):
        try:
            r = requests.get(url, params=params, auth=(key, ""), timeout=ZERION_TIMEOUT_S,
                             headers={"accept": "application/json"})
        except requests.RequestException as e:
            return [], f"Zerion error: {e}"
        last_status = r.status_code
        if r.status_code == 429:
            wait_hdr = r.headers.get("retry-after")
            try:
                wait_s = float(wait_hdr) if wait_hdr else delay
            except (TypeError, ValueError):
                wait_s = delay
            time.sleep(min(wait_s, 10.0))
            delay = min(delay * 2, 8.0)
            continue
        if r.status_code != 200:
            return [], f"Zerion HTTP {r.status_code}"
        try:
            data = r.json()
        except ValueError as e:
            return [], f"Zerion parse error: {e}"
        break
    if data is None:
        return [], f"Zerion HTTP {last_status or 'unknown'} (retries exhausted)"

    rows: List[Dict[str, Any]] = []
    for item in data.get("data") or []:
        norm = _normalize(item, chain)
        if norm is None:
            continue
        norm["holder"] = a_display
        rows.append(norm)

    # Ethereum: for specific tokens whose Zerion price is unreliable / stale, prefer
    # DeFiLlama's price (which pulls from CoinGecko + on-chain oracles). Only the addresses
    # in ETHEREUM_PRICE_OVERRIDES get the override; everything else uses Zerion's price.
    if (chain or "").lower() == "ethereum" and rows:
        targets = [
            (r.get("vault") or "").lower()
            for r in rows
            if (r.get("vault") or "").lower() in ETHEREUM_PRICE_OVERRIDES
        ]
        # ONCHAIN_RATE_OVERRIDES need the reference token's price from DeFiLlama too.
        rate_addrs = [
            (r.get("vault") or "").lower()
            for r in rows
            if (r.get("vault") or "").lower() in ONCHAIN_RATE_OVERRIDES
        ]
        ref_tokens = [
            ONCHAIN_RATE_OVERRIDES[a]["ref_token"].lower() for a in rate_addrs
        ]
        all_targets = list({*targets, *ref_tokens})
        if all_targets:
            try:
                dl_prices = _defillama_eth_prices(all_targets)
            except Exception:
                dl_prices = {}
            for r in rows:
                a = (r.get("vault") or "").lower()
                # Direct override (Zerion price ↦ DeFiLlama price).
                if a in ETHEREUM_PRICE_OVERRIDES:
                    p = dl_prices.get(a)
                    if p is not None and p > 0:
                        r["share_price"] = p
                        amt = r.get("assets_human")
                        if isinstance(amt, (int, float)):
                            r["value_usd"] = float(amt) * p
                    continue
                # On-chain-rate override — transform the row into "underlying-token" form
                # so `_to_anchor_units` prices it via the same anchor lookup all other rows
                # use (zero drift from mixing DL and Zerion price sources).
                #
                # Two modes:
                #   - `static_rate` set → use it directly (for vaults whose on-chain rate
                #     getters revert, like gtBTC)
                #   - otherwise → call the configured selector on-chain
                #
                # After the override: assets_human is in ref_token units (e.g. WBTC), the
                # original share count is preserved in `assets_native` (respected by
                # `_to_anchor_units`), and `asset_address` points at the anchor so the row
                # converts cleanly in Path 2.
                cfg = ONCHAIN_RATE_OVERRIDES.get(a)
                if cfg:
                    if "static_rate" in cfg:
                        rate_human = float(cfg["static_rate"])
                    else:
                        rate_human = _onchain_rate(cfg["vault"], cfg["rate_data"], cfg["rate_dec"])
                    amt = r.get("assets_human")
                    if rate_human is not None and isinstance(amt, (int, float)):
                        # Preserve the raw share count for the tooltip.
                        r["assets_native"] = float(amt)
                        r["assets_native_symbol"] = r.get("asset_symbol")
                        # Rewrite the row as N ref_token equivalent; downstream anchor
                        # conversion cancels exactly since asset_address = anchor.
                        r["assets_human"] = float(amt) * rate_human
                        r["asset_address"] = cfg["ref_token"].lower()
                        r["value_usd"] = None
                        r["share_price"] = None

    # Solana: Zerion's pricing for niche/PT tokens drifts noticeably from on-DEX truth.
    # Override with Jupiter's aggregator price (Solana's primary DEX pricing source).
    if (chain or "").lower() == "solana" and rows:
        try:
            jup_prices = _solana_jupiter_prices([r.get("vault_native_case") for r in rows])
        except Exception:
            jup_prices = {}
        for r in rows:
            native = r.get("vault_native_case")
            if not native:
                continue
            p = jup_prices.get(native)
            if p is None or p <= 0:
                continue
            r["share_price"] = p
            amt = r.get("assets_human")
            if isinstance(amt, (int, float)):
                r["value_usd"] = float(amt) * p

    with _CACHE_LOCK:
        _CACHE[cache_key] = (now, rows)
    return rows, None


def _onchain_rate(vault_addr: str, call_data: str, rate_decimals: int) -> Optional[float]:
    """Direct eth_call against a vault's custom share-price getter; returns the rate
    as a Python float (e.g. 1.022619 for sentBTC). Returns None on any failure."""
    rpc = (os.environ.get("ETH_RPC_URL") or "https://ethereum.publicnode.com").rstrip("/")
    try:
        r = requests.post(
            rpc,
            json={"jsonrpc": "2.0", "id": 1, "method": "eth_call",
                  "params": [{"to": vault_addr, "data": call_data}, "latest"]},
            timeout=8,
        )
        if r.status_code != 200:
            return None
        res = (r.json() or {}).get("result")
        if not res or res == "0x":
            return None
        raw = int(res, 16)
        return raw / (10 ** rate_decimals)
    except (requests.RequestException, ValueError, TypeError):
        return None


def _defillama_eth_prices(addresses: List[str]) -> Dict[str, float]:
    """USD prices for Ethereum-mainnet contract addresses via DeFiLlama coins API. Returns
    {address_lowercase: usd_price}. DeFiLlama indexes CoinGecko + DEX oracles."""
    seen: List[str] = []
    for a in addresses:
        a = (a or "").lower()
        if a and a not in seen:
            seen.append(a)
    out: Dict[str, float] = {}
    if not seen:
        return out
    ids = ",".join(f"ethereum:{a}" for a in seen)
    try:
        r = requests.get(
            f"https://coins.llama.fi/prices/current/{ids}",
            timeout=8,
            headers={"accept": "application/json"},
        )
    except requests.RequestException:
        return out
    if r.status_code != 200:
        return out
    try:
        data = r.json() or {}
    except ValueError:
        return out
    for key, info in (data.get("coins") or {}).items():
        if not isinstance(info, dict):
            continue
        addr = key.split(":")[-1].lower()
        try:
            p = float(info.get("price"))
        except (TypeError, ValueError):
            continue
        if p > 0:
            out[addr] = p
    return out


def _solana_jupiter_prices(mints: List[Optional[str]]) -> Dict[str, float]:
    """Fetch USD prices for Solana mints from Jupiter's price API. Native-case in/out."""
    seen: List[str] = []
    for m in mints:
        if m and m not in seen:
            seen.append(m)
    out: Dict[str, float] = {}
    for i in range(0, len(seen), 100):
        batch = seen[i:i + 100]
        try:
            r = requests.get(
                "https://lite-api.jup.ag/price/v3",
                params={"ids": ",".join(batch)},
                timeout=8,
                headers={"accept": "application/json"},
            )
        except requests.RequestException:
            continue
        if r.status_code != 200:
            continue
        try:
            data = r.json() or {}
        except ValueError:
            continue
        for addr, info in data.items():
            if not isinstance(info, dict):
                continue
            try:
                p = float(info.get("usdPrice"))
            except (TypeError, ValueError):
                continue
            if p > 0:
                out[addr] = p
    return out


# Ethereum-mainnet contract addresses we treat as belonging to each portfolio group.
# Lowercase. Native ETH on Ethereum uses the zero-address sentinel "0xeeee..." in some APIs;
# Zerion reports the asset id `eth-asset` without an Ethereum implementation, so it's skipped.
ETH_GROUP_TOKENS = {
    # Ethereum
    "0xc02aaa39b223fe8d0a0e5c4f27ead9083c756cc2",  # WETH
    "0xae7ab96520de3a18e5e111b5eaab095312d7fe84",  # stETH
    "0x7f39c581f595b53c5cb19bd0b3f8da6c935e2ca0",  # wstETH
    "0xae78736cd615f374d3085123a210448e74fc6393",  # rETH
    "0xcd5fe23c85820f7b72d0926fc9b05b43e359b7ee",  # weETH
    "0xa1290d69c65a6fe4df752f95823fae25cb99e5a7",  # rsETH
    "0xbe9895146f7af43049ca1c1ae358b0541ea49704",  # cbETH (Ethereum)
    "0xac3e018457b222d93114458476f3e3416abbe38f",  # sfrxETH
    "0xf951e335afb289353dc249e82926178eac7ded78",  # swETH
    "0xa35b1b31ce002fbf2058d22f30f95d405200a15b",  # ETHx
    "0xe72b141df173b999ae7c1adcbf60cc9833ce56a8",  # ETH+ (Reserve Protocol RToken)
    # Base
    "0x4200000000000000000000000000000000000006",  # WETH (Base)
    "0x2ae3f1ec7f1f5012cfeab0185bfc7aa3cf0dec22",  # cbETH (Base)
    "0xb6fe221fe9eef5aba221c348ba20a1bf5e73624c",  # rETH (Base)
    "0xc1cba3fcea344f92d9239c08c0568f6f2f0ee452",  # wstETH (Base)
    "0x04c0599ae5a44757c0af6f9ec3b93da8976c150a",  # weETH (Base)
    # Arbitrum
    "0x82af49447d8a07e3bd95bd0d56f35241523fbab1",  # WETH (Arbitrum)
    "0x5979d7b546e38e414f7e9822514be443a4800529",  # wstETH (Arbitrum)
    "0xec70dcb4a1efa46b8f2d97c310c9c4790ba5ffa8",  # rETH (Arbitrum)
    "0x35751007a407ca6feffe80b3cb397736d2cf4dbe",  # weETH (Arbitrum)
}

# Ethereum tokens whose USD price we prefer to fetch from DeFiLlama (which pulls from
# CoinGecko + other oracles) instead of Zerion's reported price. Used when Zerion is
# missing or unreliable for a specific token. Lowercase addresses.
ETHEREUM_PRICE_OVERRIDES = {
    "0xe72b141df173b999ae7c1adcbf60cc9833ce56a8",  # ETH+ — Reserve Protocol RToken
}

# Vault share tokens whose USD value we compute as (share→asset ratio) × (DeFiLlama price
# of the reference token). Used when the vault doesn't implement standard ERC-4626 but
# exposes a custom rate getter (e.g., Upshift's sentora-BTC), OR when there's no working
# on-chain getter at all and we fall back to a manually-maintained `static_rate`.
#
# Each entry: share_token_address → {
#   "ref_token":    DeFiLlama-priced reference token (e.g. WBTC, WETH)  [required]
#   EITHER:
#     "vault":      actual vault contract that holds the rate getter
#     "rate_data":  raw eth_call data (4-byte selector, no args) returning rate
#     "rate_dec":   decimals of the rate (e.g. 8 for BTC, 18 for ETH)
#   OR:
#     "static_rate": hardcoded rate (asset units per share) — used when no on-chain
#                    getter is available. MUST be updated periodically as the vault
#                    accrues yield. Annotate with last-updated date.
# }
ONCHAIN_RATE_OVERRIDES = {
    # sentBTC (Upshift Sentora-BTC vault). The vault proxy at 0x3cC0D33B exposes two
    # share-rate getters:
    #   - 0x5b1dac60 → "fair" rate (≈ totalAssets/totalSupply) — what Debank / the
    #     Sentora UI show for an open position
    #   - 0x8120b579 → "post-fee" rate — what `previewRedeem(1 share)` would return
    #     after the off-boarding fee in an ERC-4626. ~1.5% lower than fair.
    # We use the fair rate to match the dashboard's expected display (matches Debank's
    # 20.0068 WBTC reading for 19.5617 shares). Rate is 8-dec scaled; multiplied by the
    # DeFiLlama WBTC price gives the per-share USD value.
    "0x89fb90c3d05b360fac8904d8f8e6a63329c47c7f": {
        "vault": "0x3cC0D33B1AEac3d23eA89214b3AC5B4607032167",
        "rate_data": "0x5b1dac60",
        "rate_dec": 8,
        "ref_token": "0x2260fac5e5542a773aa44fbcfedf7c193bc2c599",  # WBTC
    },
    # gtBTC (Gauntlet cbBTC vault). The contract is non-standard — every rate-related
    # selector (asset/totalAssets/convertToAssets/previewRedeem/getRate/...) reverts with
    # custom error 0xc6248746. No DefiLlama/CoinGecko price either. Until Gauntlet exposes
    # a working getter, we use a static rate (cbBTC per share) sourced from Debank's view
    # of the position. UPDATE THIS PERIODICALLY (vault is yield-bearing → rate grows).
    # Last updated 2026-06-04: Debank shows 2.9872 cbBTC for 2.983114 shares → 1.001370.
    "0xeff0ae5b39271b33f448cd408b51dc8aa72a672b": {
        "static_rate": 1.001370,
        "ref_token": "0x2260fac5e5542a773aa44fbcfedf7c193bc2c599",  # WBTC
    },
}

USDC_GROUP_TOKENS = {
    # Ethereum
    "0xa0b86991c6218b36c1d19d4a2e9eb0ce3606eb48",  # USDC
    "0xdac17f958d2ee523a2206206994597c13d831ec7",  # USDT
    "0x6b175474e89094c44da98b954eedeac495271d0f",  # DAI
    "0x4c9edd5852cd905f086c759e8383e09bff1e68b3",  # USDe
    "0x83f20f44975d03b1b09e64809b757c47f942beea",  # sDAI
    "0x8292bb45bf1ee4d140127049757c2e0ff06317ed",  # RLUSD
    # Solana (allowlist is lowercased — same comparator we use elsewhere)
    "epjfwdd5aufqssqem2qn1xzybapc8g4weggkzwytdt1v",  # USDC (Solana)
    "es9vmfrzacermjfrf4h2fyd4kconky11mcce8benwnyb",  # USDT (Solana)
    "3kctcxgt6pp3uzcek8sqnk2kzdq6cqtj9hc3u46jhgbk",  # PT-USX (Solana)
    "6frrzdk5mqargc1tdyoyvnsyrdds1t4pbtohcd6p3tgg",  # USX (Solana)
}

BTC_GROUP_TOKENS = {
    # Ethereum
    "0x2260fac5e5542a773aa44fbcfedf7c193bc2c599",  # WBTC
    "0x18084fba666a33d37592fa2633fd49a74dd93a88",  # tBTC
    "0xcbb7c0000ab88b473b1f5afd9ef808440eed33bf",  # cbBTC
    "0x5ee5bf7ae06d1be5997a1a72006fe6c607ec6de8",  # aEthWBTC (Aave V3 WBTC supply receipt)
    "0x89fb90c3d05b360fac8904d8f8e6a63329c47c7f",  # sentBTC (Sentora BTC, Upshift-curated)
    "0xeff0ae5b39271b33f448cd408b51dc8aa72a672b",  # gtBTC (Gauntlet cbBTC vault — non-standard, no convertToAssets)
    # Avalanche
    "0x152b9d0fdc40c096757f570a51e494bd4b943e50",  # BTC.b (Bitcoin bridged via Avalanche)
    # Solana (lowercased — comparator normalizes)
    "cbbtcf3aa214zxhbiazqwf4122fbybrandfqgw4imij",  # cbBTC (Solana)
}

GROUP_TOKENS = {
    "usdc": USDC_GROUP_TOKENS,
    "eth": ETH_GROUP_TOKENS,
    "btc": BTC_GROUP_TOKENS,
}


# Zerion's `protocol` field is set whenever a token represents a DeFi-protocol position
# (aToken, cToken, vault share, staking receipt, etc.). When the protocol is one we trust
# and the symbol routes cleanly to a group, we include the row without needing its address
# in GROUP_TOKENS — so a new Aave/Compound/Spark/etc. position is picked up automatically.
KNOWN_DEFI_PROTOCOLS = (
    "aave", "compound", "spark", "morpho", "fluid", "euler", "yearn",
    "ipor", "tesseract", "convex", "curve", "frax", "lido", "rocket",
    "ether.fi", "ethena", "renzo", "kelp", "pendle", "balancer", "uniswap",
    "sparkdex", "kinetic", "kamino", "across", "stake", "origin", "puffer",
    "stader", "ankr", "swell", "instadapp", "summer.fi", "sky",
)

# Symbol substrings that route a recognized-protocol position to a group. Substring match
# is intentional: aTokens like "aEthUSDC", "aArbWETH", "stUSDC", "sUSDe", etc. all map.
GROUP_SYMBOL_HINTS: Dict[str, Tuple[str, ...]] = {
    "usdc": ("USDC", "USDT", "DAI", "USDE", "PYUSD", "RLUSD", "GHO", "FDUSD",
             "USD0", "FRAX", "SDAI", "SUSDS", "USDS", "CRVUSD", "LUSD", "PUSD"),
    "eth":  ("WSTETH", "WEETH", "RSETH", "SFRXETH", "FRXETH", "RETH", "STETH",
             "CBETH", "ETHX", "OSETH", "FLRETH", "ETH"),
    "btc":  ("CBBTC", "WBTC", "TBTC", "LBTC", "BTC"),
}


def _protocol_position_group(row: Dict[str, Any]) -> Optional[str]:
    """Returns 'usdc'/'eth'/'btc' if `row` is a Zerion-classified DeFi-protocol position
    whose symbol routes cleanly to a group. Loans (debts) are excluded from positive
    rollups; deposit/staked/wallet/reward types are all welcome."""
    protocol = (row.get("protocol") or "").lower()
    if not protocol or not any(p in protocol for p in KNOWN_DEFI_PROTOCOLS):
        return None
    pos_type = (row.get("position_type") or "").lower()
    if pos_type == "loan":
        return None
    try:
        if float(row.get("value_usd") or 0) < 0.50:
            return None
    except (TypeError, ValueError):
        return None
    sym = (row.get("symbol") or "").upper()
    for grp, hints in GROUP_SYMBOL_HINTS.items():
        if any(h in sym for h in hints):
            return grp
    return None


def positions_for_group(rows: List[Dict[str, Any]], group: str) -> List[Dict[str, Any]]:
    """Allowlist match (explicit token addresses), OR protocol classifier (auto-include
    Zerion-indexed positions for trusted protocols), OR native-currency match (Zerion
    reports native ETH/BNB/etc. with empty `vault`)."""
    allow = GROUP_TOKENS.get(group, set())
    out: List[Dict[str, Any]] = []
    for r in rows:
        addr = (r.get("vault") or "").lower()
        if addr and addr in allow:
            out.append(r)
            continue
        # Native ETH on Ethereum has no contract address; route by symbol.
        if not addr and group == "eth" and (r.get("symbol") or "").upper() == "ETH":
            out.append(r)
            continue
        # Native BTC on Bitcoin has no contract address either — Zerion returns it with
        # symbol "BTC" and empty `vault`. Route to the BTC group.
        if not addr and group == "btc" and (r.get("symbol") or "").upper() == "BTC":
            out.append(r)
            continue
        if _protocol_position_group(r) == group:
            out.append(r)
    return out


_PRICE_TTL_S = 300.0
_PRICE_CACHE_LOCK = threading.Lock()
_PRICE_CACHE: Dict[str, Tuple[float, Optional[float]]] = {}


def fetch_token_price_usd(address: str, chain: str = "ethereum") -> Optional[float]:
    """USD price for an Ethereum-mainnet token contract via Zerion /fungibles/.

    Cached for 5 minutes. Returns None on any failure (no key, network, etc.).
    """
    a = (address or "").strip().lower()
    if not a:
        return None
    key = f"{a}|{chain}"
    now = time.time()
    with _PRICE_CACHE_LOCK:
        hit = _PRICE_CACHE.get(key)
        if hit and (now - hit[0]) < _PRICE_TTL_S:
            return hit[1]

    api_key = _api_key()
    if not api_key:
        return None
    params = {
        "filter[implementation_address]": a,
        "filter[implementation_chain_id]": chain,
        "currency": "usd",
    }
    price: Optional[float] = None
    # Zerion rate-limits /fungibles/ aggressively (~1 req/s); retry on 429 with backoff.
    delay = 0.5
    for attempt in range(4):
        try:
            r = requests.get(
                f"{ZERION_BASE}/fungibles/",
                params=params,
                auth=(api_key, ""),
                timeout=ZERION_TIMEOUT_S,
                headers={"accept": "application/json"},
            )
        except requests.RequestException:
            break
        if r.status_code == 429:
            wait_hdr = r.headers.get("retry-after")
            try:
                wait_s = float(wait_hdr) if wait_hdr else delay
            except (TypeError, ValueError):
                wait_s = delay
            time.sleep(min(wait_s, 3.0))
            delay = min(delay * 2, 3.0)
            continue
        if r.status_code != 200:
            break
        try:
            items = (r.json() or {}).get("data") or []
        except ValueError:
            break
        for it in items:
            md = ((it.get("attributes") or {}).get("market_data")) or {}
            p = md.get("price")
            if p is not None:
                try:
                    price = float(p)
                    break
                except (TypeError, ValueError):
                    continue
        break

    # Only cache successful lookups; failures should be retried on the next call.
    if price is not None:
        with _PRICE_CACHE_LOCK:
            _PRICE_CACHE[key] = (now, price)
    return price
