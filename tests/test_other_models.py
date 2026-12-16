"""Every measured discharge is compared with each model, not only with the one the file names.

The tests need PyBaMM with bpx, as the scripts do:

    uv run --no-project --with "pybamm[bpx]==26.10.1.1" --with pytest pytest tests
"""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

pytest.importorskip("pybamm")
pytest.importorskip("bpx")

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS))

import simulation_protocol as protocol  # noqa: E402


def load_script(name: str):
    spec = importlib.util.spec_from_file_location(name.replace("-", "_"), SCRIPTS / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


simulate = load_script("simulate-parameter-sets")


def measured(bpx: dict) -> dict:
    """The file with a made-up measured discharge at 1C: a straight line from 4.1 V to 3.0 V over half an hour."""
    nominal = bpx["Parameterisation"]["Cell"]["Nominal cell capacity [A.h]"]
    time = [60.0 * i for i in range(31)]
    bpx["Validation"] = {"1C": {"Time [s]": time, "Current [A]": [nominal] * 31,
                                "Voltage [V]": [4.1 - 1.1 * t / time[-1] for t in time]}}
    return bpx


@pytest.fixture(scope="module")
def summary(tmp_path_factory) -> dict:
    out = tmp_path_factory.mktemp("out")
    chen2020 = load_script("export-pybamm-bpx").export("Chen2020")[0]  # a BPX file that PyBaMM's own set gives
    raw = json.dumps(measured(chen2020)).encode("utf-8")
    body = {"id": "https://example.org/set", "name": "Example", "parameters_sha256": "0" * 64}
    dist = {"content_url": "https://example.org/set.json", "checksum": {"value": "0" * 64}}
    simulate.simulate_file("example", body, dist, raw, out)
    return json.loads(next(out.rglob("summary.json")).read_text(encoding="utf-8"))


def test_each_discharge_has_every_model_once(summary) -> None:
    (item,) = summary["measured"]
    assert {summary["engine"]["model"], *item["other_models"]} == set(protocol.MODELS.values())
    assert summary["engine"]["model"] not in item["other_models"]


def test_the_other_models_agree_like_the_files_own(summary) -> None:
    (item,) = summary["measured"]
    for result in item["other_models"].values():
        assert set(result) == set(item["agreement"])
        assert result["compared_points"] == item["agreement"]["compared_points"]


def test_only_the_model_differs_from_the_files_own_run(monkeypatch) -> None:
    calls = []

    def solve(*args):
        calls.append(args)
        raise ValueError

    monkeypatch.setattr(protocol, "solve", solve)
    spec, case, options = {"id": "measured_1c", "kind": "measured_replay", "case": "1C"}, {"key": "1C"}, {"a": "b"}
    simulate.other_models(b"file", [spec], {"1C": case}, "DFN", options, True, 2.5)
    assert calls == [(b"file", spec, model, options, True, 2.5, case) for model in ("SPM", "SPMe")]


@pytest.mark.parametrize(
    ("message", "error"), [("no such model\nsecond line", "ValueError: no such model"), ("", "ValueError: ")]
)
def test_a_model_that_does_not_run_says_why(monkeypatch, message, error) -> None:
    def fail(*_args, **_kwargs):
        raise ValueError(message)

    monkeypatch.setattr(protocol, "solve", fail)
    specs = [{"id": "measured_1c", "kind": "measured_replay", "case": "1C"}, {"id": "standard_1C", "kind": "standard"}]
    results = simulate.other_models(b"", specs, {"1C": {}}, "DFN", {}, False, 2.5)
    assert results == {"measured_1c": {m: {"error": error} for m in ("SPM", "SPMe")}}
