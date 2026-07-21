#!/usr/bin/env python3
"""
Morpho USDC Markets Web Dashboard
Simple Flask frontend for displaying market data
"""

from flask import Flask, Response, jsonify, redirect, render_template, request, url_for

import csv
import json
import os
import tempfile
import threading
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from morpho_portfolio import (
    USDC_ETHEREUM,
    _avg_supply_apy_in_window,
    build_usdc_markets_browse,
    fetch_historical_supply_apy_by_market,
    fetch_listed_candidates,
    get_portfolio_page_context,
)
from vault_positions import get_vaults_page_context
from evaluations import capture_snapshot, get_evaluations_page_context

OPTIMIZATION_STATE_PATH = "/tmp/morpho_optimization_state.json"
_optimization_lock = threading.Lock()


def _empty_optimization_state() -> Dict[str, Any]:
    return {"selected": []}


def _normalize_selected(raw: Any) -> List[Dict[str, Any]]:
    if not isinstance(raw, list):
        return []
    clean: List[Dict[str, Any]] = []
    for row in raw:
        if not isinstance(row, dict):
            continue
        uk = row.get("uniqueKey")
        if not uk:
            continue
        try:
            w = float(row.get("weight_pct") or 0)
        except (TypeError, ValueError):
            w = 0.0
        clean.append({"uniqueKey": str(uk), "weight_pct": max(0.0, w)})
    return clean


def _read_state_file() -> Dict[str, Any]:
    """Caller must hold _optimization_lock."""
    if not os.path.exists(OPTIMIZATION_STATE_PATH):
        return {"by_address": {}}
    try:
        with open(OPTIMIZATION_STATE_PATH, "r") as f:
            data = json.load(f)
    except (OSError, json.JSONDecodeError):
        return {"by_address": {}}
    if not isinstance(data, dict) or not isinstance(data.get("by_address"), dict):
        return {"by_address": {}}
    return data


def _write_state_file(data: Dict[str, Any]) -> None:
    """Caller must hold _optimization_lock."""
    fd, tmp_path = tempfile.mkstemp(prefix="morpho_opt_", dir="/tmp")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(data, f)
        os.replace(tmp_path, OPTIMIZATION_STATE_PATH)
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def _load_optimization_state(address: str) -> Dict[str, Any]:
    a = (address or "").strip().lower()
    if not a:
        return _empty_optimization_state()
    with _optimization_lock:
        store = _read_state_file()
    entry = store.get("by_address", {}).get(a)
    if not isinstance(entry, dict):
        return _empty_optimization_state()
    return {"selected": _normalize_selected(entry.get("selected"))}


def _save_optimization_state(address: str, state: Dict[str, Any]) -> None:
    a = (address or "").strip().lower()
    if not a:
        return
    with _optimization_lock:
        store = _read_state_file()
        store.setdefault("by_address", {})[a] = {
            "selected": _normalize_selected(state.get("selected")),
        }
        _write_state_file(store)

DEFAULT_PORTFOLIO_ADDRESS = "0x4c1b607cb6e1df0541368fda667ab673cd0602fe"

# Preset lending portfolios (Ethereum); switch via portfolio page dropdown.
PORTFOLIO_VAULTS: List[Dict[str, str]] = [
    {
        "address": "0xc2a119ea6de75e4b1451330321cb2474eb8d82d4",
        "label": "Tesseract & TAU",
    },
    {
        "address": "0xc825779C89120eeEf746C51130B362478E181d39",
        "label": "Tesseract LO Vault",
    },
    {
        "address": "0x4c1b607cb6e1df0541368fda667ab673cd0602fe",
        "label": "21S Test",
    },
    {
        "address": "0x301035611b11338fb75260a9957633903f97e7b1",
        "label": "21S Test2",
    },
    {
        "address": "0x81f775b7634789c428fa89c635a40cfb0fe14479",
        "label": "21S Test3",
    },
]


def _portfolio_preset_for_address(addr: str) -> Optional[Dict[str, str]]:
    a = (addr or "").strip().lower()
    for v in PORTFOLIO_VAULTS:
        if v["address"].lower() == a:
            return v
    return None


def _attach_portfolio_vault_context(ctx: Dict[str, Any], addr: str) -> None:
    ctx["portfolio_vaults"] = PORTFOLIO_VAULTS
    tracked = str(ctx.get("tracked_address") or addr).strip()
    ctx["portfolio_preset_match"] = _portfolio_preset_for_address(tracked)


