"""Interactive terminal UI (TUI) for TokenView powered by Textual.

Reads directly from TokenView's local SQLite cache and ingestors without starting an HTTP server.
"""

from __future__ import annotations

import argparse
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

from .analytics import build_calls, build_overview, build_session
from .config import VERSION, set_data_dir, zone_clock_dt
from .db import init_db, open_db
from .ingest import ensure_fresh, set_allow_ingest

RANGES = ("24h", "today", "7d", "30d", "all")
CALL_SORTS = ("time", "cost", "tokens", "context", "hit_rate", "tps")


def _fmt_tokens(n: int | float | None) -> str:
    val = float(n or 0)
    if val >= 1_000_000_000:
        return f"{val / 1_000_000_000:.2f}B"
    if val >= 1_000_000:
        return f"{val / 1_000_000:.2f}M"
    if val >= 1_000:
        return f"{val / 1_000:.1f}K"
    return str(int(val))


def _fmt_cost(cost: float | None) -> str:
    val = float(cost or 0.0)
    if val == 0:
        return "$0.00"
    if val < 0.01:
        return f"${val:.4f}"
    if val < 100:
        return f"${val:.2f}"
    return f"${val:,.2f}"


def _fmt_pct(rate: float | None) -> str:
    return f"{float(rate or 0.0) * 100.0:.1f}%"


def _fmt_tps(tps: float | None) -> str:
    if tps is None:
        return "-"
    return f"{tps:.1f} t/s"


def _fmt_duration(ms: int | float | None) -> str:
    if not ms or ms <= 0:
        return "-"
    sec = ms / 1000.0
    if sec < 1.0:
        return f"{int(ms)}ms"
    if sec < 60.0:
        return f"{sec:.1f}s"
    mins, rem = divmod(int(sec), 60)
    if mins < 60:
        return f"{mins}m {rem:02d}s"
    hrs, mins = divmod(mins, 60)
    return f"{hrs}h {mins:02d}m"


def _fmt_time(ms: int | None) -> str:
    if not ms:
        return "-"
    try:
        return zone_clock_dt(ms).strftime("%m-%d %H:%M:%S")
    except Exception:
        return "-"


def _fmt_delta(curr: float, prev: float | None) -> str:
    if prev is None or prev <= 0:
        return ""
    pct = (curr - prev) / prev * 100.0
    sign = "+" if pct >= 0 else ""
    return f" ({sign}{pct:.0f}%)"


def _bar(ratio: float, width: int = 20) -> str:
    clamped = max(0.0, min(1.0, ratio))
    filled = int(round(clamped * width))
    return "█" * filled + "░" * (width - filled)


def _require_textual():
    try:
        import textual  # noqa: F401
    except ImportError:
        print(
            "TokenView TUI requires 'textual'. Install it with:\n"
            "  uv sync --extra tui\n"
            "  # or run directly:\n"
            "  uv run --extra tui tokenview",
            file=sys.stderr,
        )
        raise SystemExit(1)


