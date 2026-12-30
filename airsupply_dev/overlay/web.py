"""HTTP: the htmx 4 page, JSON API, SSE stream, and actions behind them.

Served through Home Assistant's ingress, which proxies a per-session path down
to `/` here. Everything the page asks for is a relative path for that reason;
an absolute `/api/state` would escape the ingress prefix and 404.
"""

import asyncio
import hmac
import json
import logging
import os
import pathlib
import sqlite3

from aiohttp import web

from . import api, archive_view, export, nightly, store, views
from .controller import Busy

log = logging.getLogger("airsupply.web")

STATIC = pathlib.Path(__file__).with_name("static")
ASSETS = STATIC / "assets"
NO_STORE = {"Cache-Control": "no-store"}
SSE_KEEPALIVE_SECONDS = 15


def _as_bool(value, default=True):
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() not in ("0", "false", "no", "")


# Everything the page or API can ask the machine to do.
ACTIONS = {
    "scan": lambda ctl, body: ctl.scan(),
    "select": lambda ctl, body: ctl.select(body.get("address")),
    "bond": lambda ctl, body: ctl.bond(),
    "connect": lambda ctl, body: ctl.connect(body.get("address")),
    "disconnect": lambda ctl, body: ctl.disconnect(body.get("address")),
    "answer": lambda ctl, body: ctl.answer(
        body.get("value"), _as_bool(body.get("accept"), default=True)
    ),
    "assign": lambda ctl, body: ctl.assign(body.get("address"), body.get("person_id")),
    "pair": lambda ctl, body: ctl.pair(body.get("pin")),
    "read": lambda ctl, body: ctl.read(body.get("address")),
    "history": lambda ctl, body: ctl.sync_history(
        body.get("address"), body.get("from_iso"), body.get("signals")
    ),
    "start_stream": lambda ctl, body: ctl.start_stream(
        body.get("address"),
        body.get("stream_types"),
        body.get("sample_interval_ms"),
        body.get("report_interval_ms"),
    ),
    "stop_stream": lambda ctl, body: ctl.stop_stream(body.get("address")),
    "pair_code": lambda ctl, body: ctl.start_client_pairing(),
    "revoke_client": lambda ctl, body: ctl.revoke_client(body.get("client_id")),
    "forget": lambda ctl, body: ctl.forget(),
}


async def _read_body(request):
    """Parse either JSON or htmx form-encoded POST bodies into a dict."""
    if not request.can_read_body:
        return {}
    ctype = (request.content_type or "").lower()
    if "json" in ctype:
        try:
            body = await request.json()
            return body if isinstance(body, dict) else {}
        except ValueError:
            return {}
    try:
        form = await request.post()
        return dict(form)
    except Exception:  # noqa: BLE001
        return {}


async def _view_context(ctl):
    raw = await ctl.state()
    page = api.page(raw)
    addr = (page.get("machine") or {}).get("address") or ""
    return (
        page,
        ctl.history.get(addr),
        ctl.logged_data.get(addr),
        ctl.streams.get(addr),
        store.clients(),
        ctl.active_pair_code(),
    )


async def index(request):
    """Full HTML shell with vendored htmx 4.0.2."""
    ctl = request.app["ctl"]
    page, hist, logged, strm, clients, pair_code = await _view_context(ctl)
    tab = request.query.get("tab") or None
    adding = request.query.get("adding") == "1"
    html = views.render_shell(
        page,
        history=hist,
        logged_data=logged,
        stream=strm,
        clients=clients,
        pair_code=pair_code,
        version=ctl.version or "dev",
        tab=tab,
        adding=adding,
    )
    return web.Response(text=html, content_type="text/html", headers=NO_STORE)


async def ui_page(request, status=200):
    """HTML fragment for `#page` morphed by htmx 4 (`innerMorph`)."""
    ctl = request.app["ctl"]
    page, hist, logged, strm, clients, pair_code = await _view_context(ctl)
    tab = request.query.get("tab") or None
    adding = request.query.get("adding") == "1"
    html = views.render_body(
        page,
        history=hist,
        logged_data=logged,
        stream=strm,
        clients=clients,
        pair_code=pair_code,
        tab=tab,
        adding=adding,
    )
    return web.Response(text=html, status=status, content_type="text/html", headers=NO_STORE)


