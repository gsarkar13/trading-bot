"""The brief's section 22 risk settings (₹50,000, one position, 3% a day ...).

The committed config now runs the trader's ₹2 lakh multi-strategy plan (D81); tests of the
risk machinery pin these numbers explicitly so they test the rules, not the current plan."""

from __future__ import annotations

from app.config.schema import PlatformConfig, RiskConfig


def section22(cfg: PlatformConfig) -> PlatformConfig:
    return cfg.model_copy(update={"risk": RiskConfig()})