def _build_app_classes():
    from textual import work
    from textual.app import App, ComposeResult
    from textual.binding import Binding
    from textual.containers import Container, Horizontal, Vertical, VerticalScroll
    from textual.screen import ModalScreen
    from textual.widgets import (
        DataTable,
        Footer,
        Header,
        Static,
        TabbedContent,
        TabPane,
    )

    class SessionDetailScreen(ModalScreen[None]):
        """Modal showing turn-by-turn details for a selected session."""

        BINDINGS = [
            Binding("escape", "dismiss_modal", "Close"),
            Binding("q", "dismiss_modal", "Close"),
        ]

        DEFAULT_CSS = """
        SessionDetailScreen {
            align: center middle;
            background: rgba(0, 0, 0, 0.72);
        }
        #session-modal {
            width: 94%;
            height: 88%;
            background: $surface;
            border: heavy $accent;
            padding: 1 2;
        }
        #session-meta {
            height: auto;
            margin-bottom: 1;
            padding: 1;
            background: $panel;
            border: solid $primary-background-lighten-2;
        }
        #session-turns {
            height: 1fr;
        }
        """

        def __init__(self, session_data: dict[str, Any]):
            super().__init__()
            self.session_data = session_data

        def compose(self) -> ComposeResult:
            s = self.session_data
            tot = s["totals"]
            switches = len(s.get("model_switches") or [])
            trunc = (
                f"  [yellow](showing last 1,000 of {s['total_turns']:,} turns)[/yellow]"
                if s.get("truncated")
                else ""
            )
            meta_text = (
                f"[bold cyan]{s['label']}[/bold cyan]  "
                f"[dim]({s['agent']} · {s['project']})[/dim]\n"
                f"Tokens: [bold]{_fmt_tokens(tot['tokens'])}[/bold]  |  "
                f"Cost: [bold green]{_fmt_cost(tot['cost'])}[/bold green]  |  "
                f"Turns: [bold]{tot['calls']:,}[/bold]  |  "
                f"Cache Hit: [bold]{_fmt_pct(tot['hit_rate'])}[/bold]  |  "
                f"Max Ctx: [bold]{_fmt_tokens(tot['max_context'])}[/bold]  |  "
                f"Model Switches: [bold]{switches}[/bold]{trunc}\n"
                f"[dim]Press Esc or q to close[/dim]"
            )
            with Vertical(id="session-modal"):
                yield Static(meta_text, id="session-meta")
                yield DataTable(id="session-turns", zebra_stripes=True)

        def on_mount(self) -> None:
            table = self.query_one("#session-turns", DataTable)
            table.cursor_type = "row"
            table.add_columns(
                "#",
                "Time",
                "Model",
                "Context",
                "Input",
                "Cache R",
                "Cache W",
                "Output",
                "Hit %",
                "TPS",
                "Cost",
            )
            for turn in self.session_data.get("turns", []):
                table.add_row(
                    str(turn["index"]),
                    _fmt_time(turn["time"]),
                    turn["model_label"],
                    _fmt_tokens(turn["context"]),
                    _fmt_tokens(turn["input"]),
                    _fmt_tokens(turn["cache_read"]),
                    _fmt_tokens(turn["cache_write"]),
                    _fmt_tokens(turn["output"]),
                    _fmt_pct(turn["hit_rate"]),
                    _fmt_tps(turn["tps"]),
                    _fmt_cost(turn["cost"]),
                )
            table.focus()

        def action_dismiss_modal(self) -> None:
            self.dismiss(None)

    class TokenViewApp(App[None]):
        """Interactive TUI dashboard for TokenView."""

        TITLE = f"TokenView TUI v{VERSION}"
        SUB_TITLE = "Local Coding Agent Token & Cache Analytics"

        TAB_ORDER = ("overview", "models", "cache", "sessions", "calls", "sources")
        TAB_FOCUS_TARGET = {
            "overview": "#overview-scroll",
            "models": "#models-table",
            "cache": "#cache-scroll",
            "sessions": "#sessions-table",
            "calls": "#calls-table",
            "sources": "#sources-table",
        }

        BINDINGS = [
            Binding("1", "switch_tab('overview')", "Overview"),
            Binding("2", "switch_tab('models')", "Models"),
            Binding("3", "switch_tab('cache')", "Cache"),
            Binding("4", "switch_tab('sessions')", "Sessions"),
            Binding("5", "switch_tab('calls')", "Calls"),
            Binding("6", "switch_tab('sources')", "Sources"),
            Binding("left", "prev_tab", "Prev Tab", show=False, priority=True),
            Binding("right", "next_tab", "Next Tab", show=False, priority=True),
            Binding("h", "prev_tab", "Prev Tab", show=False),
            Binding("l", "next_tab", "Next Tab", show=False),
            Binding("j", "nav_down", "Down", show=False),
            Binding("k", "nav_up", "Up", show=False),
            Binding("t", "cycle_range", "Range"),
            Binding("a", "cycle_agent_filter", "Agent"),
            Binding("r", "refresh_data", "Refresh"),
            Binding("s", "cycle_calls_sort", "Sort Calls"),
            Binding("c", "clear_filters", "Clear Filter"),
            Binding("q", "quit", "Quit"),
        ]

        DEFAULT_CSS = """
        Screen {
            background: $background;
        }
        #status-bar {
            height: 3;
            padding: 0 2;
            content-align: left middle;
            background: $panel;
            border-bottom: solid $primary-background-lighten-2;
        }
        #kpi-row {
            height: 5;
            margin: 1 1 0 1;
        }
        .kpi-card {
            width: 1fr;
            height: 100%;
            margin: 0 1 0 0;
            padding: 0 1;
            border: solid $primary-background-lighten-2;
            background: $surface;
            content-align: left middle;
        }
        .kpi-card:last-of-type {
            margin-right: 0;
        }
        .section-box {
            height: auto;
            margin: 1 1 0 1;
            padding: 1 2;
            border: solid $primary-background-lighten-2;
            background: $surface;
        }
        #overview-split {
            height: auto;
            margin: 1 1 1 1;
        }
        .split-pane {
            width: 1fr;
            height: auto;
            margin-right: 1;
            border: solid $primary-background-lighten-2;
            background: $surface;
            padding: 0 1 1 1;
        }
        .split-pane:last-of-type {
            margin-right: 0;
        }
        .pane-title {
            text-style: bold;
            color: $accent;
            margin: 1 0 0 0;
        }
        #models-table, #sessions-table, #calls-table, #sources-table {
            height: 1fr;
            margin: 1;
        }
        #agents-table, #projects-table {
            height: auto;
            max-height: 14;
        }
        .hint-bar {
            height: 1;
            margin: 0 1;
            color: $text-muted;
        }
        """

        def __init__(
            self,
            db_path: str | None = None,
            allow_ingest: bool = True,
            initial_range: str = "7d",
            lang: str = "en",
            demo: bool = False,
        ):
            super().__init__()
            self.db_path = db_path
            self.allow_ingest = allow_ingest
            self.time_range = initial_range if initial_range in RANGES else "7d"
            self.lang = lang
            self.demo = demo
            self.calls_sort = "time"
            self.filter_model = "all"
            self.filter_agent = "all"
            self._overview: dict[str, Any] | None = None
            self._calls: dict[str, Any] | None = None
            self._session_keys: list[tuple[str, str]] = []
            self._model_ids: list[str] = []
            self._loading = False
            self._last_updated = ""

        def compose(self) -> ComposeResult:
            yield Header(show_clock=True)
            yield Static("Loading TokenView data...", id="status-bar")
            with TabbedContent(initial="overview", id="tabs"):
                with TabPane("1 Overview", id="overview"):
                    with VerticalScroll(id="overview-scroll"):
                        with Horizontal(id="kpi-row"):
                            yield Static("", id="kpi-tokens", classes="kpi-card")
                            yield Static("", id="kpi-cost", classes="kpi-card")
                            yield Static("", id="kpi-calls", classes="kpi-card")
                            yield Static("", id="kpi-cache", classes="kpi-card")
                            yield Static("", id="kpi-speed", classes="kpi-card")
                        yield Static("", id="trend-box", classes="section-box")
                        yield Static("", id="insights-box", classes="section-box")
                        with Horizontal(id="overview-split"):
                            with Vertical(classes="split-pane"):
                                yield Static("Agents", classes="pane-title")
                                yield DataTable(id="agents-table", zebra_stripes=True)
                            with Vertical(classes="split-pane"):
                                yield Static("Projects", classes="pane-title")
                                yield DataTable(id="projects-table", zebra_stripes=True)
                with TabPane("2 Models", id="models"):
                    yield Static(
                        "↑/↓ select · Enter filter by model · ←/→ switch tabs · c clear filters",
                        classes="hint-bar",
                    )
                    yield DataTable(id="models-table", zebra_stripes=True)
                with TabPane("3 Cache", id="cache"):
                    with VerticalScroll(id="cache-scroll"):
                        yield Static("", id="cache-summary", classes="section-box")
                        yield Static("", id="context-hist", classes="section-box")
                        yield Static("", id="hourly-profile", classes="section-box")
                with TabPane("4 Sessions", id="sessions"):
                    yield Static(
                        "Press a to filter agent · Enter to inspect session · c to clear filters",
                        id="sessions-hint",
                        classes="hint-bar",
                    )
                    yield DataTable(id="sessions-table", zebra_stripes=True)
                with TabPane("5 Calls", id="calls"):
                    yield Static("", id="calls-hint", classes="hint-bar")
                    yield DataTable(id="calls-table", zebra_stripes=True)
                with TabPane("6 Sources", id="sources"):
                    yield Static(
                        "Detected local coding agent log sources · Press r to re-scan",
                        classes="hint-bar",
                    )
                    yield DataTable(id="sources-table", zebra_stripes=True)
            yield Footer()

        def on_mount(self) -> None:
            for tid in ("agents-table", "projects-table", "models-table", "sessions-table", "calls-table", "sources-table"):
                self.query_one(f"#{tid}", DataTable).cursor_type = "row"

            self.query_one("#agents-table", DataTable).add_columns(
                "Agent", "Calls", "Tokens", "Hit %", "Cost"
            )
            self.query_one("#projects-table", DataTable).add_columns(
                "Project", "Sessions", "Tokens", "Cost"
            )
            self.query_one("#models-table", DataTable).add_columns(
                "Model", "Provider", "Calls", "Tokens", "Fresh", "Output", "Hit %", "Avg Ctx", "TPS", "Cost", "$/1M"
            )
            self.query_one("#sessions-table", DataTable).add_columns(
                "Session", "Agent", "Project", "Calls", "Tokens", "Hit %", "Max Ctx", "Duration", "Cost"
            )
            self.query_one("#calls-table", DataTable).add_columns(
                "Time", "Agent", "Model", "Kind", "Context", "Input", "Cache R", "Cache W", "Output", "Hit %", "TPS", "Cost"
            )
            self.query_one("#sources-table", DataTable).add_columns(
                "Status", "Source", "Calls", "Sessions", "Detail"
            )

            self.call_after_refresh(self._focus_active_tab)
            self._load_data(force_ingest=self.allow_ingest, show_cached_first=True)

        def _query_params(self) -> dict[str, list[str]]:
            params: dict[str, list[str]] = {
                "range": [self.time_range],
                "lang": [self.lang],
            }
            if self.filter_model != "all":
                params["model"] = [self.filter_model]
            if self.filter_agent != "all":
                params["agent"] = [self.filter_agent]
            return params

        def _query_db(self) -> tuple[dict[str, Any], dict[str, Any]]:
            conn = open_db(db_path=self.db_path)
            try:
                q = self._query_params()
                overview = build_overview(conn, q)
                calls_q = dict(q)
                calls_q["sort"] = [self.calls_sort]
                calls_q["limit"] = ["150"]
                calls = build_calls(conn, calls_q)
                return overview, calls
            finally:
                conn.close()

        @work(thread=True, exclusive=True)
        def _load_data(self, force_ingest: bool = False, show_cached_first: bool = False) -> None:
            self._loading = True
            started = time.time()
            try:
                if show_cached_first and self.allow_ingest:
                    cached_ov, cached_calls = self._query_db()
                    if cached_ov["totals"]["calls"] > 0:
                        self.call_from_thread(
                            self._apply_data, cached_ov, cached_calls, time.time() - started, "Scanning logs..."
                        )
                if self.allow_ingest:
                    def _on_progress(name: str, idx: int, total: int) -> None:
                        self.call_from_thread(
                            self._update_status_bar,
                            f"[yellow]Scanning {name} ({idx}/{total})...[/yellow]",
                        )
                    ensure_fresh(force=force_ingest, db_path=self.db_path, on_progress=_on_progress)
                else:
                    self.call_from_thread(self._update_status_bar, "Loading...")
                overview, calls = self._query_db()
                elapsed = time.time() - started
                self.call_from_thread(self._apply_data, overview, calls, elapsed)
            except Exception as exc:
                self.call_from_thread(self._update_status_bar, f"[bold red]Error:[/bold red] {exc}")
            finally:
                self._loading = False

        def _update_status_bar(self, note: str = "") -> None:
            mode = "[bold magenta]DEMO[/bold magenta] · " if self.demo else ""
            filt_parts = []
            if self.filter_model != "all":
                filt_parts.append(f"model={self.filter_model}")
            if self.filter_agent != "all":
                filt_parts.append(f"agent={self.filter_agent}")
            filt_txt = f"  |  Filter: [yellow]{', '.join(filt_parts)}[/yellow]" if filt_parts else ""
            suffix = f"  |  {note}" if note else (f"  |  [dim]{self._last_updated}[/dim]" if self._last_updated else "")
            self.query_one("#status-bar", Static).update(
                f"{mode}Range: [bold cyan]{self.time_range}[/bold cyan]{filt_txt}{suffix}"
            )

        def _apply_data(
            self, overview: dict[str, Any], calls: dict[str, Any], elapsed: float, status_note: str = ""
        ) -> None:
            self._overview = overview
            self._calls = calls
            self._last_updated = f"Updated in {elapsed:.2f}s ({overview['timezone']['label_en']})"
            self._update_status_bar(status_note)
            self._render_overview(overview)
            self._render_models(overview)
            self._render_cache(overview)
            self._render_sessions(overview)
            self._render_calls(calls)
            self._render_sources(overview)

        def _render_overview(self, ov: dict[str, Any]) -> None:
            tot = ov["totals"]
            prev = ov.get("previous")

            tok_delta = _fmt_delta(tot["tokens"], prev["tokens"] if prev else None)
            cost_delta = _fmt_delta(tot["cost"], prev["cost"] if prev else None)

            self.query_one("#kpi-tokens", Static).update(
                f"[dim]Total Tokens[/dim]\n[bold cyan]{_fmt_tokens(tot['tokens'])}[/bold cyan]{tok_delta}\n"
                f"[dim]Fresh {_fmt_tokens(tot['fresh'])}[/dim]"
            )
            self.query_one("#kpi-cost", Static).update(
                f"[dim]Estimated Cost[/dim]\n[bold green]{_fmt_cost(tot['cost'])}[/bold green]{cost_delta}\n"
                f"[dim]Out {_fmt_tokens(tot['output'])}[/dim]"
            )
            self.query_one("#kpi-calls", Static).update(
                f"[dim]Calls / Sessions[/dim]\n[bold]{tot['calls']:,}[/bold] / [bold]{ov['sessions_total']:,}[/bold]\n"
                f"[dim]Avg Ctx {_fmt_tokens(tot['avg_context'])}[/dim]"
            )
            self.query_one("#kpi-cache", Static).update(
                f"[dim]Cache Hit Rate[/dim]\n[bold yellow]{_fmt_pct(tot['hit_rate'])}[/bold yellow]\n"
                f"[dim]R {_fmt_tokens(tot['cache_read'])} · W {_fmt_tokens(tot['cache_write'])}[/dim]"
            )
            self.query_one("#kpi-speed", Static).update(
                f"[dim]Speed / Max Ctx[/dim]\n[bold]{_fmt_tps(tot['tps'])}[/bold]\n"
                f"[dim]Max {_fmt_tokens(tot['max_context'])}[/dim]"
            )

            # Trend chart from buckets (show last 14 buckets)
            buckets = ov.get("buckets") or []
            recent = buckets[-14:]
            max_tok = max((b["tokens"] for b in recent), default=0) or 1
            trend_lines = ["[bold cyan]Usage Trend[/bold cyan]  [dim](recent buckets)[/dim]"]
            if not recent or all(b["tokens"] == 0 for b in recent):
                trend_lines.append("[dim]No activity in selected range.[/dim]")
            else:
                for b in recent:
                    key = b["key"][-11:] if len(b["key"]) > 11 else b["key"]
                    bar = _bar(b["tokens"] / max_tok, width=28)
                    trend_lines.append(
                        f"  [dim]{key:>11}[/dim]  [cyan]{bar}[/cyan]  "
                        f"{_fmt_tokens(b['tokens']):>7}  [green]{_fmt_cost(b['cost']):>8}[/green]  "
                        f"[dim]{b['calls']:>5} calls[/dim]"
                    )
            self.query_one("#trend-box", Static).update("\n".join(trend_lines))

            # Insights
            insights = ov.get("insights") or []
            ins_lines = ["[bold cyan]Insights[/bold cyan]"]
            for ins in insights:
                lvl = ins.get("level", "info")
                badge = {"warn": "[yellow]![/yellow]", "good": "[green]+[/green]"}.get(lvl, "[cyan]•[/cyan]")
                ins_lines.append(f"  {badge} [bold]{ins['title']}[/bold] — [dim]{ins['detail']}[/dim]")
            self.query_one("#insights-box", Static).update("\n".join(ins_lines))

            # Agents table
            at = self.query_one("#agents-table", DataTable)
            at.clear()
            self._agent_ids = []
            for a in (ov.get("by_agent") or [])[:12]:
                self._agent_ids.append(a["id"])
                at.add_row(
                    a["label"],
                    f"{a['calls']:,}",
                    _fmt_tokens(a["tokens"]),
                    _fmt_pct(a["hit_rate"]),
                    _fmt_cost(a["cost"]),
                )

            # Projects table
            pt = self.query_one("#projects-table", DataTable)
            pt.clear()
            for p in (ov.get("by_project") or [])[:12]:
                pt.add_row(
                    p["label"],
                    f"{p['sessions']:,}",
                    _fmt_tokens(p["tokens"]),
                    _fmt_cost(p["cost"]),
                )

        def _render_models(self, ov: dict[str, Any]) -> None:
            table = self.query_one("#models-table", DataTable)
            table.clear()
            self._model_ids = []
            for m in ov.get("by_model") or []:
                self._model_ids.append(m["id"])
                cost_str = _fmt_cost(m["cost"]) if m["priced"] else "[dim]unpriced[/dim]"
                blended = f"${m['blended_rate']:.2f}" if m["priced"] else "-"
                table.add_row(
                    m["label"],
                    m["provider"],
                    f"{m['calls']:,}",
                    _fmt_tokens(m["tokens"]),
                    _fmt_tokens(m["fresh"]),
                    _fmt_tokens(m["output"]),
                    _fmt_pct(m["hit_rate"]),
                    _fmt_tokens(m["avg_context"]),
                    _fmt_tps(m["tps"]),
                    cost_str,
                    blended,
                )

        def _render_cache(self, ov: dict[str, Any]) -> None:
            tot = ov["totals"]
            parts = tot.get("cost_parts") or {}
            wr = f"{tot['write_read']:.2f}x" if tot.get("write_read") is not None else "-"
            c_write = tot["cache_write"]
            c_write_1h = tot["cache_write_1h"]
            c_write_5m = max(0, c_write - c_write_1h)
            summary = (
                "[bold cyan]Cache Efficiency Summary[/bold cyan]\n"
                f"  Hit Rate: [bold yellow]{_fmt_pct(tot['hit_rate'])}[/bold yellow]   |   "
                f"Read/Write Ratio: [bold]{wr}[/bold]\n"
                f"  Cache Read: [bold]{_fmt_tokens(tot['cache_read'])}[/bold] ({_fmt_cost(parts.get('cache_read'))})   |   "
                f"Cache Write: [bold]{_fmt_tokens(c_write)}[/bold] ({_fmt_cost(parts.get('cache_write'))}) "
                f"[dim](5m: {_fmt_tokens(c_write_5m)} · 1h: {_fmt_tokens(c_write_1h)})[/dim]\n"
                f"  Fresh Input: [bold]{_fmt_tokens(tot['input'])}[/bold] ({_fmt_cost(parts.get('input'))})   |   "
                f"Output: [bold]{_fmt_tokens(tot['output'])}[/bold] ({_fmt_cost(parts.get('output'))})"
            )
            self.query_one("#cache-summary", Static).update(summary)

            hist = ov.get("context_histogram") or []
            max_calls = max((b["calls"] for b in hist), default=0) or 1
            hist_lines = ["[bold cyan]Context Window Distribution[/bold cyan]"]
            for b in hist:
                bar = _bar(b["calls"] / max_calls, width=26)
                hist_lines.append(
                    f"  {b['label']:>9}  [yellow]{bar}[/yellow]  "
                    f"{b['calls']:>6,} calls  {_fmt_tokens(b['tokens']):>8}  "
                    f"Hit {_fmt_pct(b['hit_rate']):>5}  [green]{_fmt_cost(b['cost']):>8}[/green]"
                )
            self.query_one("#context-hist", Static).update("\n".join(hist_lines))

            hourly = ov.get("hourly_profile") or []
            max_hr = max((h["tokens"] for h in hourly), default=0) or 1
            hr_lines = ["[bold cyan]Hourly Activity Profile (00h–23h)[/bold cyan]"]
            for h in hourly:
                if h["calls"] == 0:
                    continue
                bar = _bar(h["tokens"] / max_hr, width=24)
                hr_lines.append(
                    f"  {h['hour']:02d}:00  [cyan]{bar}[/cyan]  "
                    f"{_fmt_tokens(h['tokens']):>8}  {h['calls']:>5,} calls  "
                    f"Hit {_fmt_pct(h['hit_rate']):>5}"
                )
            if len(hr_lines) == 1:
                hr_lines.append("  [dim]No hourly activity in selected range.[/dim]")
            self.query_one("#hourly-profile", Static).update("\n".join(hr_lines))

        def _render_sessions(self, ov: dict[str, Any]) -> None:
            sessions = ov.get("by_session") or []
            total_sessions = ov.get("sessions_total", len(sessions))
            agent_badge = (
                "[bold cyan]All[/bold cyan]"
                if self.filter_agent == "all"
                else f"[bold yellow]{self.filter_agent}[/bold yellow]"
            )
            count_txt = (
                f"Showing {len(sessions):,} of {total_sessions:,} sessions"
                if len(sessions) < total_sessions
                else f"{len(sessions):,} sessions"
            )
            self.query_one("#sessions-hint", Static).update(
                f"{count_txt} · Agent: {agent_badge} · Press a to filter agent · Enter to inspect · c to clear"
            )
            table = self.query_one("#sessions-table", DataTable)
            table.clear()
            self._session_keys = []
            for s in sessions:
                self._session_keys.append((s["source"], s["id"]))
                title = s["label"]
                if len(title) > 36:
                    title = title[:35] + "…"
                table.add_row(
                    title,
                    s["agent"],
                    s["project"],
                    f"{s['calls']:,}",
                    _fmt_tokens(s["tokens"]),
                    _fmt_pct(s["hit_rate"]),
                    _fmt_tokens(s["max_context"]),
                    _fmt_duration(s.get("duration_ms")),
                    _fmt_cost(s["cost"]),
                )

        def _render_calls(self, calls: dict[str, Any]) -> None:
            self.query_one("#calls-hint", Static).update(
                f"Showing {len(calls['rows'])} of {calls['total']:,} calls · "
                f"Sorted by [bold cyan]{calls['sort']}[/bold cyan] ({calls['dir']}) · Press s to change sort"
            )
            table = self.query_one("#calls-table", DataTable)
            table.clear()
            for r in calls.get("rows") or []:
                table.add_row(
                    _fmt_time(r["time"]),
                    r["agent"],
                    r["model_label"],
                    r["kind"],
                    _fmt_tokens(r["context"]),
                    _fmt_tokens(r["input"]),
                    _fmt_tokens(r["cache_read"]),
                    _fmt_tokens(r["cache_write"]),
                    _fmt_tokens(r["output"]),
                    _fmt_pct(r["hit_rate"]),
                    _fmt_tps(r["tps"]),
                    _fmt_cost(r["cost"]),
                )

        def _render_sources(self, ov: dict[str, Any]) -> None:
            table = self.query_one("#sources-table", DataTable)
            table.clear()
            rank = {"ok": 0, "empty": 1, "none": 2}
            sources = sorted(ov.get("sources") or [], key=lambda s: (rank.get(s["state"], 3), -s.get("calls", 0)))
            for s in sources:
                st = s["state"]
                badge = {"ok": "[green]OK[/green]", "empty": "[yellow]EMPTY[/yellow]"}.get(st, "[dim]NONE[/dim]")
                table.add_row(
                    badge,
                    s["label"],
                    f"{s.get('calls', 0):,}",
                    f"{s.get('sessions', 0):,}",
                    s.get("detail_en", ""),
                )

        def on_data_table_row_selected(self, event: DataTable.RowSelected) -> None:
            tid = event.data_table.id
            idx = event.cursor_row
            if tid == "sessions-table" and 0 <= idx < len(self._session_keys):
                source, sess_id = self._session_keys[idx]
                self._open_session_modal(source, sess_id)
            elif tid == "models-table" and 0 <= idx < len(self._model_ids):
                chosen = self._model_ids[idx]
                self.filter_model = "all" if self.filter_model == chosen else chosen
                self._load_data(force_ingest=False)
            elif tid == "agents-table" and 0 <= idx < len(getattr(self, "_agent_ids", [])):
                chosen = self._agent_ids[idx]
                self.filter_agent = "all" if self.filter_agent == chosen else chosen
                self._load_data(force_ingest=False)

        @work(thread=True)
        def _open_session_modal(self, source: str, sess_id: str) -> None:
            try:
                conn = open_db(db_path=self.db_path)
                try:
                    data = build_session(conn, {"source": [source], "id": [sess_id]})
                finally:
                    conn.close()
                self.call_from_thread(self.push_screen, SessionDetailScreen(data))
            except Exception as exc:
                self.call_from_thread(self._update_status_bar, f"[bold red]Session load failed:[/bold red] {exc}")

        def _focus_active_tab(self, tab_id: str | None = None) -> None:
            active = tab_id or self.query_one("#tabs", TabbedContent).active
            selector = self.TAB_FOCUS_TARGET.get(active)
            if not selector:
                return
            try:
                self.query_one(selector).focus()
            except Exception:
                pass

        def on_tabbed_content_tab_activated(self, event: TabbedContent.TabActivated) -> None:
            pane_id = event.pane.id if event.pane else None
            self.call_after_refresh(self._focus_active_tab, pane_id)

        def action_switch_tab(self, tab_id: str) -> None:
            self.query_one("#tabs", TabbedContent).active = tab_id
            self.call_after_refresh(self._focus_active_tab, tab_id)

        def action_prev_tab(self) -> None:
            if len(self.screen_stack) > 1:
                return
            tabs = self.query_one("#tabs", TabbedContent)
            idx = self.TAB_ORDER.index(tabs.active) if tabs.active in self.TAB_ORDER else 0
            target = self.TAB_ORDER[(idx - 1) % len(self.TAB_ORDER)]
            self.action_switch_tab(target)

        def action_next_tab(self) -> None:
            if len(self.screen_stack) > 1:
                return
            tabs = self.query_one("#tabs", TabbedContent)
            idx = self.TAB_ORDER.index(tabs.active) if tabs.active in self.TAB_ORDER else 0
            target = self.TAB_ORDER[(idx + 1) % len(self.TAB_ORDER)]
            self.action_switch_tab(target)

        def action_nav_down(self) -> None:
            focused = self.focused
            if isinstance(focused, DataTable):
                focused.action_cursor_down()
            elif isinstance(focused, VerticalScroll):
                focused.scroll_down(animate=False)

        def action_nav_up(self) -> None:
            focused = self.focused
            if isinstance(focused, DataTable):
                focused.action_cursor_up()
            elif isinstance(focused, VerticalScroll):
                focused.scroll_up(animate=False)

        def action_cycle_range(self) -> None:
            idx = (RANGES.index(self.time_range) + 1) % len(RANGES)
            self.time_range = RANGES[idx]
            self._load_data(force_ingest=False)

        def action_cycle_agent_filter(self) -> None:
            agents = (self._overview or {}).get("filters", {}).get("agents") or []
            agent_ids = [a["value"] for a in agents if a.get("value")]
            choices = ["all", *agent_ids]
            if len(choices) <= 1:
                return
            idx = (choices.index(self.filter_agent) + 1) % len(choices) if self.filter_agent in choices else 1
            self.filter_agent = choices[idx]
            self._load_data(force_ingest=False)

        def action_refresh_data(self) -> None:
            self._load_data(force_ingest=self.allow_ingest)

        def action_cycle_calls_sort(self) -> None:
            idx = (CALL_SORTS.index(self.calls_sort) + 1) % len(CALL_SORTS)
            self.calls_sort = CALL_SORTS[idx]
            self._load_data(force_ingest=False)

        def action_clear_filters(self) -> None:
            if self.filter_model != "all" or self.filter_agent != "all":
                self.filter_model = "all"
                self.filter_agent = "all"
                self._load_data(force_ingest=False)

    return TokenViewApp, SessionDetailScreen


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="TokenView interactive terminal UI (TUI)")
    parser.add_argument(
        "--range",
        dest="time_range",
        choices=RANGES,
        default="7d",
        help="Initial time window (default: 7d)",
    )
    parser.add_argument("--no-ingest", action="store_true", help="Skip scanning local agent logs")
    parser.add_argument("--data-dir", default=None, help="Directory for tokenview.db and local config/price overrides")
    parser.add_argument("--db", default=None, help="Optional custom SQLite cache path")
    parser.add_argument("--demo", action="store_true", help="Run with an isolated synthetic demo dataset")
    parser.add_argument("--lang", choices=("en", "zh"), default="en", help="Language for insights (default: en)")
    return parser


def main(argv=None):
    _require_textual()
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    demo_ctx = None
    db_target = args.db
    allow_ingest = not args.no_ingest
    try:
        if args.demo:
            from .demo import populate_demo_db

            demo_ctx = tempfile.TemporaryDirectory(prefix="tokenview_demo_")
            set_data_dir(demo_ctx.name)
            db_target = str(Path(demo_ctx.name) / "tokenview.db")
            allow_ingest = False
            populate_demo_db(db_target)
        else:
            if args.data_dir:
                set_data_dir(args.data_dir)
            init_db(db_path=db_target)

        set_allow_ingest(allow_ingest)
        app_cls, _ = _build_app_classes()
        app = app_cls(
            db_path=db_target,
            allow_ingest=allow_ingest,
            initial_range=args.time_range,
            lang=args.lang,
            demo=args.demo,
        )
        app.run()
    finally:
        if demo_ctx is not None:
            demo_ctx.cleanup()
