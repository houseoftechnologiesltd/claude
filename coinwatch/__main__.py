"""CoinWatch CLI.

    python -m coinwatch scan                    # detect only, live feeds
    python -m coinwatch paper                   # simulated fills, live feeds
    python -m coinwatch demo                    # full pipeline, synthetic market
    python -m coinwatch live --confirm TRADE-REAL-MONEY
    python -m coinwatch status                  # read the DB, print the board
    python -m coinwatch report                  # write the HTML dashboard
    python -m coinwatch kill "reason"           # engage the kill switch
    python -m coinwatch resume                  # release it
"""

from __future__ import annotations

import argparse
import logging
import sys

from .config import LIVE_CONFIRM_TOKEN, LiveGateError, load_config
from .engine import Engine, build_feeds
from .report import print_status, render_dashboard
from .risk.killswitch import KillSwitch
from .store import Store
from .types import Mode


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="coinwatch",
        description="Crypto arbitrage scanner/executor: alts, stables, memecoins.",
    )
    p.add_argument("--config", "-c", help="user config YAML merged over defaults")
    p.add_argument("--db", help="override SQLite path")
    p.add_argument("--interval", type=float,
                   help="scan interval seconds (fractional is fine on websocket)")
    p.add_argument("--feed", choices=["rest", "websocket"],
                   help="spot book source; websocket replicates books locally "
                        "so each scan is a memory read")
    p.add_argument("--ticks", type=int, help="stop after N scans (default: forever)")
    p.add_argument("-v", "--verbose", action="store_true")

    sub = p.add_subparsers(dest="command", required=True)

    sub.add_parser("scan", help="detect and log opportunities; never trade")
    sub.add_parser("paper", help="simulated fills against live books")

    live = sub.add_parser("live", help="REAL ORDERS with REAL MONEY")
    live.add_argument(
        "--confirm", default="",
        help=f"must be exactly '{LIVE_CONFIRM_TOKEN}'",
    )
    live.add_argument(
        "--allow-directional", action="store_true",
        help="also auto-execute directional memecoin momentum (default: never)",
    )

    demo = sub.add_parser("demo", help="full pipeline on a synthetic market")
    demo.add_argument("--seed", type=int, default=7)
    demo.add_argument("--stress", action="store_true",
                      help="inject outages, stale books, depegs, funding spikes")

    sub.add_parser("status", help="print the scoreboard from the DB")

    rep = sub.add_parser("report", help="write the HTML dashboard")
    rep.add_argument("--out", help="output path (default from config)")

    kill = sub.add_parser("kill", help="engage the kill switch")
    kill.add_argument("reason", nargs="?", default="manual stop")

    sub.add_parser("resume", help="release the kill switch")
    return p


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    cfg = load_config(args.config)
    if args.db:
        cfg.db_path = args.db
    if args.interval:
        cfg.scan_interval_s = args.interval
    if args.feed:
        cfg.feed = args.feed

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else getattr(
            logging, cfg.log_level.upper(), logging.INFO
        ),
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )

    if args.command == "status":
        store = Store(cfg.db_path)
        print_status(store)
        store.close()
        return 0

    if args.command == "report":
        store = Store(cfg.db_path)
        out = render_dashboard(store, args.out or cfg.report_path)
        store.close()
        print(f"dashboard written to {out}")
        return 0

    if args.command == "kill":
        KillSwitch(cfg.risk.killswitch_file).engage(args.reason)
        print(f"kill switch engaged: {cfg.risk.killswitch_file}")
        return 0

    if args.command == "resume":
        KillSwitch(cfg.risk.killswitch_file).release()
        print("kill switch released")
        return 0

    mode = {
        "scan": Mode.SCAN,
        "paper": Mode.PAPER,
        "demo": Mode.PAPER,
        "live": Mode.LIVE,
    }[args.command]

    synthetic = args.command == "demo"
    feed = build_feeds(
        cfg,
        synthetic=synthetic,
        seed=getattr(args, "seed", 7),
        stress=getattr(args, "stress", False),
    )

    if args.command == "live":
        cfg.mode = Mode.LIVE
        print(
            "\n  *** LIVE MODE REQUESTED ***\n"
            "  Real orders will be sent to real venues with real money.\n"
            f"  Kill switch: touch {cfg.risk.killswitch_file}\n"
        )

    try:
        engine = Engine(
            cfg,
            mode=mode,
            feed=feed,
            confirm_token=getattr(args, "confirm", ""),
            allow_directional=getattr(args, "allow_directional", False),
        )
    except LiveGateError as exc:
        print(f"\n{exc}\n", file=sys.stderr)
        return 2

    try:
        engine.run(max_ticks=args.ticks)
    finally:
        # Engine.run closes itself; render a final dashboard for the session.
        try:
            store = Store(cfg.db_path)
            render_dashboard(store, cfg.report_path)
            print_status(store, limit=10)
            store.close()
        except Exception:  # noqa: BLE001 - reporting must not mask the exit
            pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
