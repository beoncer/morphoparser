"""
Excel exporter for the Evaluations page.

Generates a multi-sheet .xlsx with one Summary sheet plus one sheet per group
(USDC / ETH / BTC) listing every position with the same fields the UI shows,
plus the underlying native amount and USD value when available.
"""

from __future__ import annotations

import io
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter


# Tesseract palette
_HEADER_BG = PatternFill("solid", fgColor="1F4ED8")
_HEADER_FG = Font(name="Inter", size=11, bold=True, color="FFFFFF")
_TITLE_FG = Font(name="Inter", size=14, bold=True, color="1F2937")
_SUBTLE = Font(name="Inter", size=10, color="6B7280")
_BODY = Font(name="Inter", size=10, color="1F2937")
_BODY_BOLD = Font(name="Inter", size=10, bold=True, color="1F2937")
_TOTAL_BG = PatternFill("solid", fgColor="EEF2FF")
_ZEBRA_BG = PatternFill("solid", fgColor="F9FAFB")
_BORDER = Border(bottom=Side(style="thin", color="E5E7EB"))

# Columns shared across group sheets
_COLUMNS = [
    ("Source",          "source",                14),
    ("Holder",          "holder",                46),
    ("Chain",           "chain",                 12),
    ("Strategy name",   "strategy_name",         42),
    ("Shares",          "shares_human",          18),
    ("Shares symbol",   "shares_symbol",         18),
    ("Share price",     "share_price",           16),
    ("Native amount",   "native_amount",         18),
    ("Native asset",    "native_symbol",         14),
    ("Anchor amount",   "anchor_amount",         18),
    ("Anchor unit",     "anchor_unit",           12),
    ("USD value",       "value_usd",             16),
    ("Allocation %",    "allocation_pct",        14),
    ("D-1 valuation",           "prior_1d",           18),
    ("1D APY (annualized)",     "realized_apy_1d",    16),
    ("D-7 valuation",           "prior_7d",           18),
    ("7D APY (annualized)",     "realized_apy_7d",    16),
    ("D-30 valuation",          "prior_30d",          18),
    ("30D APY (annualized)",    "realized_apy_30d",   16),
    ("Notes",           "notes",                 50),
]


def _pretty_chain(c: Optional[str]) -> str:
    """Normalize chain string for display (e.g. 'ethereum' → 'Ethereum')."""
    if not c:
        return "Ethereum"
    return c.replace("_", " ").title()


def _row_values(r: Dict[str, Any], unit: str, group_total: Optional[float]) -> Dict[str, Any]:
    """Project an Evaluations row into the column dict our sheet expects."""
    if r.get("error"):
        return {
            "source": r.get("source") or "—",
            "holder": r.get("holder") or "",
            "chain": _pretty_chain(r.get("chain")),
            "strategy_name": f"ERROR: {r['error']}",
            "shares_human": None,
            "shares_symbol": "",
            "share_price": None,
            "native_amount": None,
            "native_symbol": "",
            "anchor_amount": None,
            "anchor_unit": unit,
            "value_usd": None,
            "allocation_pct": None,
            "prior_1d": None,
            "realized_apy_1d": None,
            "prior_7d": None,
            "realized_apy_7d": None,
            "prior_30d": None,
            "realized_apy_30d": None,
            "provenance": "",
            "provenance_url": "",
            "notes": "",
        }
    # `_to_anchor_units` moves the original amount/symbol to assets_native/* when it converts.
    # When it can't convert (no value_usd, no price), the row's amount stays as-is.
    native_amount = r.get("assets_native")
    native_symbol = r.get("assets_native_symbol") or ""
    anchor_amount = r.get("assets_human")
    if native_amount is None:
        # row wasn't converted — anchor_amount IS the native amount
        native_amount = anchor_amount
        native_symbol = r.get("asset_symbol") or ""

    notes_parts: List[str] = []
    fee = r.get("offboarding_fee_pct")
    if fee is not None:
        notes_parts.append(f"Off-boarding fee: −{fee:.2f}%")
    rb = r.get("rewards_breakdown")
    if rb:
        notes_parts.append(f"Tokens: {rb}")

    allocation_pct: Optional[float] = None
    if group_total and anchor_amount is not None:
        try:
            gt = float(group_total)
            if gt > 0:
                allocation_pct = float(anchor_amount) / gt
        except (TypeError, ValueError, ZeroDivisionError):
            allocation_pct = None

    return {
        "source": r.get("source") or "—",
        "holder": r.get("holder") or "",
        "chain": _pretty_chain(r.get("chain")),
        "strategy_name": r.get("strategy_name") or "—",
        "shares_human": r.get("shares_human"),
        "shares_symbol": r.get("shares_symbol") or "",
        "share_price": r.get("share_price"),
        "native_amount": native_amount,
        "native_symbol": native_symbol,
        "anchor_amount": anchor_amount,
        "anchor_unit": unit,
        "value_usd": r.get("value_usd"),
        "allocation_pct": allocation_pct,
        "prior_1d": r.get("prior_1d"),
        "realized_apy_1d": r.get("realized_apy_1d"),
        "prior_7d": r.get("prior_7d"),
        "realized_apy_7d": r.get("realized_apy_7d"),
        "prior_30d": r.get("prior_30d"),
        "realized_apy_30d": r.get("realized_apy_30d"),
        "provenance": r.get("provenance") or "",
        "provenance_url": r.get("provenance_url") or "",
        "notes": " · ".join(notes_parts),
    }


