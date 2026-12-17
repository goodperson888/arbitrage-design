#!/usr/bin/env python3
from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from arb_research.live.cross_market_validation import (
    CrossMarketValidationConfig,
    CrossMarketValidationService, run_validation_group,
)
from arb_research.runtime_control import shutdown_control
from arb_research.market_clock import market_clock


def parse_args(default_config: Path | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="采集 Binance、Hyperliquid、Deribit 并验证其对 Polymarket BTC 市场结果的关系。"
    )
    parser.add_argument(
        "--config", type=Path,
        default=default_config or ROOT / "configs/research/cross_market_5m_validation_v1.json",
    )
    parser.add_argument("--data-dir", type=Path)
    parser.add_argument("--stop-file", type=Path)
    parser.add_argument("--proxy")
    parser.add_argument("--duration-hours", type=float)
    parser.add_argument("--store-raw", action="store_true", help="抽样保存原始消息（默认关闭）")
    return parser.parse_args()


def validation_config(args: argparse.Namespace) -> CrossMarketValidationConfig:
    raw = json.loads(args.config.read_text())
    return CrossMarketValidationConfig(
        data_dir=args.data_dir or ROOT / raw["data_dir"],
        market_duration_minutes=int(raw.get("market_duration_minutes", 5)),
        observation_remaining_seconds=tuple(raw["observation_remaining_seconds"]),
        observation_tolerance_seconds=float(raw["observation_tolerance_seconds"]),
        venue_snapshot_interval_ms=int(raw["venue_snapshot_interval_ms"]),
        memory_window_seconds=int(raw["memory_window_seconds"]),
        discovery_interval_seconds=float(raw["discovery_interval_seconds"]),
        settlement_interval_seconds=float(raw["settlement_interval_seconds"]),
        store_raw_messages=bool(args.store_raw or raw.get("store_raw_messages", False)),
        raw_sample_interval_ms=int(raw["raw_sample_interval_ms"]),
        lead_lag_interval_ms=int(raw.get("lead_lag_interval_ms", 100)),
        option_strikes_each_side=int(raw["option_strikes_each_side"]),
        polymarket_book_enabled=bool(raw.get("polymarket_book_enabled", False)),
        polymarket_snapshot_interval_ms=int(
            raw.get("polymarket_snapshot_interval_ms", 1_000)
        ),
        polymarket_quantity=float(raw.get("polymarket_quantity", 10)),
        polymarket_depth_caps=tuple(
            float(value)
            for value in raw.get(
                "polymarket_depth_caps", [0.70, 0.75, 0.80, 0.85, 0.90]
            )
        ),
        proxy=args.proxy,
    )


async def run(args: argparse.Namespace) -> None:
    config = validation_config(args)
    service = CrossMarketValidationService(config)
    print(f"Cross-market BTC {config.market_duration_minutes}m validation collector started")
    print(f"Data: {config.data_dir.resolve()}")
    print(
        "Sources: Binance Spot/Futures WS + Hyperliquid WS + "
        "Deribit WS + Polymarket RTDS/Gamma labels"
    )
    print("Storage: 1 aggregate snapshot/second; raw high-frequency messages disabled by default")
    print("Trading: disabled (observation and validation only)")
    async with shutdown_control(service.request_stop, getattr(args, "stop_file", None)):
        await service.run(args.duration_hours * 3600 if args.duration_hours else None)


async def run_pair(directory, proxy, stop_files, on_closed):
    """The Windows launcher owns locks and stop files independently for each period."""
    services = {}
    closed = set()

    def stop_all():
        for service in services:
            service.request_stop()

    async def watch_stops():
        while True:
            for service, name in services.items():
                if not service.stop_event.is_set() and stop_files[name].exists():
                    service.request_stop()
            await asyncio.sleep(.2)

    def finished(service, error):
        closed.add(service)
        on_closed(services[service], error)

    try:
        for name, period, folder in [('cross', 5, 'cross_market_validation'),
                                     ('cross15', 15, 'cross_market_validation_15m')]:
            args = argparse.Namespace(config=ROOT / f'configs/research/cross_market_{period}m_validation_v1.json',
                                      data_dir=directory / folder, proxy=proxy or None, store_raw=False)
            services[CrossMarketValidationService(validation_config(args))] = name
        async with shutdown_control(stop_all), market_clock.client(proxy or None) as clock_client:
            watch = asyncio.create_task(watch_stops())
            try:
                await run_validation_group(list(services), clock_client, on_closed=finished)
            finally:
                watch.cancel()
                await asyncio.gather(watch, return_exceptions=True)
    finally:
        for service in services.keys() - closed:
            service.close()


def main() -> int:
    try:
        asyncio.run(run(parse_args()))
    except KeyboardInterrupt:
        return 130
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