async def ui_act(request):
    """Execute an action from an htmx 4 form/button and return the morphed fragment."""
    ctl = request.app["ctl"]
    action = ACTIONS.get(request.match_info["action"])
    if action is None:
        raise web.HTTPNotFound()
    body = await _read_body(request)
    status = 200
    try:
        action(ctl, body)
    except Busy as err:
        ctl.error = str(err)
        status = 409
    except (ValueError, RuntimeError) as err:
        ctl.error = str(err) or type(err).__name__
        status = 400
    return await ui_page(request, status=status)


async def state(request, status=200):
    ctl = request.app["ctl"]
    return web.json_response(api.page(await ctl.state()), status=status, headers=NO_STORE)


async def history(request):
    """Stored GetHistory and GetLoggedData nightly summary for a machine."""
    ctl = request.app["ctl"]
    address = (request.query.get("address") or ctl.selected or "").upper()
    return web.json_response(
        {
            "address": address or None,
            "history": ctl.history.get(address),
            "logged_data": ctl.logged_data.get(address),
        },
        headers=NO_STORE,
    )



async def nightly_history(request):
    """Small read-only endpoint for recent persisted nightly summaries."""
    ctl = request.app["ctl"]
    address = (request.query.get("address") or ctl.selected or "").strip().upper()
    if not address or not any(m["address"] == address for m in ctl.machines()):
        return web.json_response({"error": "No machine selected or found"}, status=404, headers=NO_STORE)
    try:
        limit = int(request.query.get("limit", "14"))
        offset = int(request.query.get("offset", "0"))
        if not 1 <= limit <= nightly.PAGE_SIZE or offset < 0:
            raise ValueError
    except (TypeError, ValueError):
        return web.json_response({"error": "limit must be 1–366, offset must be nonnegative"}, status=400, headers=NO_STORE)
    archive = ctl.nightly_archive
    rows = archive.rows(address)
    end = max(0, len(rows) - offset)
    start = max(0, end - limit)
    last = archive.latest(address) or {}
    try:
        coverage = archive.coverage(address)
    except (OSError, sqlite3.Error):
        coverage = None
    return web.json_response({"nightly": rows[start:end], "archived_night_count": len(rows),
                              "next_offset": offset + limit if start else None,
                              "first_night": rows[0]["night_date"] if rows else None,
                              "last_night": rows[-1]["night_date"] if rows else None,
                              "detail_coverage": coverage,
                              "last_successful_sync": last.get("at_iso"), "timezone": ctl.history_zone.key}, headers=NO_STORE)


async def archived_detail(request):
    """Page raw, unit-unverified timestamped records through private ingress."""
    ctl = request.app["ctl"]
    address = (request.query.get("address") or ctl.selected or "").strip().upper()
    if not address or not any(m["address"] == address for m in ctl.machines()):
        return web.json_response({"error": "No machine selected or found"}, status=404, headers=NO_STORE)
    details = ctl.nightly_archive.details
    if details is None:
        return web.json_response({"error": "Detailed archive unavailable"}, status=503, headers=NO_STORE)
    try:
        result = details.page(address, request.query.get("signal"), request.query.get("start"),
                              request.query.get("end"), int(request.query.get("limit", "1000")),
                              int(request.query.get("offset", "0")))
    except (TypeError, ValueError) as err:
        return web.json_response({"error": str(err)}, status=400, headers=NO_STORE)
    except (OSError, sqlite3.Error):
        return web.json_response({"error": "Detailed archive unavailable"}, status=503, headers=NO_STORE)
    return web.json_response(result, headers=NO_STORE)

def _archive_target(request):
    ctl = request.app["ctl"]
    address = (request.query.get("address") or ctl.selected or "").strip().upper()
    if not address or not any(m["address"] == address for m in ctl.machines()):
        return ctl, None
    return ctl, address


async def archive_page(request):
    return web.Response(text=archive_view.HTML, content_type="text/html", headers=NO_STORE)


async def archive_overview(request):
    ctl, address = _archive_target(request)
    if not address:
        return web.json_response({"error": "No machine selected or found"}, status=404, headers=NO_STORE)
    try:
        result = archive_view.overview(ctl.nightly_archive.rows(address), request.query.get("start"),
                                       request.query.get("end"), request.query.get("group", "night"))
    except (ValueError, OverflowError) as err:
        return web.json_response({"error": str(err)}, status=400, headers=NO_STORE)
    result["timezone"] = ctl.history_zone.key
    result["last_successful_sync"] = (ctl.nightly_archive.latest(address) or {}).get("at_iso")
    return web.json_response(result, headers=NO_STORE)