def _attach_optimization_context(ctx: Dict[str, Any]) -> None:
    addr = str(ctx.get("tracked_address") or "").strip()
    state = _load_optimization_state(addr)
    by_uk = {m["uniqueKey"].lower(): m for m in (ctx.get("usdc_markets") or [])}
    rows: List[Dict[str, Any]] = []
    total_w = 0.0
    for sel in state["selected"]:
        uk = sel["uniqueKey"]
        w = float(sel.get("weight_pct") or 0)
        total_w += w
        m = by_uk.get(uk.lower())
        if m:
            rows.append({
                "uniqueKey": uk,
                "collateralSymbol": m["collateralSymbol"],
                "loanSymbol": m["loanSymbol"],
                "supplyApy": m["supplyApy"],
                "liquidityAssetsUsd": m["liquidityAssetsUsd"],
                "liquidityUsdc": m["liquidityUsdc"],
                "appUrl": m["appUrl"],
                "weight_pct": w,
                "resolved": True,
            })
        else:
            rows.append({
                "uniqueKey": uk,
                "collateralSymbol": "?",
                "loanSymbol": "?",
                "supplyApy": None,
                "liquidityAssetsUsd": None,
                "liquidityUsdc": None,
                "appUrl": "",
                "weight_pct": w,
                "resolved": False,
            })
    ctx["optimization_rows"] = rows
    ctx["optimization_total_weight"] = total_w


def load_csv_data(file_path: str = "usdc_markets.csv") -> List[Dict[str, Any]]:
    """Load data from CSV file."""
    markets = []
    
    if not os.path.exists(file_path):
        return markets
    
    try:
        with open(file_path, 'r', encoding='utf-8') as csvfile:
            reader = csv.DictReader(csvfile)
            for row in reader:
                # Convert numeric fields
                try:
                    row['supplyApy'] = float(row['supplyApy']) if row['supplyApy'] else 0.0
                    row['borrowApy'] = float(row['borrowApy']) if row['borrowApy'] else 0.0
                    row['utilization'] = float(row['utilization']) if row['utilization'] else 0.0
                    row['supplyAssetsUsd'] = float(row['supplyAssetsUsd']) if row['supplyAssetsUsd'] else 0.0
                    row['borrowAssetsUsd'] = float(row['borrowAssetsUsd']) if row['borrowAssetsUsd'] else 0.0
                    row['tvlUsd'] = float(row['tvlUsd']) if row['tvlUsd'] else 0.0
                    
                    # Filter out outlier markets with extremely high APY (>50% or >0.5 in decimal)
                    if row['supplyApy'] > 0.5 or row['borrowApy'] > 0.5:
                        continue
                        
                except (ValueError, TypeError):
                    # Skip rows with invalid data
                    continue
                markets.append(row)
                
    except Exception as e:
        print(f"Error reading CSV: {e}")
    
    return markets


