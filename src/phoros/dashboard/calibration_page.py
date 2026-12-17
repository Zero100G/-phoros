"""Dashboard page: channel calibration and units.

One channel at a time (pick it or step with Prev/Next). For that channel:

* live raw and calibrated readings side by side;
* up to 10 calibration points (raw reading vs reference value). "Capture"
  fills a row's raw value with the live raw reading, averaged;
* the straight-line fit y = M*x + c, its quality, the SCPI the DAQ970A gets,
  and a plot of the points and the line;
* several named calibrations per channel, one of them in use;
* the channel's name and units: what the DAQ reports, and what they should be;
* upload or download every channel's calibrations and units as a file.

Like the rest of the dashboard it never talks to the DAQ: every change goes to
the logger's API, which validates, saves and applies it.
"""

from __future__ import annotations

import base64
import json
import urllib.error
import urllib.request
from datetime import datetime

import numpy as np
import plotly.graph_objects as go
from dash import ALL, Input, Output, State, ctx, dcc, html, no_update

from ..calibration import (
    MAX_POINTS,
    CalibrationError,
    Calibration,
    ChannelCal,
    document,
    fit_points,
    labels,
    merge,
    parse_csv,
    parse_document,
    to_csv,
)
from ..config import Config
from ..drivers.keysight_daq970a import clear_scaling_commands, scaling_commands

NEW = "__new__"
# Pattern-matching (ALL) outputs need one no_update per row, not a single one.
KEEP_ROWS = [no_update] * MAX_POINTS
POINT = "#257de0"  # first categorical slot: the measured points
LINE = "#f47230"  # second slot: the fitted line
LIVE = "#666666"  # neutral: where the live reading sits

CSS = """
.cal-grid { display:grid; grid-template-columns: minmax(300px, 380px) 1fr; gap:16px; align-items:start; }
@media (max-width: 900px) { .cal-grid { grid-template-columns: 1fr; } }
.cal-grid .panel { margin-top:0; }
.stack > .panel + .panel { margin-top:16px; }
.chanbar { display:flex; gap:8px; align-items:center; flex-wrap:wrap; margin:4px 0 16px; }
.chanbar .Select, .chanbar .dash-dropdown { min-width: 220px; }
.live2 { display:grid; grid-template-columns: 1fr 1fr; gap:12px; margin-top:8px; }
.live2 .card .value { font-size:20px; overflow-wrap:anywhere; }
.small { font-size:13px; color:#666; line-height:1.5; }
.row { display:flex; gap:8px; align-items:center; flex-wrap:wrap; margin-top:8px; }
.row input[type=text], .row input[type=number] { padding:5px 8px; border:1px solid #c8c8c4; border-radius:6px; font-size:13px; }
table.pts { border-collapse:collapse; width:100%; font-size:13px; margin-top:8px; }
table.pts th { text-align:left; font-weight:600; color:#666; padding:4px 6px; border-bottom:1px solid #e4e4e0; }
table.pts td { padding:3px 6px; border-bottom:1px solid #f0f0ee; }
table.pts input { width:100%; box-sizing:border-box; padding:4px 6px; border:1px solid #d8d8d4; border-radius:5px;
                  font-variant-numeric: tabular-nums; font-size:13px; }
table.pts td.num { text-align:right; font-variant-numeric: tabular-nums; color:#444; }
button.small { padding:3px 8px; font-size:12px; font-weight:500; }
pre.scpi { background:#f6f6f4; border-radius:6px; padding:8px 10px; font-size:12px; margin:6px 0 0; white-space:pre-wrap; }
.fit { display:grid; grid-template-columns: repeat(4, minmax(90px, 1fr)); gap:8px; margin-top:8px; }
.fit div { background:#f6f6f4; border-radius:6px; padding:6px 8px; }
.fit b { display:block; font-size:16px; font-variant-numeric: tabular-nums; }
.ok { color:#0a8a3a; font-size:13px; }
"""


# ------------------------------------------------------------------ helpers
def _http(base: str, path: str, method: str = "GET", body=None, timeout: float = 5.0):
    """Call the logger API. Returns (data, error_message)."""
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(base + path, data=data, method=method,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read()), ""
    except urllib.error.HTTPError as exc:
        try:
            return None, json.loads(exc.read()).get("error", str(exc))
        except ValueError:
            return None, str(exc)
    except (urllib.error.URLError, OSError, ValueError) as exc:
        return None, f"cannot reach the logger at {base}: {exc}"


