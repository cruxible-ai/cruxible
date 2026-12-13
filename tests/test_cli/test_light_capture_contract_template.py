from __future__ import annotations

from cruxible_client.contracts.capture_contract_inputs import capture_contract_input_template


def test_capture_contract_templates_need_no_daemon():
    minimal = capture_contract_input_template()
    assert minimal == {"name": "example.observation", "shape": "http_response"}
    expanded = capture_contract_input_template(expanded=True)
    assert expanded["replay"] == "attested"
    assert expanded["retention"] == "P30D"
    assert "components" not in expanded