def calculate_metrics(markets: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Calculate key metrics from market data."""
    if not markets:
        return {}
    
    # Calculate averages
    total_supply_apy = sum(market['supplyApy'] for market in markets)
    total_borrow_apy = sum(market['borrowApy'] for market in markets)
    total_utilization = sum(market['utilization'] for market in markets)
    
    avg_supply_apy = total_supply_apy / len(markets)
    avg_borrow_apy = total_borrow_apy / len(markets)
    avg_utilization = total_utilization / len(markets)
    
    # Calculate totals
    total_supply_assets = sum(market['supplyAssetsUsd'] for market in markets)
    total_borrow_assets = sum(market['borrowAssetsUsd'] for market in markets)
    total_tvl = sum(market['tvlUsd'] for market in markets)
    
    return {
        'market_count': len(markets),
        'avg_supply_apy': avg_supply_apy * 100,  # Convert to percentage
        'avg_borrow_apy': avg_borrow_apy * 100,  # Convert to percentage
        'avg_utilization': avg_utilization * 100,  # Convert to percentage
        'total_supply_assets': total_supply_assets,
        'total_borrow_assets': total_borrow_assets,
        'total_tvl': total_tvl
    }


def format_currency(amount: float) -> str:
    """Format USD amounts with appropriate suffixes."""
    if amount >= 1e9:
        return f"${amount/1e9:.2f}B"
    elif amount >= 1e6:
        return f"${amount/1e6:.2f}M"
    elif amount >= 1e3:
        return f"${amount/1e3:.2f}K"
    else:
        return f"${amount:.2f}"


app = Flask(__name__)


def _start_evaluations_scheduler() -> None:
    """Daily snapshot at 00:00:00 UTC.

    Both gunicorn workers instantiate this; capture_snapshot is idempotent per UTC date,
    so only the first worker to fire writes — others observe already_captured and no-op.
    Disable with EVALUATIONS_SCHEDULER=0.
    """
    if (os.environ.get("EVALUATIONS_SCHEDULER") or "1").strip() == "0":
        return
    try:
        from apscheduler.schedulers.background import BackgroundScheduler
        from apscheduler.triggers.cron import CronTrigger
    except ImportError:
        print("[evaluations] APScheduler not installed; daily snapshots disabled.")
        return

    scheduler = BackgroundScheduler(timezone="UTC", daemon=True)
    scheduler.add_job(
        capture_snapshot,
        CronTrigger(hour=0, minute=0, second=0, timezone="UTC"),
        id="evaluations_daily_snapshot",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
        misfire_grace_time=3600,
    )
    scheduler.start()
    app.config["EVALUATIONS_SCHEDULER"] = scheduler


_start_evaluations_scheduler()


@app.route('/')
def index():
    """Main dashboard page."""
    morpho_markets = load_csv_data()
    morpho_metrics = calculate_metrics(morpho_markets)

    if morpho_metrics:
        morpho_metrics['total_supply_assets_formatted'] = format_currency(morpho_metrics['total_supply_assets'])
        morpho_metrics['total_borrow_assets_formatted'] = format_currency(morpho_metrics['total_borrow_assets'])
        morpho_metrics['total_tvl_formatted'] = format_currency(morpho_metrics['total_tvl'])

    # Aave V3 Ethereum USDC supply rate — shown alongside the Morpho markets for
    # comparison. On-chain read (cached 120s inside aave.py), so extra load is trivial.
    from aave import fetch_aave_v3_supply_rate
    aave_apr, aave_apy, aave_err = fetch_aave_v3_supply_rate("USDC")

    return render_template(
        'index.html',
        morpho_markets=morpho_markets,
        morpho_metrics=morpho_metrics,
        aave_usdc_apr=aave_apr,
        aave_usdc_apy=aave_apy,
        aave_usdc_err=aave_err,
    )


@app.route("/portfolio")
def portfolio_legacy_redirect():
    return redirect(url_for("portfolio", **request.args), code=301)


@app.route("/lo")
def portfolio():
    """Morpho + Spark portfolio view and prioritized USDC markets for a wallet or contract."""
    addr = (
        request.args.get("address")
        or os.environ.get("MORPHO_PORTFOLIO_ADDRESS")
        or DEFAULT_PORTFOLIO_ADDRESS
    ).strip()
    try:
        ctx = get_portfolio_page_context(addr)
        ctx["load_error"] = None
    except Exception as e:
        ctx = {
            "tracked_address": addr,
            "user_found": False,
            "positions": [],
            "vault_positions": [],
            "metrics": {
                "position_count": 0,
                "vault_count": 0,
                "total_supply_usd": 0.0,
                "weighted_supply_apy_pct": None,
            },
            "usdc_markets": [],
            "candidates_error": None,
            "history_error": None,
            "spark_positions": [],
            "spark_error": None,
            "load_error": str(e),
        }
    _attach_portfolio_vault_context(ctx, addr)
    _attach_optimization_context(ctx)
    return render_template("portfolio.html", **ctx)


def _addr_from_payload(payload: Dict[str, Any]) -> str:
    return (payload.get("address") or "").strip()


@app.route("/lo/optimization/add", methods=["POST"])
def lo_optimization_add():
    payload = request.get_json(silent=True) or {}
    uk = (payload.get("uniqueKey") or "").strip()
    addr = _addr_from_payload(payload)
    if not uk or not addr:
        return jsonify({"ok": False, "error": "uniqueKey and address required"}), 400
    state = _load_optimization_state(addr)
    selected = state["selected"]
    if not any(s["uniqueKey"].lower() == uk.lower() for s in selected):
        selected.append({"uniqueKey": uk, "weight_pct": 0.0})
        _save_optimization_state(addr, {"selected": selected})
    return jsonify({"ok": True, "selected": selected})


@app.route("/lo/optimization/remove", methods=["POST"])
def lo_optimization_remove():
    payload = request.get_json(silent=True) or {}
    uk = (payload.get("uniqueKey") or "").strip()
    addr = _addr_from_payload(payload)
    if not uk or not addr:
        return jsonify({"ok": False, "error": "uniqueKey and address required"}), 400
    state = _load_optimization_state(addr)
    selected = [s for s in state["selected"] if s["uniqueKey"].lower() != uk.lower()]
    _save_optimization_state(addr, {"selected": selected})
    return jsonify({"ok": True, "selected": selected})


@app.route("/lo/optimization/weights", methods=["POST"])
def lo_optimization_weights():
    payload = request.get_json(silent=True) or {}
    weights = payload.get("weights")
    addr = _addr_from_payload(payload)
    if not isinstance(weights, dict) or not addr:
        return jsonify({"ok": False, "error": "weights map and address required"}), 400
    norm = {str(k).lower(): v for k, v in weights.items()}
    state = _load_optimization_state(addr)
    for s in state["selected"]:
        if s["uniqueKey"].lower() not in norm:
            continue
        try:
            s["weight_pct"] = max(0.0, float(norm[s["uniqueKey"].lower()]))
        except (TypeError, ValueError):
            continue
    _save_optimization_state(addr, state)
    return jsonify({"ok": True, "selected": state["selected"]})


@app.route("/lo/positions/history", methods=["POST"])
def lo_positions_history():
    payload = request.get_json(silent=True) or {}
    raw = payload.get("market_ids") or []
    if not isinstance(raw, list):
        return jsonify({"ok": False, "error": "market_ids list required"}), 400
    mids = [str(m) for m in raw if m]
    if not mids:
        return jsonify({"ok": True, "rows": {}, "history_error": None})
    try:
        series_map, hist_err = fetch_historical_supply_apy_by_market(mids, 1)
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 502
    now_ts = int(time.time())
    rows: Dict[str, Dict[str, Optional[float]]] = {}
    for mid in mids:
        pts = series_map.get(mid, [])
        rows[mid] = {
            "avg3d": _avg_supply_apy_in_window(pts, now_ts, 3),
            "avg7d": _avg_supply_apy_in_window(pts, now_ts, 7),
            "avg30d": _avg_supply_apy_in_window(pts, now_ts, 30),
        }
    return jsonify({"ok": True, "rows": rows, "history_error": hist_err})


@app.route("/lo/optimization/run", methods=["POST"])
def lo_optimization_run():
    payload = request.get_json(silent=True) or {}
    addr = _addr_from_payload(payload)
    if not addr:
        return jsonify({"ok": False, "error": "address required"}), 400
    state = _load_optimization_state(addr)
    selected = state["selected"]
    if not selected:
        return jsonify({
            "ok": True,
            "instant_apy_pct": None,
            "avg3d_apy_pct": None,
            "rows": [],
            "sum_weight_pct": 0.0,
        })

    try:
        candidates = fetch_listed_candidates(1, USDC_ETHEREUM)
    except Exception as e:
        return jsonify({"ok": False, "error": f"fetch markets: {e}"}), 502

    markets = build_usdc_markets_browse(candidates, 1)
    by_uk = {m["uniqueKey"].lower(): m for m in markets}

    rows: List[Dict[str, Any]] = []
    market_ids: List[str] = []
    for s in selected:
        uk = s["uniqueKey"]
        w = float(s.get("weight_pct") or 0)
        m = by_uk.get(uk.lower())
        if not m:
            rows.append({
                "uniqueKey": uk,
                "weight_pct": w,
                "supplyApy": None,
                "avg3d": None,
                "missing": True,
            })
            continue
        market_ids.append(m["marketId"])
        rows.append({
            "uniqueKey": uk,
            "marketId": m["marketId"],
            "weight_pct": w,
            "supplyApy": m["supplyApy"],
            "avg3d": None,
            "missing": False,
        })

    try:
        series_map, hist_err = fetch_historical_supply_apy_by_market(market_ids, 1)
    except Exception as e:
        series_map, hist_err = {}, str(e)
    now_ts = int(time.time())
    for r in rows:
        if r.get("missing"):
            continue
        pts = series_map.get(r["marketId"], [])
        r["avg3d"] = _avg_supply_apy_in_window(pts, now_ts, 3)

    inst_num = inst_den = 0.0
    avg_num = avg_den = 0.0
    total_w = 0.0
    for r in rows:
        w = float(r["weight_pct"])
        total_w += w
        if w <= 0:
            continue
        if r.get("supplyApy") is not None:
            inst_num += w * r["supplyApy"]
            inst_den += w
        if r.get("avg3d") is not None:
            avg_num += w * r["avg3d"]
            avg_den += w
    instant_pct = (inst_num / inst_den * 100.0) if inst_den > 0 else None
    avg3_pct = (avg_num / avg_den * 100.0) if avg_den > 0 else None

    return jsonify({
        "ok": True,
        "instant_apy_pct": instant_pct,
        "avg3d_apy_pct": avg3_pct,
        "rows": rows,
        "sum_weight_pct": total_w,
        "history_error": hist_err,
    })


@app.route("/vaults")
def vaults():
    """ERC4626 vault valuations by category (on-chain via ETH_RPC_URL)."""
    ctx = get_vaults_page_context()
    return render_template("vaults.html", **ctx)


@app.route("/evaluations/refresh", methods=["POST"])
def evaluations_refresh():
    """Force fresh data on every source by busting in-memory caches, then re-render."""
    import aave
    import auto_vault
    import avalanche
    import bitcoin
    import dinero
    import flare
    import ipor
    import kamino
    import merkl
    import monad
    import morpho_portfolio
    import zerion

    zerion._CACHE.clear()
    zerion._PRICE_CACHE.clear()
    merkl._CACHE.clear()
    kamino._CACHE.clear()
    flare._CACHE.clear()
    dinero._CACHE.clear()
    morpho_portfolio._CACHE.clear()
    avalanche._CACHE.clear()
    bitcoin._CACHE.clear()
    ipor._CACHE.clear()
    auto_vault._CACHE.clear()
    aave._CACHE.clear()
    monad._CACHE.clear()
    return redirect(url_for("evaluations"))


@app.route("/evaluations")
def evaluations():
    """Aggregated portfolio evaluations grouped by USDC/ETH/BTC."""
    ctx = get_evaluations_page_context()
    return render_template("evaluations.html", **ctx)


@app.route("/portfolio-overview")
def portfolio_overview():
    """Chain and protocol risk-concentration breakdown, per portfolio group."""
    ctx = get_evaluations_page_context()
    return render_template("portfolio_overview.html", **ctx)


@app.route("/evaluations/export.xlsx")
def evaluations_export():
    """Download all positions as a structured Excel workbook.

    With `?date=YYYY-MM-DD`, downloads the snapshot for that historical day.
    Without any query, downloads the current live state."""
    from evaluations_export import build_evaluations_xlsx
    date_q = (request.args.get("date") or "").strip()
    if date_q:
        from evaluations import get_snapshot_ctx_by_date
        ctx = get_snapshot_ctx_by_date(date_q)
        if not ctx:
            return Response(f"No snapshot found for {date_q}", status=404)
        xlsx_bytes = build_evaluations_xlsx(ctx)
        filename = f"tesseract-evaluations-{date_q}.xlsx"
    else:
        ctx = get_evaluations_page_context()
        xlsx_bytes = build_evaluations_xlsx(ctx)
        filename = f"tesseract-evaluations-{datetime.now(timezone.utc).strftime('%Y%m%d-%H%M')}.xlsx"
    return Response(
        xlsx_bytes,
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.route("/evaluations/daily-tab.xlsx")
def evaluations_daily_tab():
    """Preview the shape of one daily tab (USDC + ETH + BTC stacked in a single sheet
    named by today's UTC date). Same layout the scheduled SharePoint push will use."""
    from evaluations_export import build_daily_tab_xlsx
    ctx = get_evaluations_page_context()
    xlsx_bytes = build_daily_tab_xlsx(ctx)
    date_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    filename = f"tesseract-daily-tab-{date_str}.xlsx"
    return Response(
        xlsx_bytes,
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.route("/evaluations/snapshot", methods=["POST"])
def evaluations_snapshot():
    """Manually trigger a snapshot capture (idempotent per UTC date unless force=1)."""
    force = (request.args.get("force") or request.form.get("force") or "").strip() == "1"
    result = capture_snapshot(force=force)
    return jsonify({"ok": True, **result})


@app.route('/update-data')
def update_data():
    """Update data by running the USDC markets script."""
    try:
        import subprocess
        import sys
        
        # Run the Morpho USDC markets script to update data
        morpho_result = subprocess.run([
            sys.executable, 'morpho_usdc_markets_to_csv.py',
            '--out', 'usdc_markets.csv'
        ], capture_output=True, text=True, timeout=60)

        if morpho_result.returncode == 0:
            return {'success': True, 'message': 'Morpho data updated successfully'}

        error_msg = f"Morpho error: {morpho_result.stderr.strip()}"
        return {'success': False, 'error': error_msg}
            
    except subprocess.TimeoutExpired:
        return {'success': False, 'error': 'Update timed out'}
    except Exception as e:
        return {'success': False, 'error': str(e)}


if __name__ == '__main__':
    print("Starting Morpho USDC Markets Dashboard...")
    print("Open your browser and go to: http://localhost:8080")
    print("Lending Optimizers view: http://localhost:8080/lo")
    print("Vaults view: http://localhost:8080/vaults")
    print("Evaluations view: http://localhost:8080/evaluations")
    app.run(debug=True, host='0.0.0.0', port=8080)
