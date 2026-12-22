"""Command-line helpers. Run them with the venv's Python from engine/ (a bare "python" may
be a system Python without the engine's packages), or inside the Docker image:

    .venv\\Scripts\\python -m app.cli hash-password   # Windows; prompts twice, input hidden
    .venv/bin/python -m app.cli hash-password       # Linux/macOS
    docker compose run --rm --no-deps engine python -m app.cli hash-password   # on the VPS
    ... hash-password --password-stdin              # reads one UTF-8 line (scripts and tests)

Prints exactly one line to stdout, ready to paste into .env:

    OPERATOR_PASSWORD_HASH='$argon2id$v=19$m=65536,t=3,p=4$...'

The single quotes matter: Docker Compose would otherwise treat each ``$`` as a variable.

    .venv\\Scripts\\python -m app.cli market-smoke --venue hyperliquid [--seconds 15]

checks one venue's read-only market data against the real public endpoints (no keys, no
database): it connects, lists the markets, waits for one valid order book per watchlist
market, fetches 100 one-minute candles and the tickers, prints what it saw, and exits 0 only
when the venue connected, its markets loaded and every listed watchlist market sent a book.

    .venv\\Scripts\\python -m app.cli paper-record --venue lighter --symbol SOL-PERP --out t.jsonl

records one market's public books (depth 50) and trades, with their local receive times, into
a replay tape for the paper venue's tests (app/paper/replay.py). Public endpoints only, no
keys, no database; exits 0 when at least one book and one trade were written.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import getpass
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

from app.auth.passwords import hash_password
from app.core.config import MARKET_DATA_VENUE_IDS, Settings
from app.domain.enums import AdapterStatus, Timeframe, VenueId
from app.domain.models import FundingRate, OrderBook
from app.domain.symbols import normalize_symbol
from app.domain.types import decimal_to_plain_str
from app.engine.market_data.watchlist import watchlist_markets
from app.paper.recorder import record_tape
from app.venues.base import MAIN_ACCOUNT, AdapterKey, VenueAdapter
from app.venues.common.link import describe_error
from app.venues.factory import build_adapters
from app.venues.registry import get_venue

MIN_PASSWORD_LENGTH = 12
MAX_PASSWORD_LENGTH = 1024  # the login endpoint accepts at most this many characters

EXIT_OK = 0
EXIT_BAD_INPUT = 2


def _fail(message: str) -> int:
    print(message, file=sys.stderr)
    return EXIT_BAD_INPUT


# --password-stdin reads BYTES and decodes them strictly as UTF-8, whatever the console code
# page. Why: the browser sends the password as UTF-8, so the hash must be made from the same
# characters. Python would otherwise decode piped stdin with the locale encoding (cp1252 on
# Windows): printf from Git Bash sends a letter like a-umlaut as two UTF-8 bytes, which cp1252
# reads as two OTHER characters, and the hash would never match the real password ("Wrong
# password." at login with no clue why, then the login lockout). Bytes that are not UTF-8
# fail loudly instead.
# NOT detectable: Windows PowerShell 5.1 pipes every non-ASCII character as '?' (its default
# $OutputEncoding is US-ASCII), and '?' is valid UTF-8. For a password with non-ASCII
# characters use the interactive prompt, or first run
# $OutputEncoding = [System.Text.UTF8Encoding]::new($false) in that PowerShell window.
# A UTF-8 byte-order mark (PowerShell can put one in front of piped text) is invisible, so it
# is dropped. Written as an escape on purpose: the literal character is invisible in editors.
_UTF8_BOM = b"\xef\xbb\xbf"
MSG_STDIN_NOT_UTF8 = (
    "stdin is not UTF-8; use the interactive prompt (run without --password-stdin)."
)


class _BadInput(Exception):
    """Input that cannot be used; the message is printed, the input never is."""


def _read_password_stdin() -> str:
    """One line of stdin as the password: UTF-8, without a BOM or the line ending."""
    stream = getattr(sys.stdin, "buffer", None)  # the raw bytes under the text wrapper
    if stream is None:
        raise _BadInput(MSG_STDIN_NOT_UTF8)
    line: bytes = stream.readline()
    line = line.removeprefix(_UTF8_BOM)
    # Strip only the line ending, so spaces at either end stay part of the password.
    line = line.rstrip(b"\r\n")
    try:
        return line.decode("utf-8", errors="strict")
    except UnicodeDecodeError:
        raise _BadInput(MSG_STDIN_NOT_UTF8) from None  # no traceback quoting the bytes


def _read_password(from_stdin: bool) -> str | None:
    """The new password, or None if the two prompts did not match."""
    if from_stdin:
        return _read_password_stdin()
    password = getpass.getpass("New operator password (min 12 characters): ")
    if len(password) < MIN_PASSWORD_LENGTH:
        return password  # fail on length before asking for the repeat
    repeat = getpass.getpass("Repeat the password: ")
    return password if repeat == password else None


def hash_password_command(from_stdin: bool) -> int:
    try:
        password = _read_password(from_stdin)
    except _BadInput as exc:
        return _fail(str(exc))
    if password is None:
        return _fail("Passwords do not match. Nothing was generated.")
    if len(password) < MIN_PASSWORD_LENGTH:
        return _fail(f"Password must be at least {MIN_PASSWORD_LENGTH} characters.")
    if len(password) > MAX_PASSWORD_LENGTH:
        return _fail(f"Password must be at most {MAX_PASSWORD_LENGTH} characters.")
    print(f"OPERATOR_PASSWORD_HASH='{hash_password(password)}'")
    print(
        "Replace the OPERATOR_PASSWORD_HASH line in .env with this line (keep the single quotes).",
        file=sys.stderr,
    )
    return EXIT_OK


# --------------------------------------------------------------------------- market-smoke

EXIT_FAILED = 1
SMOKE_TIMEOUT_S = 30.0  # for connect() and each REST call
AdapterFactory = Callable[[Settings], dict[AdapterKey, VenueAdapter]]


def _public_settings() -> Settings:
    """Settings with every default and nothing read from the environment or .env: market
    data needs no keys, and this command must not even read them."""
    return Settings.model_construct()


def _price(value: Any) -> str:
    return decimal_to_plain_str(value) if value is not None else "-"


def _funding_text(rate: FundingRate | None) -> str:
    if rate is None:
        return "funding -"
    return (
        f"funding {decimal_to_plain_str(rate.rate)} per {rate.interval_hours}h "
        f"(unit_confirmed={rate.unit_confirmed})"
    )


async def _smoke(venue_id: VenueId, seconds: float, adapter_factory: AdapterFactory) -> int:
    spec = get_venue(venue_id)
    if venue_id not in MARKET_DATA_VENUE_IDS:
        phase = spec.market_data_phase
        print(f"FAIL {spec.name}: no market data yet (it arrives in Phase {phase}).")
        return EXIT_FAILED
    adapter = adapter_factory(_public_settings())[(venue_id, MAIN_ACCOUNT)]
    if adapter.status == AdapterStatus.NOT_IMPLEMENTED:
        print(f"FAIL {spec.name}: adapter not built yet.")
        return EXIT_FAILED
    try:
        await asyncio.wait_for(adapter.connect(), SMOKE_TIMEOUT_S)
        markets = await asyncio.wait_for(adapter.get_markets(), SMOKE_TIMEOUT_S)
        by_symbol = {meta.symbol: meta for meta in markets}
        listed = [meta.symbol for meta in watchlist_markets([venue_id], {venue_id: by_symbol})]
        print(f"{spec.name}: {len(markets)} markets loaded")
        print(f"watchlist markets listed: {', '.join(listed) or 'none'}")

        books: dict[str, OrderBook] = {}
        all_in = asyncio.Event()

        def book_handler(symbol: str) -> Callable[[OrderBook], Any]:
            async def on_book(book: OrderBook) -> None:
                books.setdefault(symbol, book)
                if len(books) == len(listed):
                    all_in.set()

            return on_book

        for symbol in listed:
            await adapter.subscribe_book(symbol, 50, book_handler(symbol))
        if listed:
            with contextlib.suppress(TimeoutError):  # a missing book is reported below
                await asyncio.wait_for(all_in.wait(), seconds)
            try:
                candles = await asyncio.wait_for(
                    adapter.get_candles(listed[0], Timeframe.M1, limit=100), SMOKE_TIMEOUT_S
                )
                closed = sum(1 for candle in candles if candle.closed)
                print(f"candles {listed[0]} 1m: {len(candles)} ({closed} closed)")
            except Exception as exc:
                print(f"candles {listed[0]} 1m: FAILED ({describe_error(exc)})")
        funding: dict[str, FundingRate] = {}
        try:
            tickers = await asyncio.wait_for(adapter.get_tickers(), SMOKE_TIMEOUT_S)
            funding = {t.symbol: t.funding for t in tickers if t.funding is not None}
            print(f"tickers: {len(tickers)}")
        except Exception as exc:
            print(f"tickers: FAILED ({describe_error(exc)})")

        for symbol in listed:
            book = books.get(symbol)
            bid = book.bids[0].price if book and book.bids else None
            ask = book.asks[0].price if book and book.asks else None
            state = "book ok" if book else "NO BOOK"
            print(
                f"  {symbol:<16} {state:<8} bid {_price(bid):>14} ask {_price(ask):>14}  "
                f"{_funding_text(funding.get(symbol))}"
            )
        for link in adapter.link_health():
            print(
                f"link {link.name}: connected={link.connected} latency_ms={link.latency_ms} "
                f"reconnects={link.reconnects} last_error={link.last_error}"
            )
        problems: list[str] = []
        if not adapter.health().connected:
            problems.append("not connected")
        if not markets:
            problems.append("no markets loaded")
        missing = [symbol for symbol in listed if symbol not in books]
        if missing:
            problems.append(f"no book within {seconds:g} s for {', '.join(missing)}")
        if problems:
            print(f"FAIL {spec.name}: {'; '.join(problems)}")
            return EXIT_FAILED
        print(f"OK {spec.name}: connected, {len(markets)} markets, {len(books)} books")
        return EXIT_OK
    except Exception as exc:
        print(f"FAIL {spec.name}: {describe_error(exc)}")
        return EXIT_FAILED
    finally:
        try:
            await asyncio.wait_for(adapter.close(), 5.0)
        except Exception as exc:
            print(f"(closing failed: {describe_error(exc)})")


def market_smoke_command(
    venue: str, seconds: float, *, adapter_factory: AdapterFactory = build_adapters
) -> int:
    """Run the smoke check for one venue; returns the exit code (0 = everything worked)."""
    try:
        venue_id = VenueId(venue.strip().lower())
    except ValueError:
        names = ", ".join(v.value for v in VenueId)
        return _fail(f"Unknown venue {venue!r}: use one of {names}.")
    if not 0 < seconds <= 600:
        return _fail("--seconds must be more than 0 and at most 600.")
    return asyncio.run(_smoke(venue_id, seconds, adapter_factory))


# --------------------------------------------------------------------------- paper-record

MAX_RECORD_SECONDS = 3600.0


async def _record(
    venue_id: VenueId, symbol: str, seconds: float, out: Path, adapter_factory: AdapterFactory
) -> int:
    spec = get_venue(venue_id)
    adapter = adapter_factory(_public_settings())[(venue_id, MAIN_ACCOUNT)]
    if adapter.status == AdapterStatus.NOT_IMPLEMENTED:
        print(f"FAIL {spec.name}: adapter not built yet.")
        return EXIT_FAILED
    try:
        summary = await record_tape(adapter, symbol, seconds=seconds, out=out)
    except Exception as exc:
        print(f"FAIL {spec.name} {symbol}: {describe_error(exc)}")
        return EXIT_FAILED
    if not summary.ok:
        print(f"FAIL {summary.line()} (needs at least one book and one trade)")
        return EXIT_FAILED
    print(f"OK {summary.line()}")
    return EXIT_OK


def paper_record_command(
    venue: str,
    symbol: str,
    seconds: float,
    out: str,
    *,
    adapter_factory: AdapterFactory = build_adapters,
) -> int:
    """Record one market into a replay tape; returns the exit code (0 = books and trades)."""
    try:
        venue_id = VenueId(venue.strip().lower())
    except ValueError:
        names = ", ".join(v.value for v in VenueId)
        return _fail(f"Unknown venue {venue!r}: use one of {names}.")
    if venue_id not in MARKET_DATA_VENUE_IDS:
        return _fail(f"{get_venue(venue_id).name} has no market data yet.")
    try:
        canonical = normalize_symbol(symbol)
    except ValueError as exc:
        return _fail(str(exc))
    if not 0 < seconds <= MAX_RECORD_SECONDS:
        return _fail("--seconds must be more than 0 and at most 3600.")
    return asyncio.run(_record(venue_id, canonical, seconds, Path(out), adapter_factory))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.cli", description="Engine utilities.")
    commands = parser.add_subparsers(dest="command", required=True)
    hash_cmd = commands.add_parser(
        "hash-password", help="Create the OPERATOR_PASSWORD_HASH line for .env."
    )
    hash_cmd.add_argument(
        "--password-stdin",
        action="store_true",
        help="Read the password from one line of standard input instead of prompting.",
    )
    smoke_cmd = commands.add_parser(
        "market-smoke",
        help="Check one venue's public market data (no keys, no database).",
    )
    smoke_cmd.add_argument("--venue", required=True, help="hyperliquid, lighter or binance")
    smoke_cmd.add_argument(
        "--seconds", type=float, default=15.0, help="how long to wait for the books (default 15)"
    )
    record_cmd = commands.add_parser(
        "paper-record",
        help="Record one market's public books and trades into a replay tape (no keys).",
    )
    record_cmd.add_argument("--venue", required=True, help="hyperliquid, lighter or binance")
    record_cmd.add_argument("--symbol", required=True, help="a canonical symbol, e.g. SOL-PERP")
    record_cmd.add_argument(
        "--seconds", type=float, default=120.0, help="how long to record (default 120)"
    )
    record_cmd.add_argument("--out", required=True, help="the .jsonl file to write")
    args = parser.parse_args(argv)
    if args.command == "paper-record":
        return paper_record_command(args.venue, args.symbol, args.seconds, args.out)
    if args.command == "hash-password":
        return hash_password_command(args.password_stdin)
    if args.command == "market-smoke":
        return market_smoke_command(args.venue, args.seconds)
    parser.error(f"unknown command {args.command!r}")  # pragma: no cover - argparse exits first
    return EXIT_BAD_INPUT  # pragma: no cover


if __name__ == "__main__":
    sys.exit(main())
