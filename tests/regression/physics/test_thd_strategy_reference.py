"""Exact current-environment regression for the opt-out THD path."""
import json
import numpy as np
import pytest
from tools.reference.generate_thd_strategy_reference_v1 import JSON_PATH, NPZ_PATH, capture


@pytest.mark.parametrize("explicit_null", [False, True])
def test_null_strategy_matches_pre_change_fields_and_diagnostics(explicit_null):
    payload = json.loads(JSON_PATH.read_text(encoding="utf-8"))
    states, arrays = capture(payload["cases"], explicit_null=explicit_null)
    assert states == payload["states"]
    with np.load(NPZ_PATH) as reference:
        assert sorted(arrays) == sorted(reference.files)
        for name, actual in arrays.items():
            expected = reference[name]
            assert actual.shape == expected.shape, name
            assert actual.dtype == expected.dtype, name
            assert actual.tobytes() == expected.tobytes(), name

from tools.reference.generate_predictor_corrector_0_4_7_reference import CASES, capture_case


@pytest.mark.parametrize("case", tuple(CASES))
def test_shared_accelerator_matches_fresh_pre_change_pc_bytes(case):
    path = NPZ_PATH.with_name("predictor_corrector_pre_thd_reference_v1.npz")
    metadata, arrays = capture_case(case)
    with np.load(path) as reference:
        assert sorted(arrays) == sorted(key for key in reference.files if key.startswith(case + "."))
        for name, actual in arrays.items():
            expected = reference[name]
            assert actual.dtype == expected.dtype and actual.shape == expected.shape, name
            assert actual.tobytes() == expected.tobytes(), name
    payload = json.loads(path.with_suffix(".json").read_text(encoding="utf-8"))
    expected = dict(payload["cases"][case])
    expected.pop("arrays")
    assert json.loads(json.dumps(metadata)) == expected