def _write_group_sheet(wb: Workbook, group: Dict[str, Any]) -> None:
    unit = group.get("unit") or "?"
    title = group.get("code") or unit
    ws = wb.create_sheet(title=str(title)[:31])

    # Title / subtitle block
    ws.cell(row=1, column=1, value=group.get("title") or f"{unit} portfolio").font = _TITLE_FG
    ws.cell(row=2, column=1, value=group.get("subtitle") or "").font = _SUBTLE
    total_assets = group.get("total_assets")
    if total_assets is not None:
        ws.cell(row=3, column=1, value=f"Total: {total_assets:,.6f} {unit}").font = _BODY_BOLD
        # Portfolio-level APYs alongside the total
        apy_parts = []
        for label, key in (("1D", "apy_1d"), ("7D", "apy_7d"), ("30D", "apy_30d")):
            v = group.get(key)
            apy_parts.append(f"{label} {v * 100:+.2f}%" if v is not None else f"{label} —")
        ws.cell(row=3, column=4, value=" · ".join(apy_parts)).font = _SUBTLE
    ws.row_dimensions[1].height = 22
    ws.row_dimensions[2].height = 16

    header_row = 5
    for col_idx, (header, _key, width) in enumerate(_COLUMNS, start=1):
        c = ws.cell(row=header_row, column=col_idx, value=header)
        c.font = _HEADER_FG
        c.fill = _HEADER_BG
        c.alignment = Alignment(horizontal="left", vertical="center")
        ws.column_dimensions[get_column_letter(col_idx)].width = width

    # Data rows
    rows = group.get("rows") or []
    for i, r in enumerate(rows):
        proj = _row_values(r, unit, total_assets)
        excel_row = header_row + 1 + i
        zebra = (i % 2 == 1)
        for col_idx, (_, key, _w) in enumerate(_COLUMNS, start=1):
            val = proj[key]
            c = ws.cell(row=excel_row, column=col_idx, value=val)
            c.font = _BODY
            c.border = _BORDER
            if zebra:
                c.fill = _ZEBRA_BG
            if key in ("native_amount", "anchor_amount", "prior_1d", "prior_7d", "prior_30d", "shares_human"):
                c.number_format = "#,##0.00000000"
                c.alignment = Alignment(horizontal="right")
            elif key == "share_price":
                c.number_format = "#,##0.00000000"
                c.alignment = Alignment(horizontal="right")
            elif key == "value_usd":
                c.number_format = '"$"#,##0.00'
                c.alignment = Alignment(horizontal="right")
            elif key == "allocation_pct":
                c.number_format = "0.00%"
                c.alignment = Alignment(horizontal="right")
            elif key in ("realized_apy_1d", "realized_apy_7d", "realized_apy_30d"):
                c.number_format = "+0.00%;-0.00%;—"
                c.alignment = Alignment(horizontal="right")
            elif key == "holder":
                c.font = Font(name="JetBrains Mono", size=9, color="1F2937")
            elif key == "provenance":
                c.alignment = Alignment(wrap_text=True, vertical="top")
                c.font = Font(name="Inter", size=9, color="374151")
            elif key == "provenance_url" and val:
                c.hyperlink = val
                c.font = Font(name="Inter", size=9, color="1F4ED8", underline="single")
                c.alignment = Alignment(vertical="top")
            elif key == "source":
                c.font = _BODY_BOLD

    # Totals row
    if rows:
        total_row = header_row + 1 + len(rows)
        ws.cell(row=total_row, column=1, value="TOTAL").font = _BODY_BOLD
        for col_idx, (_, key, _w) in enumerate(_COLUMNS, start=1):
            c = ws.cell(row=total_row, column=col_idx)
            c.fill = _TOTAL_BG
            if key == "anchor_amount" and total_assets is not None:
                c.value = total_assets
                c.font = _BODY_BOLD
                c.number_format = "#,##0.00000000"
                c.alignment = Alignment(horizontal="right")
            elif key == "anchor_unit":
                c.value = unit
                c.font = _BODY_BOLD
            elif key == "value_usd":
                total_usd = sum(
                    float(_row_values(r, unit, total_assets)["value_usd"] or 0)
                    for r in rows
                    if not r.get("error")
                )
                if total_usd > 0:
                    c.value = total_usd
                    c.font = _BODY_BOLD
                    c.number_format = '"$"#,##0.00'
                    c.alignment = Alignment(horizontal="right")
            elif key == "allocation_pct":
                c.value = 1.0
                c.font = _BODY_BOLD
                c.number_format = "0.00%"
                c.alignment = Alignment(horizontal="right")

    # Freeze title + header
    ws.freeze_panes = f"A{header_row + 1}"


