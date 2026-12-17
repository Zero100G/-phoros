"""Dash + Plotly dashboard.

A pure viewer: it polls the logger's local API and never touches the DAQ, so
closing the browser or stopping this process has no effect on logging.

Two pages: Live (``/``) and Calibration (``/calibration``, see
``calibration_page.py``).

Run: ``phoros-dashboard --config config.toml`` then open http://127.0.0.1:8050
"""

from __future__ import annotations

import argparse
import json
import urllib.error
import urllib.request
from datetime import datetime

import plotly.graph_objects as go
from plotly.subplots import make_subplots
from dash import Dash, Input, Output, State, ctx, dcc, html, no_update

from ..config import Config, load
from . import calibration_page

# Categorical slots, fixed order: a channel keeps its colour whatever is shown.
SERIES = ["#257de0", "#f47230", "#00b894", "#f2a600", "#ee7fac", "#008a17", "#6a4ce2", "#ec4647"]
STATUS = {"good": "#0a8a3a", "warning": "#b86e00", "critical": "#d03030", "idle": "#666666"}

STATE_LABELS = {
    "connected": ("good", "● DAQ connected"),
    "connecting": ("warning", "◌ Connecting to DAQ"),
    "disconnected": ("critical", "✕ DAQ disconnected, retrying"),
    "config_error": ("critical", "✕ DAQ configuration error"),
    "starting": ("warning", "◌ Logger starting"),
    "stopped": ("idle", "■ Logger stopped"),
}

CSS = """
body { margin:0; font-family: system-ui, -apple-system, 'Segoe UI', sans-serif;
       background:#f6f6f4; color:#191919; }
.wrap { max-width: 1280px; margin: 0 auto; padding: 16px 24px 32px; }
.top { display:flex; align-items:center; gap:12px; flex-wrap:wrap; }
.top h1 { font-size: 20px; margin: 0 12px 0 0; font-weight: 600; }
.pill { display:inline-flex; align-items:center; gap:6px; padding:4px 10px; border-radius:999px;
        font-size:13px; font-weight:600; border:1px solid currentColor; background:#fff; }
.meta { color:#666; font-size:13px; margin:8px 0 16px; line-height:1.6; }
.meta code { color:#191919; }
.cards { display:grid; grid-template-columns: repeat(auto-fill, minmax(170px,1fr)); gap:12px; }
.card { background:#fff; border-radius:10px; padding:12px 14px; border:1px solid #e4e4e0; }
.card .name { font-size:13px; color:#666; display:flex; align-items:center; gap:6px; }
.card .swatch { width:10px; height:10px; border-radius:3px; display:inline-block; }
.card .value { font-size:28px; font-weight:600; font-variant-numeric: tabular-nums; margin-top:4px; }
.card .unit { font-size:14px; color:#666; margin-left:4px; font-weight:400; }
.panel { background:#fff; border-radius:10px; border:1px solid #e4e4e0; padding:12px 14px; margin-top:16px; }
.controls { display:flex; gap:24px; align-items:center; flex-wrap:wrap; font-size:14px; }
.controls label { margin-right: 10px; }
button.rec { padding:6px 14px; border-radius:6px; border:1px solid #c8c8c4; background:#fff;
             font-weight:600; cursor:pointer; font-size:13px; }
button.rec:hover { background:#f0f0ee; }
table.files { border-collapse:collapse; width:100%; font-size:13px; }
table.files th, table.files td { text-align:left; padding:4px 8px; border-bottom:1px solid #eee; }
table.files td.num { text-align:right; font-variant-numeric: tabular-nums; }
.err { color:#d03030; font-size:13px; }
.nav { display:flex; gap:4px; margin-left:auto; }
.nav a { padding:6px 12px; border-radius:6px; color:#191919; text-decoration:none; font-size:14px; font-weight:500; }
.nav a:hover { background:#ececea; }
.nav a.on { background:#191919; color:#fff; }
"""


def _get(base: str, path: str, timeout: float = 2.0):
    with urllib.request.urlopen(base + path, timeout=timeout) as r:
        return json.loads(r.read())


def _post(base: str, path: str, body: dict, timeout: float = 2.0):
    req = urllib.request.Request(
        base + path, data=json.dumps(body).encode(), method="POST",
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read())


def _pill(kind: str, text: str):
    return html.Span(text, className="pill", style={"color": STATUS[kind]})


def _fmt(v) -> str:
    if v is None:
        return "—"
    a = abs(v)
    if a != 0 and (a >= 1e5 or a < 1e-3):
        return f"{v:.4e}"
    return f"{v:.5g}" if a >= 100 else f"{v:.4f}"


