"""Public field provenance and private gate boundaries for evolution protocol cards."""

from pathlib import Path

import pytest
from qfr_core.dsl import DslError

from qfh_evo.protocol_card import (
    allowed_factor_fields,
    build_public_protocol_card,
    validate_factor_fields,
)

CONFIGS = Path(__file__).resolve().parents[2] / "configs/protocols"


@pytest.mark.parametrize("path", sorted(CONFIGS.glob("*.yaml")), ids=lambda path: path.stem)
def test_protocol_fields_and_released_development_gates(path):
    card = build_public_protocol_card(path)
    protocol = card["protocol"]
    assert set(protocol["gates"]) == {"w1_factor", "w1_strategy"}
    fields = protocol["eligibility"]["field_metadata"]
    assert all(
        {"convention", "provenance", "unit", "factor_eligible"} <= row.keys()
        for row in fields.values()
    )
    assert fields["volume"]["unit"] != fields["adv20"]["unit"]
    assert "liquidity" in fields["adv20"]["convention"]
    if protocol["universe"]["name"] == "industry_etf":
        for name in ("amount", "vwap"):
            with pytest.raises(DslError, match=name):
                validate_factor_fields([name], protocol)
        assert fields["close_raw"]["unit"] == "CNY/unit"
        assert "proxy" in fields["amount"]["provenance"]
    else:
        assert {"amount", "vwap"} <= set(allowed_factor_fields(protocol))
        assert fields["close_raw"]["unit"] == "CNY/share"
    assert card["policy"]["rounding"]["rankic"] > 0