def _write_summary_sheet(wb: Workbook, ctx: Dict[str, Any]) -> None:
    ws = wb.active
    ws.title = "Summary"
    ws.cell(row=1, column=1, value="Tesseract — Portfolio evaluations").font = Font(
        name="Inter", size=16, bold=True, color="1F2937"
    )
    ws.cell(row=2, column=1, value=f"Generated {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S UTC')}").font = _SUBTLE
    snap = ctx.get("last_snapshot_iso")
    if snap:
        ws.cell(row=3, column=1, value=f"Last daily snapshot: {snap}").font = _SUBTLE
    # APY-methodology note — spans the header area so auditors know how the APY columns
    # are computed without needing external context.
    apy_note = (
        "ⓘ  Group-level APY columns are ANNUALIZED: (portfolio_total_now / "
        "portfolio_total_N_days_ago − 1) × 365/N, read from persisted daily snapshots. "
        "Row-level APY columns use the same formula on each row's balance. Skipped when "
        "|APY| > 300% (deposit/withdrawal event to the group or row)."
    )
    ws.cell(row=4, column=1, value=apy_note).font = _SUBTLE

    # Group totals table
    header_row = 6
    headers = ["Group", "Unit", "Total assets", "Positions", "Sum USD",
               "1D APY (annualized)", "7D APY (annualized)", "30D APY (annualized)"]
    widths   = [16,      10,     22,             14,           22,
                20,                    20,                    20]
    for col_idx, (h, w) in enumerate(zip(headers, widths), start=1):
        c = ws.cell(row=header_row, column=col_idx, value=h)
        c.font = _HEADER_FG
        c.fill = _HEADER_BG
        c.alignment = Alignment(horizontal="left", vertical="center")
        ws.column_dimensions[get_column_letter(col_idx)].width = w

    n_cols = len(headers)
    groups = ctx.get("groups") or []
    grand_usd = 0.0
    for i, g in enumerate(groups):
        unit = g.get("unit") or "?"
        rows = g.get("rows") or []
        total_assets = g.get("total_assets")
        total_usd = sum(
            float(_row_values(r, unit, total_assets)["value_usd"] or 0)
            for r in rows
            if not r.get("error")
        )
        grand_usd += total_usd
        excel_row = header_row + 1 + i
        zebra = (i % 2 == 1)
        ws.cell(row=excel_row, column=1, value=g.get("title") or g.get("code")).font = _BODY_BOLD
        ws.cell(row=excel_row, column=2, value=unit).font = _BODY
        c3 = ws.cell(row=excel_row, column=3, value=total_assets)
        c3.number_format = "#,##0.00000000"
        c3.alignment = Alignment(horizontal="right")
        c3.font = _BODY
        ws.cell(row=excel_row, column=4, value=len(rows)).font = _BODY
        c5 = ws.cell(row=excel_row, column=5, value=total_usd if total_usd > 0 else None)
        c5.number_format = '"$"#,##0.00'
        c5.alignment = Alignment(horizontal="right")
        c5.font = _BODY
        # Group-level APYs (1D / 7D / 30D)
        for col, key in ((6, "apy_1d"), (7, "apy_7d"), (8, "apy_30d")):
            v = g.get(key)
            cell = ws.cell(row=excel_row, column=col, value=v if v is not None else None)
            cell.font = _BODY
            if v is not None:
                cell.number_format = "+0.00%;-0.00%;—"
                cell.alignment = Alignment(horizontal="right")
        for col in range(1, n_cols + 1):
            ws.cell(row=excel_row, column=col).border = _BORDER
            if zebra:
                ws.cell(row=excel_row, column=col).fill = _ZEBRA_BG

    # Grand total
    if grand_usd > 0:
        gr = header_row + 1 + len(groups)
        ws.cell(row=gr, column=1, value="GRAND TOTAL (USD)").font = _BODY_BOLD
        for col in range(1, n_cols + 1):
            ws.cell(row=gr, column=col).fill = _TOTAL_BG
        c = ws.cell(row=gr, column=5, value=grand_usd)
        c.font = _BODY_BOLD
        c.number_format = '"$"#,##0.00'
        c.alignment = Alignment(horizontal="right")

    ws.freeze_panes = f"A{header_row + 1}"


