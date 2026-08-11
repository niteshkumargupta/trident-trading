"""Trident CLI.

Only the commands that actually work are registered. Commands planned for later
milestones are listed by ``trident roadmap`` rather than stubbed out — a CLI command that
exists but does nothing is worse than one that is honestly absent.
"""

from __future__ import annotations

import typer
from rich.console import Console
from rich.table import Table

from trident import __version__

app = typer.Typer(
    name="trident",
    help="Crypto trading framework for spot and USDT-M perpetual futures.",
    no_args_is_help=True,
    add_completion=False,
)
console = Console()


@app.command()
def version() -> None:
    """Print the installed version."""
    console.print(f"trident {__version__}")


@app.command()
def demo(
    bars: int = typer.Option(3000, help="Number of synthetic bars to generate."),
    timeframe: str = typer.Option("4h", help="Bar interval."),
    cash: float = typer.Option(10_000.0, help="Starting equity in USDT."),
    leverage: float = typer.Option(3.0, help="Leverage for the perp position."),
    seed: int = typer.Option(7, help="RNG seed for the synthetic price path."),
    slippage_bps: float = typer.Option(1.5, help="Modelled slippage in basis points."),
) -> None:
    """Run a backtest on synthetic data. No network access required."""

    from trident import (
        InstrumentId,
        InstrumentKind,
        InstrumentRegistry,
        MemoryFeed,
        run_backtest,
        synthetic_instrument,
    )
    from trident.data.synthetic import funding_series, gbm_bars, mark_series
    from trident.strategy.builtin.trend import EmaCrossTrend

    perp = InstrumentId("binance", "BTC", "USDT", InstrumentKind.PERP)
    registry = InstrumentRegistry()
    registry.add(synthetic_instrument(perp, price_tick="0.10", qty_step="0.001"))

    data = gbm_bars(perp, n=bars, timeframe=timeframe, seed=seed)
    feed = MemoryFeed()
    feed.add(perp, data)
    feed.add(perp, funding_series(data))
    feed.add(perp, mark_series(data))

    result = run_backtest(
        EmaCrossTrend(),
        feed,
        registry,
        initial_cash=cash,
        leverage=leverage,
        slippage_bps=slippage_bps,
    )
    console.print(result.summary())


@app.command()
def roadmap() -> None:
    """Show which milestones are shipped and which commands are still to come."""
    t = Table(title="Trident milestones", show_lines=False)
    t.add_column("#", justify="right", style="dim")
    t.add_column("Milestone")
    t.add_column("Status")
    t.add_column("CLI commands")
    rows = [
        ("1", "Core, event engine, reality models", "[green]shipped[/green]", "demo"),
        ("2", "Parquet store + CCXT downloader", "planned", "download, data-info"),
        ("3", "Venue adapters, paper, live, shadow", "planned", "paper, trade, shadow"),
        ("4", "Executors and risk engine", "planned", "—"),
        (
            "5",
            "Vector engine, hyperopt, walk-forward",
            "planned",
            "backtest, optimize, walkforward, lookahead-analysis",
        ),
        ("6", "Strategy library", "planned", "—"),
        ("7", "LLM agent layer", "planned", "signal"),
        ("8", "RL environments", "planned", "rl-train, rl-eval"),
        ("9", "API and dashboard", "planned", "serve, plot"),
        ("10", "Regime-conditional evaluation compass", "planned", "compass"),
    ]
    for r in rows:
        t.add_row(*r)
    console.print(t)
    console.print("\nFull detail: https://github.com/niteshkumargupta/trident-trading/blob/main/ROADMAP.md")


@app.command()
def fidelity() -> None:
    """Explain the fidelity ladder stamped on every RunResult."""
    from trident.core.enums import Fidelity

    t = Table(title="Simulation fidelity", show_lines=False)
    t.add_column("Tag")
    t.add_column("Score", justify="right")
    t.add_column("What it means")
    meanings = {
        Fidelity.BAR_APPROX: "OHLC only. No queue position, no book depth. Treat "
        "maker-heavy strategies as unvalidated.",
        Fidelity.BAR_DETAIL: "OHLC plus finer intrabar bars; fill prices are bounded "
        "more tightly but there is still no book.",
        Fidelity.TAPE: "Trade prints. Makers fill only when the tape trades through the level.",
        Fidelity.L2_TOUCH: "L2 book, fill on touch. No queue position estimate.",
        Fidelity.L2_QUEUE: "L2 book with a queue-position estimate. The highest "
        "fidelity a simulation reaches.",
        Fidelity.LIVE: "Real venue fills.",
    }
    for f in Fidelity:
        t.add_row(f.label, str(int(f)), meanings[f])
    console.print(t)


if __name__ == "__main__":
    app()