def _num(v) -> float | None:
    if v is None or (isinstance(v, str) and not v.strip()):
        return None
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    return x if np.isfinite(x) else None


def _points(raws, refs) -> tuple[list[tuple[float, float]], list[int], list[str]]:
    """Complete rows -> points; also returns their row indexes and row problems."""
    pts, rows, problems = [], [], []
    for i, (r, y) in enumerate(zip(raws, refs)):
        xr, xy = _num(r), _num(y)
        blank_r = r is None or str(r).strip() == ""
        blank_y = y is None or str(y).strip() == ""
        if xr is not None and xy is not None:
            pts.append((xr, xy))
            rows.append(i)
        elif not (blank_r and blank_y):
            problems.append(f"row {i + 1} is incomplete or not a number")
    return pts, rows, problems


def _fmt(v, digits: int = 6) -> str:
    if v is None:
        return "—"
    return f"{v:.{digits}g}"


def _default_name() -> str:
    return f"Cal {datetime.now():%Y-%m-%d %H:%M}"


# ------------------------------------------------------------------ layout
def layout(cfg: Config):
    names = [c.name for c in cfg.channels]
    rows = []
    for i in range(MAX_POINTS):
        rows.append(html.Tr([
            html.Td(str(i + 1), className="num"),
            html.Td(dcc.Input(id={"type": "cal-raw", "row": i}, type="text", debounce=True,
                              placeholder="raw", inputMode="decimal")),
            html.Td(html.Button("Capture", id={"type": "cal-cap", "row": i}, n_clicks=0,
                                className="rec small", title="Fill with the live raw reading")),
            html.Td(dcc.Input(id={"type": "cal-ref", "row": i}, type="text", debounce=True,
                              placeholder="reference", inputMode="decimal")),
            html.Td(id={"type": "cal-res", "row": i}, className="num"),
        ]))

    return html.Div(children=[
        html.Div(className="chanbar", children=[
            html.Strong("Channel"),
            html.Button("◀ Prev", id="cal-prev", className="rec", n_clicks=0),
            dcc.Dropdown(
                id="cal-chan", clearable=False, value=names[0], style={"minWidth": "220px"},
                options=[{"label": f"{c.name} · {c.address} · {c.function}", "value": c.name}
                         for c in cfg.channels],
            ),
            html.Button("Next ▶", id="cal-next", className="rec", n_clicks=0),
            html.Span(id="cal-mode", className="small"),
        ]),
        html.Div(className="cal-grid", children=[
            html.Div(className="stack", children=[
                html.Div(className="panel", children=[
                    html.Strong("Live reading"),
                    html.Div(id="cal-live", className="live2"),
                    html.Div(id="cal-eq", className="small", style={"marginTop": "8px"}),
                ]),
                html.Div(className="panel", children=[
                    html.Strong("Calibrations"),
                    html.Div(className="small", children=(
                        "Up to 10 points each. Save keeps the points under the name; "
                        "Save & use also applies it to the readings and the recordings.")),
                    html.Div(className="row", children=[
                        dcc.Dropdown(id="cal-name", clearable=False, style={"minWidth": "100%"}),
                    ]),
                    html.Div(className="row", children=[
                        dcc.Input(id="cal-save-name", type="text", placeholder="calibration name",
                                  style={"flex": "1"}),
                    ]),
                    html.Div(className="row", children=[
                        html.Button("Save", id="cal-save", className="rec", n_clicks=0),
                        html.Button("Save & use", id="cal-use", className="rec", n_clicks=0),
                        html.Button("Stop using", id="cal-off", className="rec", n_clicks=0,
                                    title="Readings go back to raw values for this channel"),
                        html.Button("Delete", id="cal-delete", className="rec", n_clicks=0),
                    ]),
                ]),
                html.Div(className="panel", children=[
                    html.Strong("Channel name and units"),
                    html.Div(className="row", children=[
                        html.Label("Name", htmlFor="cal-label", className="small", style={"width": "44px"}),
                        dcc.Input(id="cal-label", type="text", placeholder="e.g. Inlet pressure",
                                  style={"flex": "1"}),
                    ]),
                    html.Div(className="row", children=[
                        html.Label("Units", htmlFor="cal-units", className="small", style={"width": "44px"}),
                        dcc.Input(id="cal-units", type="text", placeholder="e.g. bar, psi, mm",
                                  style={"width": "120px"}),
                        html.Button("Apply", id="cal-set-units", className="rec", n_clicks=0),
                    ]),
                    html.Div(id="cal-units-info", className="small", style={"marginTop": "8px"}),
                    html.Div(className="row", children=[
                        html.Button("Read units from DAQ", id="cal-read-daq", className="rec", n_clicks=0),
                    ]),
                    html.Div(id="cal-daq-setup", className="small"),
                    html.Div(className="small", style={"marginTop": "8px"}, children=(
                        "Leave a box empty to use config.toml. The name shows on both pages and in "
                        "the HDF5 files. With apply = \"daq\" the units are sent to the DAQ with "
                        "the calibration.")),
                ]),
                html.Div(className="panel", children=[
                    html.Strong("Calibration file"),
                    html.Div(className="small", children=(
                        "Upload a phoros calibration .json (as downloaded here), or a .csv with "
                        "columns channel, calibration, raw, reference, units, label (the "
                        "channel name). Uploaded "
                        "calibrations are added; ones with the same name are replaced.")),
                    dcc.Upload(
                        id="cal-upload", multiple=False, accept=".json,.csv",
                        children=html.Div(["Drop a file here or ", html.A("choose one")]),
                        style={"border": "1px dashed #c8c8c4", "borderRadius": "8px", "padding": "12px",
                               "textAlign": "center", "marginTop": "8px", "fontSize": "13px",
                               "cursor": "pointer"},
                    ),
                    html.Div(className="row", children=[
                        html.Button("Download .json", id="cal-dl-json", className="rec", n_clicks=0),
                        html.Button("Download .csv", id="cal-dl-csv", className="rec", n_clicks=0),
                    ]),
                    dcc.Download(id="cal-download"),
                ]),
            ]),
            html.Div(className="stack", children=[
                html.Div(className="panel", children=[
                    html.Div(id="cal-msg"),
                    html.Div(className="row", children=[
                        html.Strong("Points", style={"marginRight": "auto"}),
                        html.Span("Capture averages the last", className="small"),
                        dcc.Input(id="cal-avg", type="number", value=2, min=0.5, max=30, step=0.5,
                                  style={"width": "64px"}),
                        html.Span("s", className="small"),
                        html.Button("Clear points", id="cal-clear", className="rec small", n_clicks=0),
                    ]),
                    html.Table(className="pts", children=[
                        html.Thead(html.Tr([
                            html.Th("#"), html.Th(id="cal-raw-head"), html.Th(""),
                            html.Th(id="cal-ref-head"), html.Th("Fit error", style={"textAlign": "right"}),
                        ])),
                        html.Tbody(rows),
                    ]),
                    html.Div(id="cal-fit"),
                ]),
                html.Div(className="panel", children=[
                    dcc.Graph(id="cal-graph", config={"displaylogo": False}),
                ]),
            ]),
        ]),
        dcc.Store(id="cal-doc"),
    ])