def _write_provenance_sheet(wb: Workbook, ctx: Dict[str, Any]) -> None:
    """One sheet listing per-row sourcing detail (Provenance + Verify URL). Kept off the
    main per-group sheets so those stay compact. Auditors flip here to trace any number
    back to its API endpoint / on-chain call / block-explorer verification link."""
    ws = wb.create_sheet(title="Provenance")

    ws.cell(row=1, column=1, value="Provenance — how each balance was fetched").font = Font(
        name="Inter", size=14, bold=True, color="1F2937"
    )
    ws.cell(row=2, column=1, value="For each row: the source, holder, strategy, verify URL, and full provenance text.").font = _SUBTLE

    headers = ["Portfolio", "Source", "Chain", "Holder", "Strategy name", "Verify URL", "Provenance"]
    widths  = [10,          14,       12,       46,       42,              50,           100]
    header_row = 4
    for col_idx, (h, w) in enumerate(zip(headers, widths), start=1):
        c = ws.cell(row=header_row, column=col_idx, value=h)
        c.font = _HEADER_FG
        c.fill = _HEADER_BG
        c.alignment = Alignment(horizontal="left", vertical="center")
        ws.column_dimensions[get_column_letter(col_idx)].width = w

    excel_row = header_row + 1
    for g in ctx.get("groups") or []:
        code = g.get("code") or "?"
        for r in g.get("rows") or []:
            if r.get("error"):
                continue
            values = [
                code,
                r.get("source") or "—",
                _pretty_chain(r.get("chain")),
                r.get("holder") or "",
                r.get("strategy_name") or "—",
                r.get("provenance_url") or "",
                r.get("provenance") or "",
            ]
            for col_idx, val in enumerate(values, start=1):
                c = ws.cell(row=excel_row, column=col_idx, value=val)
                c.font = _BODY
                c.border = _BORDER
                if col_idx == 4:  # Holder — monospaced
                    c.font = Font(name="JetBrains Mono", size=9, color="1F2937")
                elif col_idx == 6 and val:  # Verify URL as clickable hyperlink
                    c.hyperlink = val
                    c.font = Font(name="Inter", size=9, color="1F4ED8", underline="single")
                elif col_idx == 7:  # Provenance — wrap for readability
                    c.alignment = Alignment(wrap_text=True, vertical="top")
                    c.font = Font(name="Inter", size=9, color="374151")
            excel_row += 1

    ws.freeze_panes = f"A{header_row + 1}"


