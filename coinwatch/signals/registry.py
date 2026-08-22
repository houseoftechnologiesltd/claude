"""Signal registry: name -> class, so config alone decides what runs."""

from __future__ import annotations

from typing import Type

from ..config import Config
from .base import Signal, SignalContext
from .cex_dex import CexDexSignal
from .cross_venue import CrossVenueSignal
from .funding_basis import FundingBasisSignal
from .memecoin_flow import MemecoinFlowSignal
from .stablecoin import StablecoinSignal
from .triangular import TriangularSignal

SIGNAL_CLASSES: dict[str, Type[Signal]] = {
    CrossVenueSignal.name: CrossVenueSignal,
    TriangularSignal.name: TriangularSignal,
    StablecoinSignal.name: StablecoinSignal,
    FundingBasisSignal.name: FundingBasisSignal,
    CexDexSignal.name: CexDexSignal,
    MemecoinFlowSignal.name: MemecoinFlowSignal,
}


def build_signals(cfg: Config) -> list[Signal]:
    signals = [cls(cfg) for cls in SIGNAL_CLASSES.values()]
    return [s for s in signals if s.enabled]