# ------------------------------------------------------------------ callbacks
def register(app, cfg: Config, base: str) -> None:
    names = [c.name for c in cfg.channels]
    addresses = {c.name: c.address for c in cfg.channels}
    by_name = {c.name: c for c in cfg.channels}
    mode = cfg.calibration.apply

    def visible(path) -> bool:
        return (path or "").rstrip("/").endswith("/calibration")

    def channels_of(doc) -> dict[str, ChannelCal]:
        if not doc:
            return {}
        try:
            chans, _ = parse_document(doc, names, addresses, strict=False)
        except CalibrationError:
            return {}
        return chans

    def raw_units(name) -> str:
        return by_name[name].units

    def units_of(chans, name) -> str:
        ch = chans.get(name)
        return (ch.units if ch else "") or raw_units(name)

    # -- channel cycling
    @app.callback(
        Output("cal-chan", "value"),
        Input("cal-prev", "n_clicks"), Input("cal-next", "n_clicks"),
        State("cal-chan", "value"), prevent_initial_call=True,
    )
    def cycle(_p, _n, current):
        step = -1 if ctx.triggered_id == "cal-prev" else 1
        i = names.index(current) if current in names else 0
        return names[(i + step) % len(names)]

    # -- every change to the calibration document
    @app.callback(
        Output("cal-doc", "data"), Output("cal-msg", "children"),
        Input("url", "pathname"),
        Input("cal-save", "n_clicks"), Input("cal-use", "n_clicks"), Input("cal-off", "n_clicks"),
        Input("cal-delete", "n_clicks"), Input("cal-set-units", "n_clicks"),
        Input("cal-upload", "contents"),
        State("cal-upload", "filename"), State("cal-chan", "value"), State("cal-name", "value"),
        State("cal-save-name", "value"), State("cal-units", "value"), State("cal-label", "value"),
        State({"type": "cal-raw", "row": ALL}, "value"), State({"type": "cal-ref", "row": ALL}, "value"),
        State("cal-doc", "data"),
    )
    def change_doc(path, _s, _u, _o, _d, _su, upload, filename, chan, selected, save_name,
                   units, label, raws, refs, store):
        trig = ctx.triggered_id
        if trig == "url" or trig is None:
            if not visible(path):
                return no_update, no_update
            doc, err = _http(base, "/calibration")
            if err:
                return no_update, html.Div(err, className="err")
            return {"doc": doc, "select": None}, ""

        current = (store or {}).get("doc")
        if current is None:
            current, err = _http(base, "/calibration")
            if err:
                return no_update, html.Div(err, className="err")
        chans = channels_of(current)
        ch = chans.setdefault(chan, ChannelCal())
        select = selected if selected != NEW else None
        msg = ""

        try:
            if trig in ("cal-save", "cal-use"):
                name = (save_name or "").strip() or _default_name()
                pts, _, problems = _points(raws, refs)
                if problems:
                    raise CalibrationError("; ".join(problems))
                fit_points(pts)  # explains what is wrong before anything is saved
                old = ch.get(selected) if selected and selected != NEW else None
                cal = Calibration(
                    name=name, points=pts,
                    created=datetime.now().isoformat(timespec="seconds"),
                    note=old.note if old else "",
                )
                ch.calibrations = [c for c in ch.calibrations if c.name != name] + [cal]
                if trig == "cal-use":
                    ch.active = name
                select = name
                msg = f"Saved {name!r} for {chan}" + (" and put it in use." if trig == "cal-use" else ".")
            elif trig == "cal-off":
                ch.active = ""
                msg = f"{chan} now shows raw readings (no calibration in use)."
            elif trig == "cal-delete":
                if not selected or selected == NEW or not ch.get(selected):
                    raise CalibrationError("choose a saved calibration to delete")
                ch.calibrations = [c for c in ch.calibrations if c.name != selected]
                if ch.active == selected:
                    ch.active = ""
                select = None
                msg = f"Deleted {selected!r} from {chan}."
            elif trig == "cal-set-units":
                ch.units = (units or "").strip()
                label = " ".join((label or "").split())
                ch.label = "" if label == chan else label
                msg = f"{chan} is now called {ch.label or chan!r}, in {units_of(chans, chan)!r}."
            elif trig == "cal-upload":
                if not upload:
                    return no_update, no_update
                text = base64.b64decode(upload.split(",", 1)[1]).decode("utf-8-sig")
                if (filename or "").lower().endswith(".csv"):
                    incoming, warnings = parse_csv(text, names, addresses)
                else:
                    try:
                        data = json.loads(text)
                    except ValueError as exc:
                        raise CalibrationError(f"{filename} is not valid JSON: {exc}") from exc
                    incoming, warnings = parse_document(data, names, addresses, strict=False)
                chans = merge(chans, incoming)
                n = sum(len(c.calibrations) for c in incoming.values())
                msg = f"Loaded {filename}: {n} calibration(s) for {len(incoming)} channel(s)."
                if warnings:
                    msg += " " + "; ".join(warnings)
                select = None
        except CalibrationError as exc:
            return no_update, html.Div(str(exc), className="err")
        except (ValueError, UnicodeDecodeError) as exc:
            return no_update, html.Div(f"cannot read the file: {exc}", className="err")

        # Leave out channels with nothing in them.
        chans = {k: v for k, v in chans.items() if v.calibrations or v.units or v.active or v.label}
        doc, err = _http(base, "/calibration", "PUT", document(chans))
        if err:
            return no_update, html.Div(err, className="err")
        return {"doc": doc, "select": select}, html.Div(msg, className="ok")

    # -- the calibration chooser and units box follow the channel
    @app.callback(
        Output("cal-name", "options"), Output("cal-name", "value"), Output("cal-units", "value"),
        Output("cal-label", "value"), Output("cal-chan", "options"),
        Output("cal-units-info", "children"), Output("cal-raw-head", "children"),
        Output("cal-ref-head", "children"), Output("cal-mode", "children"),
        Input("cal-doc", "data"), Input("cal-chan", "value"), State("cal-name", "value"),
    )
    def chooser(store, chan, current):
        chans = channels_of((store or {}).get("doc"))
        ch = chans.get(chan, ChannelCal())
        opts = [{"label": c.name + ("  (in use)" if c.name == ch.active else ""), "value": c.name}
                for c in ch.calibrations]
        opts.append({"label": "+ New calibration", "value": NEW})
        valid = {o["value"] for o in opts}
        want = (store or {}).get("select") if ctx.triggered_id == "cal-doc" else None
        if want in valid:
            value = want
        elif ctx.triggered_id == "cal-doc" and current in valid:
            value = current
        else:
            value = ch.active or (ch.calibrations[0].name if ch.calibrations else NEW)
        info = [f"In config.toml: name {chan}, units {raw_units(chan)}. ",
                f"Calibrated units: {units_of(chans, chan)}."]
        shown = labels(chans, names)
        chan_opts = [{"label": f"{lab} · {c.address} · {c.function}" + (f" ({c.name})" if lab != c.name else ""),
                      "value": c.name} for lab, c in zip(shown, cfg.channels)]
        where = ("applied by the DAQ (Mx+B scaling)" if mode == "daq"
                 else "applied by the logger; the DAQ sends raw readings")
        return (opts, value, ch.units, ch.label, chan_opts, info, f"Raw [{raw_units(chan)}]",
                f"Reference [{units_of(chans, chan)}]", f"Calibration {where}.")

    # -- fill the points table: load, capture, clear
    @app.callback(
        Output({"type": "cal-raw", "row": ALL}, "value"), Output({"type": "cal-ref", "row": ALL}, "value"),
        Output("cal-save-name", "value"),
        Input("cal-name", "value"), Input("cal-doc", "data"), Input("cal-chan", "value"),
        Input({"type": "cal-cap", "row": ALL}, "n_clicks"), Input("cal-clear", "n_clicks"),
        State({"type": "cal-raw", "row": ALL}, "value"), State({"type": "cal-ref", "row": ALL}, "value"),
        State("cal-avg", "value"), State("cal-save-name", "value"),
    )
    def fill(selected, store, chan, _caps, _clear, raws, refs, avg, save_name):
        trig = ctx.triggered_id
        blank = [""] * MAX_POINTS
        if isinstance(trig, dict) and trig.get("type") == "cal-cap":
            if not any(_caps):  # pattern inputs fire once when the page is built
                return KEEP_ROWS, KEEP_ROWS, no_update
            row = trig["row"]
            seconds = max(0.5, float(avg or 2))
            data, err = _http(base, f"/data?raw=1&seconds={seconds:g}")
            vals = [v for v in ((data or {}).get("channels", {}).get(chan) or []) if v is not None]
            if err or not vals:
                return KEEP_ROWS, KEEP_ROWS, no_update
            raws = list(raws)
            raws[row] = f"{float(np.mean(vals)):.7g}"
            return raws, KEEP_ROWS, no_update
        if trig == "cal-clear":
            return blank, blank, no_update
        chans = channels_of((store or {}).get("doc"))
        cal = chans.get(chan, ChannelCal()).get(selected) if selected and selected != NEW else None
        if cal is None:
            if trig == "cal-doc" and selected == NEW:
                return KEEP_ROWS, KEEP_ROWS, no_update  # keep what is being typed
            return blank, blank, _default_name()
        r = [repr(p[0]) for p in cal.points] + [""] * (MAX_POINTS - len(cal.points))
        y = [repr(p[1]) for p in cal.points] + [""] * (MAX_POINTS - len(cal.points))
        return r, y, cal.name

    # -- fit, residuals, SCPI and plot (with the live reading marked)
    @app.callback(
        Output("cal-fit", "children"), Output({"type": "cal-res", "row": ALL}, "children"),
        Output("cal-graph", "figure"),
        Input({"type": "cal-raw", "row": ALL}, "value"), Input({"type": "cal-ref", "row": ALL}, "value"),
        Input("status", "data"), Input("cal-units", "value"),
        State("cal-chan", "value"), State("url", "pathname"), State("cal-doc", "data"),
    )
    def fit_view(raws, refs, st, units_box, chan, path, store):
        if ctx.triggered_id == "status" and not visible(path):
            return no_update, KEEP_ROWS, no_update
        chans = channels_of((store or {}).get("doc"))
        ru = raw_units(chan)
        cu = (units_box or "").strip() or units_of(chans, chan)
        pts, rows, problems = _points(raws, refs)
        res = [""] * MAX_POINTS
        fit, err = None, "; ".join(problems)
        if len(pts) >= 2:
            try:
                fit = fit_points(pts)
            except CalibrationError as exc:
                err = str(exc)
        elif not err:
            err = f"Enter at least 2 points ({len(pts)} so far)."

        if fit:
            for row, r in zip(rows, fit.residuals):
                res[row] = f"{r:+.4g}"
            addr = by_name[chan].address
            scpi = "\n".join(scaling_commands(addr, fit.gain, fit.offset, cu))
            panel = [
                html.Div(className="fit", children=[
                    html.Div([html.Span("Gain M", className="small"), html.B(_fmt(fit.gain, 7))]),
                    html.Div([html.Span("Offset c", className="small"), html.B(_fmt(fit.offset, 7))]),
                    html.Div([html.Span("R²", className="small"), html.B(f"{fit.r2:.6f}")]),
                    html.Div([html.Span("Max fit error", className="small"),
                              html.B(f"{_fmt(fit.max_error, 3)} {cu}")]),
                ]),
                html.Div(className="small", style={"marginTop": "8px"}, children=(
                    f"{cu} = {_fmt(fit.gain, 7)} × {ru} {'+' if fit.offset >= 0 else '−'} "
                    f"{_fmt(abs(fit.offset), 7)}. DAQ970A commands (sent when apply = \"daq\"):")),
                html.Pre(scpi, className="scpi"),
            ]
            if err:
                panel.insert(0, html.Div(err, className="err"))
        else:
            off = "\n".join(clear_scaling_commands(by_name[chan].address))
            panel = [html.Div(err, className="err" if problems else "small"),
                     html.Pre(off + "   (no calibration: scaling off)", className="scpi")]

        # live raw reading for this channel
        live = None
        if st and not st.get("offline") and st.get("latest_raw") and chan in names:
            live = st["latest_raw"][names.index(chan)]

        fig = go.Figure()
        if pts:
            xs = [p[0] for p in pts]
            fig.add_trace(go.Scatter(
                x=xs, y=[p[1] for p in pts], mode="markers+text", name="Points",
                text=[str(r + 1) for r in rows], textposition="top left",
                textfont={"color": "#666666", "size": 11},
                marker={"size": 10, "color": POINT, "line": {"width": 2, "color": "#ffffff"}},
                hovertemplate=f"raw %{{x:.6g}} {ru}<br>ref %{{y:.6g}} {cu}<extra>point</extra>",
            ))
        if fit:
            xs_all = [p[0] for p in pts] + ([live] if live is not None else [])
            lo, hi = min(xs_all), max(xs_all)
            pad = (hi - lo) * 0.05 or 1.0
            lx = np.array([lo - pad, hi + pad])
            fig.add_trace(go.Scatter(
                x=lx, y=fit.gain * lx + fit.offset, mode="lines", name="Fit y = M·x + c",
                line={"width": 2, "color": LINE},
                hovertemplate=f"raw %{{x:.6g}} {ru}<br>fit %{{y:.6g}} {cu}<extra>fit</extra>",
            ))
            if live is not None:
                fig.add_trace(go.Scatter(
                    x=[live], y=[fit.gain * live + fit.offset], mode="markers", name="Live reading",
                    marker={"size": 12, "color": "#ffffff", "symbol": "diamond",
                            "line": {"width": 2, "color": LIVE}},
                    hovertemplate=f"live raw %{{x:.6g}} {ru}<br>calibrated %{{y:.6g}} {cu}<extra></extra>",
                ))
        fig.update_layout(
            height=380, margin={"l": 60, "r": 20, "t": 30, "b": 50},
            paper_bgcolor="#ffffff", plot_bgcolor="#ffffff", font={"color": "#191919", "size": 12},
            xaxis={"title": f"Raw reading [{ru}]", "gridcolor": "#eeeeee", "zeroline": False},
            yaxis={"title": f"Reference [{cu}]", "gridcolor": "#eeeeee", "zeroline": False},
            legend={"orientation": "h", "y": 1.02, "yanchor": "bottom", "x": 0},
            uirevision=chan, showlegend=bool(pts),
        )
        if not pts:
            fig.add_annotation(text="Enter or capture points to see the calibration curve",
                               showarrow=False, font={"color": "#666666"}, xref="paper", yref="paper",
                               x=0.5, y=0.5)
            fig.update_xaxes(visible=False)
            fig.update_yaxes(visible=False)
        return panel, res, fig

    # -- live raw vs calibrated
    @app.callback(
        Output("cal-live", "children"), Output("cal-eq", "children"),
        Input("status", "data"), Input("cal-chan", "value"), State("url", "pathname"),
    )
    def live_view(st, chan, path):
        if ctx.triggered_id == "status" and not visible(path):
            return no_update, no_update
        i = names.index(chan)
        info = (st or {}).get("channels") or []
        ch = info[i] if i < len(info) else {}
        raw = cal = None
        if st and not st.get("offline") and st.get("latest_time"):
            fresh = st["now"] - st["latest_time"] < max(5.0, 3.0 / st["sample_rate_hz"])
            if fresh:
                raw = (st.get("latest_raw") or [None] * len(names))[i]
                cal = (st.get("latest_values") or [None] * len(names))[i]

        def card(label, v, unit):
            return html.Div(className="card", children=[
                html.Div(label, className="name"),
                html.Div(className="value", children=[_fmt(v, 6), html.Span(unit, className="unit")]),
            ])

        shown = ch.get("label") or chan
        cards = [card(f"{shown} raw", raw, ch.get("raw_units", raw_units(chan))),
                 card(f"{shown} calibrated", cal, ch.get("units", raw_units(chan)))]
        if not st or st.get("offline"):
            eq = html.Span(f"Logger offline at {base}.", className="err")
        elif ch.get("calibration"):
            g, o = ch.get("gain", 1.0), ch.get("offset", 0.0)
            eq = (f"In use: {ch['calibration']!r}, y = {_fmt(g, 7)} · x "
                  f"{'+' if o >= 0 else '−'} {_fmt(abs(o), 7)}")
        else:
            eq = "No calibration in use: calibrated = raw."
        if st and st.get("calibration_error"):
            eq = [eq, html.Div(st["calibration_error"], className="err")]
        return cards, eq

    # -- units as the DAQ reports them
    @app.callback(
        Output("cal-daq-setup", "children"),
        Input("cal-read-daq", "n_clicks"), Input("cal-chan", "value"),
        prevent_initial_call=True,
    )
    def read_daq(_, chan):
        if ctx.triggered_id != "cal-read-daq":
            return ""
        data, err = _http(base, f"/channel_setup?name={chan}", timeout=12)
        if err:
            return html.Span(err, className="err")
        sc = data.get("scaling") or {}
        parts = [f"DAQ: function {data.get('function', '?')}, measures in {data.get('units') or '?'}"]
        if sc:
            parts.append(
                f"; scaling {'ON' if sc.get('state') else 'off'}"
                + (f" (M={_fmt(sc.get('gain'))}, c={_fmt(sc.get('offset'))}, "
                   f"units {sc.get('units')!r})" if sc.get("state") else ""))
        return "".join(parts) + "."

    # -- download
    @app.callback(
        Output("cal-download", "data"),
        Input("cal-dl-json", "n_clicks"), Input("cal-dl-csv", "n_clicks"),
        prevent_initial_call=True,
    )
    def download(_j, _c):
        doc, err = _http(base, "/calibration")
        if err:
            return no_update
        stamp = datetime.now().strftime("%Y%m%d_%H%M")
        if ctx.triggered_id == "cal-dl-csv":
            return {"content": to_csv(channels_of(doc)), "filename": f"phoros_calibration_{stamp}.csv"}
        return {"content": json.dumps(doc, indent=2), "filename": f"phoros_calibration_{stamp}.json"}
