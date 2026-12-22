"""Canonical symbol names used everywhere inside the engine and in the API.

- Perpetuals:      ``BASE-PERP``       (e.g. ``SOL-PERP``)
- USDC perpetuals: ``BASE-USDC-PERP``  (e.g. ``SOL-USDC-PERP``; six bases only, see below)
- Spot:            ``BASE/QUOTE``      (e.g. ``LIT/USDC``)

Each venue spells markets differently ("SOL", "SOLUSDT", "SOL-USDT-SWAP", ...). Translating to
and from these canonical names is the adapter's job, so the rest of the engine never sees
venue-specific spellings.

``BASE-PERP`` always means the venue's default linear perpetual, which settles in one fixed
coin per venue (``PERP_SETTLE_COIN``, DECISIONS D-027): USDC on the DEXes, USDT on Binance,
OKX and Bybit.

``BASE-USDC-PERP`` is the USDC-settled perp on a venue whose default perp settles in USDT
(Binance today; OKX and Bybit in Phase 6). It exists only for the bases in
``USDC_PERP_BASES`` (the owner's decision, D-055), and NEVER as a second name for a venue's
``BASE-PERP``: on Hyperliquid, ``SOL-USDC-PERP`` would be the same contract as ``SOL-PERP``,
so it is refused there ("one contract, one name"). Every other USDC-margined perp stays
unrepresentable, so it cannot reach an order, a book or the UI by any path.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType

from app.domain.enums import MarketType, VenueId

_ASSET_RE = re.compile(r"^[A-Z0-9]{1,20}$")
_PERP_SUFFIX = "-PERP"

# What ``BASE-PERP`` settles in on each venue (DECISIONS D-027, confirmed by the owner on
# 2026-10-10). MarketMeta checks a perp's ``quote`` against ``perp_settle_coin()``, so an
# adapter that maps SOL-PERP to a contract with another margin coin fails loudly instead of
# trading the wrong contract. Read-only so nothing can change it at runtime.
PERP_SETTLE_COIN: Mapping[VenueId, str] = MappingProxyType(
    {
        VenueId.HYPERLIQUID: "USDC",
        VenueId.LIGHTER: "USDC",
        VenueId.VARIATIONAL: "USDC",
        VenueId.RISEX: "USDC",
        VenueId.BINANCE: "USDT",
        VenueId.OKX: "USDT",
        VenueId.BYBIT: "USDT",
    }
)

# The bases whose USDC-margined perp may be written BASE-USDC-PERP (owner decision, D-055).
# In the parser itself, so XRP-USDC-PERP cannot be parsed anywhere in the engine.
_USDC_PERP_BASES_ORDER = ("BTC", "ETH", "SOL", "HYPE", "LIT", "PRL")  # the order messages use
USDC_PERP_BASES: frozenset[str] = frozenset(_USDC_PERP_BASES_ORDER)
# The only settle coin ever written in a symbol. "SOL-USDT-PERP" is refused: SOL-PERP already
# means the USDT perp on the CEXes, and a second spelling would be a second name for it.
EXPLICIT_SETTLE_COINS: frozenset[str] = frozenset({"USDC"})


def _unrecognised(text: object) -> ValueError:
    return ValueError(f"Unrecognised symbol '{text}': use BASE-PERP, BASE-USDC-PERP or BASE/QUOTE")


def _unrecognised_settle_form(text: object) -> ValueError:
    # "SOL-USDT-PERP", "SOL-BTC-PERP", "SOL--PERP", "SOL-USDC-USDC-PERP": a settle form that
    # is not BASE-USDC-PERP. The hint says why there is no "SOL-USDT-PERP".
    return ValueError(
        f"Unrecognised symbol '{text}': use BASE-PERP, BASE-USDC-PERP or BASE/QUOTE "
        "(BASE-PERP is already the venue's default perp; DECISIONS D-055)"
    )


def _not_allowlisted(text: object) -> ValueError:
    bases = ", ".join(_USDC_PERP_BASES_ORDER)
    return ValueError(
        f"USDC-margined perps are only representable for {bases} (DECISIONS D-055), not '{text}'"
    )


def _is_asset(code: str) -> bool:
    return bool(_ASSET_RE.fullmatch(code))


@dataclass(frozen=True)
class Symbol:
    base: str
    quote: str | None  # spot quote; None for perpetuals
    market_type: MarketType
    # Perps only: "USDC" for BASE-USDC-PERP, None for BASE-PERP (the venue's default settle
    # coin, which is deliberately NOT written: see PERP_SETTLE_COIN).
    settle: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.base, str) or not _is_asset(self.base):
            raise ValueError(f"Invalid base asset {self.base!r}: use 1-20 of A-Z and 0-9")
        if self.market_type == MarketType.PERP:
            if self.quote is not None:
                raise ValueError("A perpetual symbol has no quote asset")
            if self.settle is not None:
                if self.settle not in EXPLICIT_SETTLE_COINS:
                    raise ValueError(
                        f"Invalid settle coin {self.settle!r}: only USDC may be written in a "
                        "perp symbol (BASE-USDC-PERP; DECISIONS D-055)"
                    )
                if self.base not in USDC_PERP_BASES:
                    raise _not_allowlisted(f"{self.base}-{self.settle}{_PERP_SUFFIX}")
        elif self.market_type == MarketType.SPOT:
            if not isinstance(self.quote, str) or not _is_asset(self.quote):
                raise ValueError(f"Invalid quote asset {self.quote!r}: use 1-20 of A-Z and 0-9")
            if self.settle is not None:
                raise ValueError("A spot symbol has no settle coin (only perps settle)")
        else:
            raise ValueError(f"Unknown market type {self.market_type!r}")


def normalize_asset(code: str) -> str:
    """'sol' -> 'SOL'. Raises ValueError unless the result is 1-20 of A-Z and 0-9.

    The ASCII check comes BEFORE uppercasing on purpose: Python's ``upper()`` turns some
    non-ASCII letters into ASCII ones ('ſ' -> 'S', 'ı' -> 'I', 'ß' -> 'SS'), so a pasted
    look-alike would otherwise silently become a different, real asset.
    """
    if not isinstance(code, str) or not code.isascii():
        raise ValueError(f"Invalid asset {code!r}: use 1-20 of A-Z and 0-9")
    cleaned = code.strip().upper()
    if not _is_asset(cleaned):
        raise ValueError(f"Invalid asset {code!r}: use 1-20 of A-Z and 0-9")
    return cleaned


def parse_symbol(text: str) -> Symbol:
    """Parse 'sol-perp' -> SOL-PERP, 'sol-usdc-perp' -> SOL-USDC-PERP, 'lit/usdc' -> LIT/USDC.

    Whitespace is trimmed and letters are uppercased. Error messages show the text as the
    caller typed it.
    """
    if not isinstance(text, str):
        raise _unrecognised(text)
    if not text.isascii():
        # upper() maps some non-ASCII letters to ASCII (e.g. 'ſ' -> 'S'), so check first.
        raise _unrecognised(text)
    cleaned = text.strip().upper()
    if "/" in cleaned:
        parts = cleaned.split("/")
        if len(parts) == 2 and _is_asset(parts[0]) and _is_asset(parts[1]):
            return Symbol(base=parts[0], quote=parts[1], market_type=MarketType.SPOT)
        raise _unrecognised(text)
    if cleaned.endswith(_PERP_SUFFIX):
        head = cleaned[: -len(_PERP_SUFFIX)]
        if "-" in head:
            # A settle form: BASE-SETTLE-PERP. Only BASE-USDC-PERP exists, and only for the
            # allowlisted bases (D-055).
            parts = head.split("-")
            if len(parts) == 2 and _is_asset(parts[0]) and _is_asset(parts[1]):
                base, settle = parts
                if settle in EXPLICIT_SETTLE_COINS:
                    if base not in USDC_PERP_BASES:
                        raise _not_allowlisted(text)
                    return Symbol(base=base, quote=None, market_type=MarketType.PERP, settle=settle)
            raise _unrecognised_settle_form(text)
        if _is_asset(head):
            return Symbol(base=head, quote=None, market_type=MarketType.PERP)
    raise _unrecognised(text)


def format_symbol(sym: Symbol) -> str:
    if sym.market_type == MarketType.PERP:
        if sym.settle is not None:
            return f"{sym.base}-{sym.settle}{_PERP_SUFFIX}"
        return f"{sym.base}{_PERP_SUFFIX}"
    return f"{sym.base}/{sym.quote}"


def normalize_symbol(text: str) -> str:
    """Canonical spelling of ``text``; raises ValueError if it is not a valid symbol."""
    return format_symbol(parse_symbol(text))


def perp_symbol(base: str, settle: str | None = None) -> str:
    """'SOL' -> 'SOL-PERP'; ('SOL', 'USDC') -> 'SOL-USDC-PERP' (allowlisted bases only)."""
    sym = Symbol(
        base=normalize_asset(base),
        quote=None,
        market_type=MarketType.PERP,
        settle=normalize_asset(settle) if settle is not None else None,
    )
    return format_symbol(sym)


def spot_symbol(base: str, quote: str) -> str:
    """('LIT', 'USDC') -> 'LIT/USDC'."""
    return format_symbol(
        Symbol(
            base=normalize_asset(base), quote=normalize_asset(quote), market_type=MarketType.SPOT
        )
    )


def perp_settle_coin(venue: VenueId, symbol: str | Symbol) -> str:
    """The coin a perp settles in on ``venue``: the written one (USDC), else the venue default.

    Raises ValueError for a spot symbol (only perps settle), and for an ALIAS: a written settle
    coin equal to the venue's default (``SOL-USDC-PERP`` on Hyperliquid is ``SOL-PERP`` there;
    one contract, one name, D-055).
    """
    venue_id = VenueId(venue)
    sym = symbol if isinstance(symbol, Symbol) else parse_symbol(symbol)
    shown = symbol if isinstance(symbol, str) else format_symbol(sym)
    if sym.market_type != MarketType.PERP:
        raise ValueError(f"{shown} is a spot market: only perps have a settle coin")
    default = PERP_SETTLE_COIN[venue_id]
    if sym.settle is None:
        return default
    if sym.settle == default:
        raise ValueError(
            f"{shown} is not a {venue_id.value} market: its default perp already settles in "
            f"{default}, so it is {sym.base}{_PERP_SUFFIX} there (one contract, one name; "
            "DECISIONS D-055)"
        )
    return sym.settle


def check_venue_symbol(venue: VenueId, symbol: str) -> None:
    """Raise ValueError when ``symbol`` cannot exist on ``venue`` (today: only the alias case).

    Spot symbols are always fine here (no-op). Every model that has both a venue and a symbol
    calls this, so ``SOL-USDC-PERP`` on Hyperliquid or Lighter can never exist in the engine.
    """
    if parse_symbol(symbol).market_type == MarketType.PERP:
        perp_settle_coin(venue, symbol)  # raises for the alias
