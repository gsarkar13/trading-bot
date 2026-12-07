"""Import every implemented plugin so it registers itself. Add new plugins here."""

from app.strategies import ema200_hammer, lab_live, pdh_pdl, test_pilot

PLUGIN_MODULES = (ema200_hammer, pdh_pdl, lab_live, test_pilot)