def _fmt_size(n: int) -> str:
    for unit in ("B", "kB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return str(n)


def create_app(cfg: Config) -> Dash:
    base = cfg.logger_url
    names = [c.name for c in cfg.channels]
    colors = {n: SERIES[i % len(SERIES)] for i, n in enumerate(names)}

    live_page = [
        html.Div(id="cards", className="cards"),
        html.Div(className="panel", children=[
            html.Div(className="controls", children=[
                html.Div([
                    html.Strong("Channels "),
                    dcc.Checklist(
                        id="chan-select", options=names, value=names, inline=True,
                        inputStyle={"marginRight": "4px"},
                    ),
                ]),
                html.Div([
                    html.Strong("Window "),
                    dcc.RadioItems(
                        id="window", inline=True, value=30,
                        options=[{"label": f"{s} s", "value": s} for s in (10, 30)],
                        inputStyle={"marginRight": "4px"},
                    ),
                ]),
            ]),
            dcc.Graph(id="graph", config={"displaylogo": False}),
        ]),
        html.Div(className="panel", children=[
            html.Strong("Recorded files"),
            html.Div(id="files"),
        ]),
    ]

    app = Dash(__name__, title="phoros DAQ", update_title=None)
    css = CSS + calibration_page.CSS
    app.index_string = app.index_string.replace("</head>", f"<style>{css}</style></head>")

    app.layout = html.Div(className="wrap", children=[
        dcc.Location(id="url"),
        html.Div(className="top", children=[
            html.H1("phoros DAQ logger"),
            html.Span(id="conn-pill"),
            html.Span(id="rec-pill"),
            html.Button("…", id="rec-btn", className="rec", n_clicks=0),
            html.Nav(className="nav", children=[
                dcc.Link("Live", href="/", id="nav-live"),
                dcc.Link("Calibration", href="/calibration", id="nav-cal"),
            ]),
        ]),
        html.Div(id="meta", className="meta"),
        # Both pages stay in the page; only one is shown.
        html.Div(id="page-cal", style={"display": "none"}, children=calibration_page.layout(cfg)),
        html.Div(id="page-live", children=live_page),
        dcc.Interval(id="tick", interval=cfg.dashboard.refresh_ms),
        dcc.Interval(id="slow-tick", interval=10_000),
        dcc.Store(id="status"),
    ])

    calibration_page.register(app, cfg, base)

    @app.callback(
        Output("page-live", "style"), Output("page-cal", "style"),
        Output("nav-live", "className"), Output("nav-cal", "className"),
        Input("url", "pathname"),
    )
    def route(path):
        cal = (path or "").rstrip("/").endswith("/calibration")
        hide, show = {"display": "none"}, {}
        return (hide, show, "", "on") if cal else (show, hide, "on", "")


    @app.callback(Output("status", "data"), Input("tick", "n_intervals"))
    def poll_status(_):
        try:
            return _get(base, "/status")
        except (urllib.error.URLError, OSError, ValueError):
            return {"offline": True}

    @app.callback(
        Output("conn-pill", "children"), Output("rec-pill", "children"),
        Output("rec-btn", "children"), Output("meta", "children"), Output("cards", "children"),
        Input("status", "data"),
    )
    def render_status(st):
        st = st or {"offline": True}
        if st.get("offline"):
            msg = html.Span(f"Cannot reach the logger at {base}. Is phoros-logger running?", className="err")
            return _pill("critical", "✕ Logger offline"), "", "Start recording", msg, _cards(None)

        kind, label = STATE_LABELS.get(st["state"], ("warning", st["state"]))
        conn = _pill(kind, label)
        rec = _pill("critical", "● REC") if st["recording"] else _pill("idle", "■ Not recording")
        btn = "Stop recording" if st["recording"] else "Start recording"

        inst = st.get("instrument") or {}
        mods = ", ".join(f"slot {m['slot']}: {m['model']}" for m in inst.get("modules", [])) or "—"
        age = (st["now"] - st["latest_time"]) if st.get("latest_time") else None
        lines = [
            html.Div([
                f"{inst.get('manufacturer', '')} {inst.get('model', '')} ",
                html.Code(st.get("resource") or st["driver"]),
                f" · modules {mods} · {st['sample_rate_hz']:g} Hz",
            ]),
            html.Div([
                "File ", html.Code(st["current_file"] or "—"),
                f" · {st['rows_in_file']:,} rows · {st['samples']:,} scans since start",
                f" · {st['reconnects']} reconnects · {st['dropped']} dropped",
                f" · last scan {age:.1f} s ago" if age is not None else "",
            ]),
        ]
        if st.get("last_error"):
            when = datetime.fromtimestamp(st["last_error_time"]).strftime("%H:%M:%S")
            lines.append(html.Div(f"Last error ({when}): {st['last_error']}", className="err"))
        fresh = age is not None and age < max(5.0, 3.0 / st["sample_rate_hz"])
        return conn, rec, btn, lines, _cards(st["latest_values"] if fresh else None, _units(st), _labels(st))

    def _units(st) -> dict[str, str]:
        """Channel units: calibrated units from the logger, else the config's."""
        units = {c.name: c.units for c in cfg.channels}
        for ch in (st or {}).get("channels") or []:
            if ch.get("name") in units and ch.get("units"):
                units[ch["name"]] = ch["units"]
        return units

    def _labels(st) -> dict[str, str]:
        """Channel names as shown: the name set on the Calibration page, else the config's."""
        shown = {n: n for n in names}
        for ch in (st or {}).get("channels") or []:
            if ch.get("name") in shown and ch.get("label"):
                shown[ch["name"]] = ch["label"]
        return shown

    def _cards(values, units=None, shown=None):
        units = units or _units(None)
        shown = shown or _labels(None)
        out = []
        for i, c in enumerate(cfg.channels):
            v = values[i] if values else None
            out.append(html.Div(className="card", children=[
                html.Div(className="name", children=[
                    html.Span(className="swatch", style={"background": colors[c.name]}),
                    f"{shown[c.name]} · {c.address}",
                ]),
                html.Div(className="value", children=[_fmt(v), html.Span(units[c.name], className="unit")]),
            ]))
        return out

    @app.callback(
        Output("graph", "figure"),
        Input("tick", "n_intervals"), Input("chan-select", "value"), Input("window", "value"),
        State("status", "data"), State("url", "pathname"),
    )
    def render_graph(_, selected, window, st, path):
        if (path or "").rstrip("/").endswith("/calibration"):
            return no_update  # hidden: don't poll for it
        try:
            data = _get(base, f"/data?seconds={window}")
        except (urllib.error.URLError, OSError, ValueError):
            data = {"time": [], "channels": {}}
        t = [datetime.fromtimestamp(x) for x in data["time"]]
        units = _units(st)
        label = _labels(st)
        shown = [n for n in names if n in (selected or [])]  # config order: colours never shift
        # One y-axis per unit: volts and degC never share a scale.
        groups = list(dict.fromkeys(units[n] for n in shown)) or [""]
        fig = make_subplots(rows=len(groups), cols=1, shared_xaxes=True, vertical_spacing=0.06)
        for name in shown:
            fig.add_trace(go.Scatter(
                x=t, y=data["channels"].get(name, []), name=f"{label[name]} [{units[name]}]",
                mode="lines", line={"width": 2, "color": colors[name]},
                hovertemplate="%{y:.6g} " + units[name] + "<extra>" + label[name] + "</extra>",
            ), row=groups.index(units[name]) + 1, col=1)
        for i, unit in enumerate(groups, start=1):
            fig.update_yaxes(title_text=unit, gridcolor="#eeeeee", zeroline=False, row=i, col=1)
            fig.update_xaxes(gridcolor="#eeeeee", showline=True, linecolor="#cccccc", row=i, col=1)
        fig.update_layout(
            height=max(320, 260 * len(groups)),
            margin={"l": 60, "r": 20, "t": 10, "b": 40},
            paper_bgcolor="#ffffff", plot_bgcolor="#ffffff",
            font={"color": "#191919", "size": 12},
            hovermode="x unified", uirevision="keep",
            legend={"orientation": "h", "y": 1.02, "yanchor": "bottom", "x": 0},
        )
        return fig

    @app.callback(
        Output("chan-select", "options"),
        Input("status", "data"), State("chan-select", "options"),
    )
    def channel_options(st, current):
        opts = [{"label": v, "value": k} for k, v in _labels(st).items()]
        return no_update if opts == current else opts

    @app.callback(Output("files", "children"), Input("slow-tick", "n_intervals"))
    def render_files(_):
        try:
            files = _get(base, "/files")["files"][:20]
        except (urllib.error.URLError, OSError, ValueError, KeyError):
            return html.Div("—")
        if not files:
            return html.Div("No files yet.", className="meta")
        rows = [html.Tr([
            html.Td(f["name"]),
            html.Td(datetime.fromtimestamp(f["mtime"]).strftime("%Y-%m-%d %H:%M:%S")),
            html.Td(_fmt_size(f["size"]), className="num"),
        ]) for f in files]
        return html.Table(className="files", children=[
            html.Thead(html.Tr([html.Th("File"), html.Th("Last write"), html.Th("Size")])),
            html.Tbody(rows),
        ])

    @app.callback(
        Output("tick", "n_intervals"),
        Input("rec-btn", "n_clicks"), State("status", "data"),
        prevent_initial_call=True,
    )
    def toggle_recording(_, st):
        if not ctx.triggered_id or not st or st.get("offline"):
            return no_update
        try:
            _post(base, "/recording", {"enabled": not st["recording"]})
        except (urllib.error.URLError, OSError):
            pass
        return 0  # refresh status right away

    return app


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(description="phoros web dashboard")
    p.add_argument("--config", "-c")
    p.add_argument("--debug", action="store_true")
    args = p.parse_args(argv)
    cfg = load(args.config)
    app = create_app(cfg)
    app.run(host=cfg.dashboard.host, port=cfg.dashboard.port, debug=args.debug)


if __name__ == "__main__":
    main()