def build_evaluations_xlsx(ctx: Dict[str, Any]) -> bytes:
    """Returns an .xlsx file as raw bytes for direct HTTP response."""
    wb = Workbook()
    _write_summary_sheet(wb, ctx)
    for g in ctx.get("groups") or []:
        _write_group_sheet(wb, g)
    _write_provenance_sheet(wb, ctx)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


# Columns for the combined daily tab — same shape as the per-group sheets, plus a leading
# "Portfolio" column so USDC/ETH/BTC rows are distinguishable when stacked in one sheet.
_DAILY_TAB_COLUMNS = [
    ("Portfolio",       "portfolio",             10),
    ("Source",          "source",                14),
    ("Holder",          "holder",                46),
    ("Chain",           "chain",                 12),
    ("Strategy name",   "strategy_name",         42),
    ("Shares",          "shares_human",          18),
    ("Shares symbol",   "shares_symbol",         18),
    ("Share price",     "share_price",           16),
    ("Native amount",   "native_amount",         18),
    ("Native asset",    "native_symbol",         14),
    ("Anchor amount",   "anchor_amount",         18),
    ("Anchor unit",     "anchor_unit",           12),
    ("USD value",       "value_usd",             16),
    ("Allocation %",    "allocation_pct",        14),
    ("D-1 valuation",           "prior_1d",           18),
    ("1D APY (annualized)",     "realized_apy_1d",    16),
    ("D-7 valuation",           "prior_7d",           18),
    ("7D APY (annualized)",     "realized_apy_7d",    16),
    ("D-30 valuation",          "prior_30d",          18),
    ("30D APY (annualized)",    "realized_apy_30d",   16),
    ("Notes",           "notes",                 50),
]