async def archive_night(request):
    ctl, address = _archive_target(request)
    if not address:
        return web.json_response({"error": "No machine selected or found"}, status=404, headers=NO_STORE)
    try:
        day = request.query.get("date")
        if not day:
            raise ValueError("Date is required")
        result = archive_view.night_detail(ctl.nightly_archive, address, day)
    except (ValueError, OverflowError) as err:
        return web.json_response({"error": str(err)}, status=400, headers=NO_STORE)
    except (OSError, sqlite3.Error):
        return web.json_response({"error": "Detailed archive unavailable"}, status=503, headers=NO_STORE)
    if result is None:
        return web.json_response({"error": "No complete nightly record for this date"}, status=404, headers=NO_STORE)
    return web.json_response(result, headers=NO_STORE)


async def archive_csv(request):
    ctl, address = _archive_target(request)
    if not address:
        return web.json_response({"error": "No machine selected or found"}, status=404, headers=NO_STORE)
    fmt = request.query.get("format", "nightly")
    try:
        start, end = request.query.get("start"), request.query.get("end")
        rows = archive_view.select_rows(ctl.nightly_archive.rows(address), start, end)
        if fmt == "nightly":
            lines = archive_view.nightly_csv(rows)
        elif fmt == "detail":
            details = ctl.nightly_archive.details
            if details is None:
                return web.json_response({"error": "Detailed archive unavailable"}, status=503, headers=NO_STORE)
            lo = nightly.bounds(archive_view.date_arg(start), ctl.history_zone)[0] if start else None
            hi = nightly.bounds(archive_view.date_arg(end), ctl.history_zone)[1] if end else None
            lines = archive_view.detail_csv(details, address, lo, hi)
        else:
            raise ValueError("Format must be nightly or detail")
    except (ValueError, OverflowError) as err:
        return web.json_response({"error": str(err)}, status=400, headers=NO_STORE)
    response = web.StreamResponse(headers={**NO_STORE, "Content-Type": "text/csv; charset=utf-8",
                                           "Content-Disposition": f'attachment; filename="airsupply-{fmt}-archive.csv"'})
    await response.prepare(request)
    # Send blocks rather than individual rows. Yield control between blocks.
    buffer = []
    try:
        for line in lines:
            buffer.append(line)
            if len(buffer) >= 1000:
                await response.write("".join(buffer).encode())
                buffer.clear()
                await asyncio.sleep(0)
        if buffer:
            await response.write("".join(buffer).encode())
        await response.write_eof()
    except (ConnectionError, asyncio.CancelledError):
        raise
    finally:
        lines.close()
    return response


async def export_data(request):
    """Export logged waveforms and therapy data as EDF+ (OSCAR), CSV, or JSON."""
    ctl = request.app["ctl"]
    fmt = (request.query.get("format") or "edf").strip().lower()
    if fmt not in ("edf", "csv", "json"):
        return web.json_response(
            {"error": f"Unsupported export format: {fmt}"},
            status=400,
            headers=NO_STORE,
        )

    address = (request.query.get("address") or ctl.selected or "").strip().upper()
    machines = ctl.machines()
    machine = next((m for m in machines if m["address"] == address), None)
    reading = ctl.readings.get(address) if address else None
    hist = ctl.history.get(address) if address else None
    logged = ctl.logged_data.get(address) if address else None

    if not address or (machine is None and reading is None and hist is None and logged is None):
        return web.json_response(
            {"error": "No machine selected or found"},
            status=404,
            headers=NO_STORE,
        )

    machine_name = (machine or {}).get("name") or address
    filename = export.export_filename(machine_name, address, fmt)
    headers = {
        **NO_STORE,
        "Content-Disposition": f'attachment; filename="{filename}"',
    }

    if fmt == "edf":
        try:
            body = export.build_edf_export(machine_name, logged, reading=reading)
        except ValueError as err:
            return web.json_response({"error": str(err)}, status=422, headers=NO_STORE)
        return web.Response(
            body=body,
            content_type="application/octet-stream",
            headers=headers,
        )
    if fmt == "csv":
        text = export.build_csv_export(logged)
        return web.Response(
            text=text,
            content_type="text/csv",
            charset="utf-8",
            headers=headers,
        )
    text = export.build_json_export(machine, reading, hist, logged)
    return web.Response(
        text=text,
        content_type="application/json",
        charset="utf-8",
        headers=headers,
    )


