"""The monitoring sheet page, exports and "sync now" (E7, H5, PV4)."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import Response

from snoozehire.contracts._base import utc_now
from snoozehire.contracts.jobs import LifecycleState, SourceKind

from ..audit import audit
from ..auth import CurrentUser, verify_csrf
from ..context import get_console
from ..export import export_filename, to_csv, to_json, to_xlsx
from ..sheet import (
    SheetFilter,
    counts_by_state,
    funnel,
    matches,
    member_opportunities,
    parked_by_reason,
    row_for,
    sheet_rows,
)
from ..web import flash, is_htmx, render, see_other

__all__ = ["router"]

router = APIRouter(dependencies=[Depends(verify_csrf)])

_FORMATS: dict[str, str] = {
    "csv": "text/csv; charset=utf-8",
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "json": "application/json",
}


@router.get("/sheet")
async def sheet_page(request: Request, principal: CurrentUser) -> Response:
    """The member's monitoring sheet with filters and the funnel (E7)."""
    console = get_console(request)
    flt = SheetFilter.from_query(request.query_params)
    opportunities = await member_opportunities(console.deps.store, principal.member_id)
    rows = [row_for(o) for o in opportunities if matches(o, flt)]
    context: dict[str, object] = {
        "rows": rows,
        "filter": flt,
        "export_query": flt.to_query(),
        "total": len(opportunities),
    }
    if is_htmx(request):
        return render(request, "_sheet_rows.html", context, principal=principal)
    context.update(
        {
            "funnel": funnel(opportunities),
            "by_state": counts_by_state(opportunities),
            "parked": parked_by_reason(opportunities),
            "states": list(LifecycleState),
            "sources": list(SourceKind),
            "sync_available": console.deps.sheet_sync is not None,
        }
    )
    return render(request, "sheet.html", context, principal=principal)


@router.get("/sheet/export.{fmt}")
async def export_sheet(request: Request, principal: CurrentUser, fmt: str) -> Response:
    """Download the (filtered) sheet as CSV, XLSX or JSON (E7)."""
    media_type = _FORMATS.get(fmt)
    if media_type is None:
        raise HTTPException(status_code=404)
    console = get_console(request)
    flt = SheetFilter.from_query(request.query_params)
    rows = await sheet_rows(console.deps.store, principal.member_id, flt)
    if fmt == "csv":
        content = to_csv(rows)
    elif fmt == "xlsx":
        content = to_xlsx(rows)
    else:
        content = to_json(rows)
    await audit(request, principal, "console.export", target=fmt, details={"rows": len(rows)})
    name = export_filename(principal.member_id, fmt, utc_now())
    return Response(
        content,
        media_type=media_type,
        headers={"Content-Disposition": f'attachment; filename="{name}"'},
    )


@router.post("/sheet/sync")
async def sync_now(request: Request, principal: CurrentUser) -> Response:
    """Push the sheet to the member's Google Sheet now (one-way, E7)."""
    console = get_console(request)
    sync = console.deps.sheet_sync
    if sync is None:
        flash(request, "Google Sheets sync is not set up on this server.", "error")
        return see_other("/sheet")
    rows = await sheet_rows(console.deps.store, principal.member_id)
    result = await sync.sync(principal.member_id, rows)
    await audit(
        request,
        principal,
        "console.sheet_sync",
        target=sync.name,
        outcome="ok" if result.ok else "failed",
        reason=result.detail,
        details={"rows": result.rows_written},
    )
    if result.ok:
        flash(request, f"Synced {result.rows_written} rows to Google Sheets.", "ok")
    else:
        flash(request, f"Sync did not run: {result.detail}.", "error")
    return see_other("/sheet")