def _write_daily_tab(wb: Workbook, ctx: Dict[str, Any], sheet_name: str) -> None:
    """One worksheet with USDC + ETH + BTC rows stacked, each portfolio in its own
    section with a header + total row. Designed to be the daily tab appended into a
    running SharePoint workbook."""
    ws = wb.create_sheet(title=sheet_name[:31])

    ws.cell(row=1, column=1, value=f"Tesseract portfolio evaluations — {sheet_name}").font = _TITLE_FG
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    ws.cell(row=2, column=1, value=f"Captured {now_iso}").font = _SUBTLE

    # Column widths (applied once at the top of the sheet).
    for col_idx, (_h, _k, w) in enumerate(_DAILY_TAB_COLUMNS, start=1):
        ws.column_dimensions[get_column_letter(col_idx)].width = w

    excel_row = 4  # first section header goes here
    for g in ctx.get("groups") or []:
        unit = g.get("unit") or "?"
        total_assets = g.get("total_assets")
        rows = g.get("rows") or []

        # Section title row (portfolio total + 1D/7D/30D APYs)
        apy_bits = []
        for label, key in (("1D", "apy_1d"), ("7D", "apy_7d"), ("30D", "apy_30d")):
            v = g.get(key)
            apy_bits.append(f"{label} {v * 100:+.2f}%" if v is not None else f"{label} —")
        title_cell = ws.cell(
            row=excel_row, column=1,
            value=f"{g.get('title') or g.get('code')} — Total: "
                  f"{(total_assets or 0):,.6f} {unit}   ({' · '.join(apy_bits)})"
        )
        title_cell.font = _BODY_BOLD
        excel_row += 1

        # Column headers
        for col_idx, (header, _k, _w) in enumerate(_DAILY_TAB_COLUMNS, start=1):
            c = ws.cell(row=excel_row, column=col_idx, value=header)
            c.font = _HEADER_FG
            c.fill = _HEADER_BG
            c.alignment = Alignment(horizontal="left", vertical="center")
        excel_row += 1

        # Data rows
        section_total_usd = 0.0
        for i, r in enumerate(rows):
            proj = _row_values(r, unit, total_assets)
            proj["portfolio"] = g.get("code")  # inject Portfolio column value
            zebra = (i % 2 == 1)
            for col_idx, (_h, key, _w) in enumerate(_DAILY_TAB_COLUMNS, start=1):
                val = proj.get(key)
                c = ws.cell(row=excel_row, column=col_idx, value=val)
                c.font = _BODY
                c.border = _BORDER
                if zebra:
                    c.fill = _ZEBRA_BG
                if key in ("native_amount", "anchor_amount", "prior_1d", "prior_7d", "prior_30d", "shares_human", "share_price"):
                    c.number_format = "#,##0.00000000"
                    c.alignment = Alignment(horizontal="right")
                elif key == "value_usd":
                    c.number_format = '"$"#,##0.00'
                    c.alignment = Alignment(horizontal="right")
                elif key == "allocation_pct":
                    c.number_format = "0.00%"
                    c.alignment = Alignment(horizontal="right")
                elif key in ("realized_apy_1d", "realized_apy_7d", "realized_apy_30d"):
                    c.number_format = "+0.00%;-0.00%;—"
                    c.alignment = Alignment(horizontal="right")
                elif key == "holder":
                    c.font = Font(name="JetBrains Mono", size=9, color="1F2937")
                elif key == "provenance":
                    c.alignment = Alignment(wrap_text=True, vertical="top")
                    c.font = Font(name="Inter", size=9, color="374151")
                elif key == "provenance_url" and val:
                    c.hyperlink = val
                    c.font = Font(name="Inter", size=9, color="1F4ED8", underline="single")
                    c.alignment = Alignment(vertical="top")
                elif key in ("portfolio", "source"):
                    c.font = _BODY_BOLD
            if not r.get("error"):
                try:
                    section_total_usd += float(proj.get("value_usd") or 0)
                except (TypeError, ValueError):
                    pass
            excel_row += 1

        # Section total row
        if rows:
            for col_idx, (_h, key, _w) in enumerate(_DAILY_TAB_COLUMNS, start=1):
                c = ws.cell(row=excel_row, column=col_idx)
                c.fill = _TOTAL_BG
                if col_idx == 1:
                    c.value = f"{g.get('code')} TOTAL"
                    c.font = _BODY_BOLD
                elif key == "anchor_amount" and total_assets is not None:
                    c.value = total_assets
                    c.font = _BODY_BOLD
                    c.number_format = "#,##0.00000000"
                    c.alignment = Alignment(horizontal="right")
                elif key == "anchor_unit":
                    c.value = unit
                    c.font = _BODY_BOLD
                elif key == "value_usd" and section_total_usd > 0:
                    c.value = section_total_usd
                    c.font = _BODY_BOLD
                    c.number_format = '"$"#,##0.00'
                    c.alignment = Alignment(horizontal="right")
                elif key == "allocation_pct":
                    c.value = 1.0
                    c.font = _BODY_BOLD
                    c.number_format = "0.00%"
                    c.alignment = Alignment(horizontal="right")
            excel_row += 1

        # Spacer row between sections
        excel_row += 1

    ws.freeze_panes = "A4"


def build_daily_tab_xlsx(ctx: Dict[str, Any], date_str: Optional[str] = None) -> bytes:
    """Returns an .xlsx with a single worksheet named `date_str` (defaults to today UTC)
    containing USDC + ETH + BTC rows stacked. This is the shape each daily SharePoint
    tab will take when we merge into the running workbook."""
    if not date_str:
        date_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    wb = Workbook()
    # Remove the default empty sheet so `_write_daily_tab` can create the named one.
    default = wb.active
    wb.remove(default)
    _write_daily_tab(wb, ctx, date_str)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def merge_daily_tab_into_workbook(existing_xlsx: Optional[bytes], ctx: Dict[str, Any], date_str: Optional[str] = None) -> bytes:
    """Load the running SharePoint workbook (if provided), replace-or-add the sheet for
    `date_str`, and return the updated .xlsx bytes ready to upload back to SharePoint.
    Idempotent: re-running for the same date overwrites just that day's tab."""
    from openpyxl import load_workbook
    if not date_str:
        date_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")

    if existing_xlsx:
        wb = load_workbook(io.BytesIO(existing_xlsx))
        # Drop the target sheet if it already exists so we can rebuild it cleanly.
        target = date_str[:31]
        if target in wb.sheetnames:
            wb.remove(wb[target])
    else:
        wb = Workbook()
        wb.remove(wb.active)

    _write_daily_tab(wb, ctx, date_str)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()