async def stream(request):
    """Server-Sent Events stream of live StreamData samples for a machine."""
    ctl = request.app["ctl"]
    address, queue = ctl.subscribe_stream(request.query.get("address"))

    response = web.StreamResponse(
        status=200,
        headers={
            "Content-Type": "text/event-stream",
            "Cache-Control": "no-store",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )
    await response.prepare(request)
    try:
        current = ctl.streams.get(address)
        if current and current.get("latest"):
            initial = {k: v for k, v in current["latest"].items() if k != "raw"}
            data = json.dumps(initial, sort_keys=True)
            await response.write(f"event: sample\ndata: {data}\n\n".encode("utf-8"))

        while True:
            try:
                sample = await asyncio.wait_for(queue.get(), SSE_KEEPALIVE_SECONDS)
            except asyncio.TimeoutError:
                await response.write(b": keepalive\n\n")
                continue
            if sample is None:
                await response.write(b"event: stopped\ndata: {}\n\n")
                break
            payload = {k: v for k, v in sample.items() if k != "raw"}
            data = json.dumps(payload, sort_keys=True)
            await response.write(f"event: sample\ndata: {data}\n\n".encode("utf-8"))
    except (asyncio.CancelledError, ConnectionResetError):
        pass
    finally:
        ctl.unsubscribe_stream(address, queue)
    return response


async def pair_client_start(request):
    """Generate a short-lived one-time pairing code for a phone client."""
    result = request.app["ctl"].start_client_pairing()
    return web.json_response(result, status=200, headers=NO_STORE)


async def pair_client(request):
    """Exchange a one-time pairing code for a durable per-phone bearer token."""
    body = await _read_body(request)
    try:
        result = request.app["ctl"].complete_client_pairing(
            body.get("code"), body.get("name") or "Phone"
        )
    except PermissionError as err:
        return web.json_response({"error": str(err)}, status=401, headers=NO_STORE)
    except ValueError as err:
        return web.json_response({"error": str(err)}, status=400, headers=NO_STORE)
    return web.json_response(result, status=200, headers=NO_STORE)


async def upload(request):
    """Receive readings, history, logged data, or live samples from the mobile app."""
    auth = request.headers.get("Authorization", "")
    token = auth[7:].strip() if auth.startswith("Bearer ") else ""
    if not request.app["ctl"].verify_upload_token(token):
        return web.json_response({"error": "unauthorized"}, status=401, headers=NO_STORE)

    body = await _read_body(request)
    try:
        result = request.app["ctl"].ingest_upload(body)
    except ValueError as err:
        return web.json_response({"error": str(err)}, status=400, headers=NO_STORE)
    return web.json_response(result, status=200, headers=NO_STORE)


async def act(request):
    ctl = request.app["ctl"]
    action = ACTIONS.get(request.match_info["action"])
    if action is None:
        raise web.HTTPNotFound()
    body = await _read_body(request)
    try:
        action(ctl, body)
    except Busy as err:
        ctl.error = str(err)
        return await state(request, 409)
    except (ValueError, RuntimeError) as err:
        ctl.error = str(err) or type(err).__name__
        return await state(request, 400)
    return await state(request)


@web.middleware
async def no_cache(request, handler):
    response = await handler(request)
    response.headers["Cache-Control"] = "no-store"
    return response


def make_app(controller):
    app = web.Application(middlewares=[no_cache])
    app["ctl"] = controller
    app.add_routes([
        web.get("/", index),
        web.get("/ui/page", ui_page),
        web.post("/ui/action/{action}", ui_act),
        web.get("/api/state", state),
        web.get("/api/history", history),
        web.get("/api/nightly", nightly_history),
        web.get("/api/archive/detail", archived_detail),
        web.get("/archive", archive_page),
        web.get("/api/archive/overview", archive_overview),
        web.get("/api/archive/night", archive_night),
        web.get("/api/archive/export", archive_csv),
        web.get("/api/export", export_data),
        web.get("/api/stream", stream),
        web.post("/api/pair-client/start", pair_client_start),
        web.post("/api/pair-client", pair_client),
        web.post("/api/upload", upload),
        web.post("/api/{action}", act),
        web.static("/assets", ASSETS),
    ])
    return app


async def serve(app, port):
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", port)
    await site.start()
    log.info("Page served on port %d.", port)
    return runner
