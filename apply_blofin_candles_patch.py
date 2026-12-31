from __future__ import annotations

import argparse
import py_compile
import re
import shutil
from datetime import datetime
from pathlib import Path


def backup(path: Path) -> Path:
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    target = path.with_name(f"{path.name}.bak_blofin_{stamp}")
    shutil.copy2(path, target)
    return target


def patch_vrect_yrefs(path: Path) -> int:
    """
    Prevent Plotly from producing `y domain domain`.

    Plotly's add_vrect helper appends " domain" internally. Passing
    yref="y domain" therefore creates an invalid reference. Only change yref
    while inside an add_vrect call; ordinary add_shape calls remain untouched.
    """
    if not path.exists():
        return 0

    lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
    changed = 0
    inside = False
    depth = 0
    output: list[str] = []

    for line in lines:
        if not inside and re.search(r"\.add_vrect\s*\(", line):
            inside = True
            depth = 0

        if inside:
            replacement = re.sub(
                r"""yref\s*=\s*(['"])y(?:\d+)?\s+domain\1""",
                'yref="y"',
                line,
            )
            if replacement != line:
                changed += 1
                line = replacement

            depth += line.count("(") - line.count(")")
            if depth <= 0:
                inside = False
                depth = 0

        output.append(line)

    if changed:
        path.write_text("".join(output), encoding="utf-8")
    return changed


def ensure_env(path: Path) -> None:
    existing = path.read_text(encoding="utf-8") if path.exists() else ""
    additions = []
    values = {
        "BLOFIN_API_BASE_URL": "https://openapi.blofin.com",
        "BLOFIN_MARKET_TIMEOUT_SECONDS": "10",
        "BLOFIN_CANDLE_SOURCE": "trade",
    }
    for key, value in values.items():
        if not re.search(rf"(?m)^\s*{re.escape(key)}\s*=", existing):
            additions.append(f"{key}={value}")

    if additions:
        with path.open("a", encoding="utf-8") as handle:
            if existing and not existing.endswith("\n"):
                handle.write("\n")
            handle.write("\n# BloFin public futures market data\n")
            handle.write("\n".join(additions) + "\n")


def main() -> None:
    parser = argparse.ArgumentParser(
        description=(
            "Install BloFin futures candles/market data into Position Control "
            "and repair the Plotly add_vrect y-domain crash."
        )
    )
    parser.add_argument(
        "project_dir",
        nargs="?",
        default=".",
        help="Position Control project directory (default: current directory).",
    )
    args = parser.parse_args()

    project = Path(args.project_dir).expanduser().resolve()
    dashboard = project / "dashboard.py"
    market_target = project / "market_data.py"
    market_source = Path(__file__).with_name("market_data_blofin.py")

    if not dashboard.exists():
        raise SystemExit(f"dashboard.py not found in {project}")
    if not market_source.exists():
        raise SystemExit(
            f"{market_source.name} must be beside this patch script."
        )

    backups = [backup(dashboard)]
    if market_target.exists():
        backups.append(backup(market_target))

    shutil.copy2(market_source, market_target)

    text = dashboard.read_text(encoding="utf-8")
    original = text

    text = re.sub(
        r"from\s+market_data\s+import\s+BinanceSpotMarketData",
        "from market_data import BloFinFuturesMarketData",
        text,
    )
    text = re.sub(
        r"SharedMarketData\(\s*BinanceSpotMarketData\(\s*\)\s*\)",
        "SharedMarketData(BloFinFuturesMarketData())",
        text,
    )

    # Handle a dashboard that already has a grouped market_data import.
    if "BloFinFuturesMarketData" not in text:
        raise SystemExit(
            "Could not locate the market-data import in dashboard.py. "
            "The original files were backed up; no unsafe guess was made."
        )
    if "SharedMarketData(BloFinFuturesMarketData())" not in text:
        raise SystemExit(
            "Could not locate the market initialization in dashboard.py. "
            "The original files were backed up; no unsafe guess was made."
        )

    if text != original:
        dashboard.write_text(text, encoding="utf-8")

    vrect_fixes = patch_vrect_yrefs(dashboard)
    timeline = project / "trade_timeline.py"
    if timeline.exists():
        backups.append(backup(timeline))
        vrect_fixes += patch_vrect_yrefs(timeline)

    ensure_env(project / ".env")

    py_compile.compile(str(market_target), doraise=True)
    py_compile.compile(str(dashboard), doraise=True)
    if timeline.exists():
        py_compile.compile(str(timeline), doraise=True)

    print("BloFin futures market data installed.")
    print("Dashboard provider: BloFinFuturesMarketData")
    print(f"Plotly add_vrect yref fixes: {vrect_fixes}")
    print("Backups:")
    for item in backups:
        print(f"  {item}")
    print("")
    print("Restart the dashboard process to activate the change.")


if __name__ == "__main__":
    main()
