"""Interactive Textual terminal."""
from __future__ import annotations

from pathlib import Path

from rich.console import Group
from rich.text import Text
from textual import on, work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, VerticalScroll
from textual.widgets import Footer, Header, Input, Label, Select, Static, TabbedContent, TabPane

from . import options as O
from . import views as V
from .cli import collect_chains
from .config import Config
from .data import Provider
from .engine import Snapshot, build_snapshot, option_view
from .portfolio import load_portfolio, scenario_grid, value_portfolio

CSS = """
Screen { background: #0b0e14; }
TabPane { padding: 0 1; }
.toolbar { height: 3; padding: 0 0 0 0; }
.toolbar Select { width: 22; }
.toolbar Input { width: 30; }
.toolbar Label { padding: 1 1 0 1; color: $text-muted; }
VerticalScroll { height: 1fr; }
#status { height: auto; color: $text-muted; }
"""


class Terminal(App):
    TITLE = "BTC Treasury Terminal"
    CSS = CSS
    BINDINGS = [
        Binding("r", "refresh", "Refresh"),
        Binding("1", "tab('dash')", "Dashboard"),
        Binding("2", "tab('val')", "Treasury+Prefs"),
        Binding("3", "tab('opt')", "Options"),
        Binding("4", "tab('scr')", "Screener"),
        Binding("5", "tab('sig')", "Scanner"),
        Binding("6", "tab('pf')", "Portfolio"),
        Binding("q", "quit", "Quit"),
    ]

    def __init__(self, cfg: Config, provider: Provider, portfolio_path: str = "portfolio.yaml"):
        super().__init__()
        self.cfg = cfg
        self.p = provider
        self.portfolio_path = portfolio_path
        self.snap: Snapshot | None = None
        self.opt_sym = cfg.options_underlyings[0] if cfg.options_underlyings else "MSTR"
        self.sub_title = f"source: {provider.name}"

    def compose(self) -> ComposeResult:
        yield Header(show_clock=True)
        with TabbedContent(initial="dash"):
            with TabPane("1 Dashboard", id="dash"):
                yield VerticalScroll(Static("Loading market data…", id="dash_body"))
            with TabPane("2 Treasury & Prefs", id="val"):
                yield VerticalScroll(Static("", id="val_body"))
            with TabPane("3 Options", id="opt"):
                with Horizontal(classes="toolbar"):
                    yield Label("Underlying")
                    yield Select([(s, s) for s in self.cfg.options_underlyings], value=self.opt_sym,
                                 allow_blank=False, id="opt_sym")
                    yield Label("Expiry")
                    yield Select([], id="opt_exp", prompt="nearest ~30d")
                yield VerticalScroll(Static("", id="opt_body"))
            with TabPane("4 Screener", id="scr"):
                with Horizontal(classes="toolbar"):
                    yield Label("Underlying")
                    yield Select([(s, s) for s in self.cfg.options_underlyings], value=self.opt_sym,
                                 allow_blank=False, id="scr_sym")
                    yield Label("Max DTE")
                    yield Select([(str(d), d) for d in (14, 30, 45, 60, 90, 180)], value=60,
                                 allow_blank=False, id="scr_dte")
                yield VerticalScroll(Static("", id="scr_body"))
            with TabPane("5 Scanner", id="sig"):
                yield VerticalScroll(Static("", id="sig_body"))
            with TabPane("6 Portfolio", id="pf"):
                with Horizontal(classes="toolbar"):
                    yield Label("File")
                    yield Input(self.portfolio_path, id="pf_path")
                    yield Label("Vol shift")
                    yield Select([(f"{x:+d} pts", x) for x in (-20, -10, 0, 10, 20)], value=0,
                                 allow_blank=False, id="pf_iv")
                yield VerticalScroll(Static("", id="pf_body"))
        yield Footer()

    def on_mount(self) -> None:
        self.load_all()
        secs = int(self.cfg.settings.get("refresh_seconds", 300))
        if secs > 0:
            self.set_interval(secs, self.action_refresh)

    # ------------------------------------------------------------------
    def action_tab(self, tab: str) -> None:
        self.query_one(TabbedContent).active = tab

    def action_refresh(self) -> None:
        self.p.refresh()
        self.notify("Refreshing…", timeout=2)
        self.load_all()

    def _set(self, wid: str, renderable) -> None:
        self.query_one(f"#{wid}", Static).update(renderable)

    @work(thread=True, exclusive=True, group="snap")
    def load_all(self) -> None:
        try:
            snap = build_snapshot(self.p, self.cfg)
        except Exception as e:  # keep the app alive
            self.call_from_thread(self._set, "dash_body", Text(f"Failed to load data: {e}", style="red"))
            return
        self.snap = snap
        self.call_from_thread(self._render_snapshot)
        self.load_options()
        self.load_screener()

    def _render_snapshot(self) -> None:
        s = self.snap
        self._set("dash_body", V.dashboard(s, self.cfg, self.p.name))
        self._set("val_body", Group(V.treasury_table(s), V.prefs_table(s), V.vol_table(s), V.DISCLAIMER))
        self._set("sig_body", Group(V.status_lines(s, self.p.name), V.signals_table(s), V.DISCLAIMER))
        self.render_portfolio()

    # options -----------------------------------------------------------
    @on(Select.Changed, "#opt_sym")
    def _opt_sym(self, ev: Select.Changed) -> None:
        self.opt_sym = str(ev.value)
        self.query_one("#opt_exp", Select).clear()
        self.load_options()

    @on(Select.Changed, "#opt_exp")
    def _opt_exp(self, ev: Select.Changed) -> None:
        if ev.value is not Select.BLANK:
            self.load_options(str(ev.value))

    @work(thread=True, exclusive=True, group="opt")
    def load_options(self, expiry: str | None = None) -> None:
        sym = self.opt_sym
        self.call_from_thread(self._set, "opt_body", Text(f"Loading {sym} options…", style="dim"))
        try:
            exps = self.p.expirations(sym)
            if not exps:
                self.call_from_thread(self._set, "opt_body", Text(f"No listed options for {sym}.", style="yellow"))
                return
            v = option_view(self.p, self.cfg, sym, expiry)
            ts = O.term_structure(self.p, sym, self.cfg.risk_free, 10)
            unusual = O.unusual_activity(collect_chains(self.p, self.cfg, sym, 120, 8), 1.5, 100, O.multiplier(sym, self.p))
        except Exception as e:
            self.call_from_thread(self._set, "opt_body", Text(f"{sym} options failed: {e}", style="red"))
            return

        def render():
            sel = self.query_one("#opt_exp", Select)
            if expiry is None:
                with sel.prevent(Select.Changed):
                    sel.set_options([(e, e) for e in exps])
            parts = [V.chain_table(v)] if v else []
            parts += [V.term_table(ts, sym)]
            if not unusual.empty:
                parts.append(V.unusual_table(unusual, sym))
            parts.append(Text("Net GEX assumes dealers are long calls / short puts: a heuristic, not observed positioning.",
                              style="dim italic"))
            self._set("opt_body", Group(*parts))

        self.call_from_thread(render)

    # screener ----------------------------------------------------------
    @on(Select.Changed, "#scr_sym")
    @on(Select.Changed, "#scr_dte")
    def _scr_changed(self, _ev) -> None:
        self.load_screener()

    @work(thread=True, exclusive=True, group="scr")
    def load_screener(self) -> None:
        sym = str(self.query_one("#scr_sym", Select).value)
        dte = int(self.query_one("#scr_dte", Select).value)
        self.call_from_thread(self._set, "scr_body", Text(f"Screening {sym}…", style="dim"))
        try:
            df = collect_chains(self.p, self.cfg, sym, dte)
            if df.empty:
                self.call_from_thread(self._set, "scr_body", Text(f"No {sym} options within {dte}d.", style="yellow"))
                return
            d = O.premium_screen(df, self.p.option_spot(sym))
        except Exception as e:
            self.call_from_thread(self._set, "scr_body", Text(f"Screener failed: {e}", style="red"))
            return
        body = Group(V.screen_table(d[d["type"] == "put"], sym + " puts", 15),
                     V.screen_table(d[d["type"] == "call"], sym + " calls", 15),
                     Text("Yields assume a fill at the bid. Puts are cash-secured at the strike; calls are covered by stock "
                          "at spot. Delta 0.10-0.35.", style="dim italic"))
        self.call_from_thread(self._set, "scr_body", body)

    # portfolio ---------------------------------------------------------
    @on(Input.Submitted, "#pf_path")
    def _pf_path(self, ev: Input.Submitted) -> None:
        self.portfolio_path = ev.value
        self.render_portfolio()

    @on(Select.Changed, "#pf_iv")
    def _pf_iv(self, _ev) -> None:
        self.render_portfolio()

    def render_portfolio(self) -> None:
        if not self.snap:
            return
        path = Path(self.portfolio_path)
        if not path.exists():
            self._set("pf_body", Text(f"{path} not found. Run `btcterm init-portfolio` to create an example, "
                                      f"or type a path above and press Enter.", style="yellow"))
            return
        try:
            rep = value_portfolio(load_portfolio(path), self.snap, self.cfg, self.p)
            iv = int(self.query_one("#pf_iv", Select).value) / 100
            grid = scenario_grid(rep, iv_shift=iv, r=self.cfg.risk_free)
            self._set("pf_body", Group(V.portfolio_view(rep, grid), V.DISCLAIMER))
        except Exception as e:
            self._set("pf_body", Text(f"Portfolio error: {e}", style="red"))


def run(cfg: Config, provider: Provider) -> None:
    Terminal(cfg, provider).run()
