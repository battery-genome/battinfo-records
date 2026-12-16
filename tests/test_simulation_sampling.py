"""Results do not depend on how few time steps the solver stores.

The tests need PyBaMM with bpx, as the scripts do:

    uv run --no-project --with "pybamm[bpx]==26.10.1.1" --with pytest pytest tests
"""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import numpy as np
import pytest

pybamm = pytest.importorskip("pybamm")

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS))

import simulation_protocol as protocol  # noqa: E402

spec = importlib.util.spec_from_file_location("simulate_parameter_sets", SCRIPTS / "simulate-parameter-sets.py")
simulate = importlib.util.module_from_spec(spec)
spec.loader.exec_module(simulate)


def discharge(model: str, **solver_options):
    values = pybamm.ParameterValues("Chen2020")
    experiment = pybamm.Experiment(["Discharge at C/20 for 30 hours or until 2.5 V"], **solver_options)
    return pybamm.Simulation(getattr(pybamm.lithium_ion, model)(), parameter_values=values, experiment=experiment).solve()


@pytest.fixture(scope="module")
def spm():
    return discharge("SPM")


@pytest.fixture(scope="module")
def reference():
    """The same run, with the solver told to store a step every minute."""
    solution = discharge("SPM", period="1 minute")
    return tuple(np.asarray(solution[name].entries) for name in ("Time [s]", "Voltage [V]", "Discharge capacity [A.h]"))


def test_agreement_matches_a_finely_stored_run(spm, reference):
    time, voltage, capacity = reference
    case = {"t": time, "voltage": voltage, "capacity": capacity}
    t, q, v, _ = protocol.voltage_curve(spm)
    assert protocol.agreement(case, t, v, q)["rmse_mV"] < 1


def test_stored_steps_alone_do_not_match(spm, reference):
    """The reason for the dense times. If this fails, the solver stores enough steps by itself."""
    time, voltage, capacity = reference
    stored = [np.asarray(spm[name].entries) for name in ("Time [s]", "Voltage [V]", "Discharge capacity [A.h]")]
    assert protocol.agreement({"t": time, "voltage": voltage, "capacity": capacity}, *stored)["rmse_mV"] > 5


def test_voltage_curve_keeps_the_solver_steps_and_the_end(spm):
    stored = np.asarray(spm["Time [s]"].entries)
    t, q, v, current = protocol.voltage_curve(spm)
    assert np.isin(stored, t).all()
    assert np.all(np.diff(t) > 0)
    assert v[-1] == pytest.approx(spm["Voltage [V]"].entries[-1], abs=1e-6)
    assert len(t) == len(q) == len(v) == len(current)


@pytest.fixture(scope="module")
def fine():
    """A run that stores more steps than the profiles need, so the profiles are its own steps."""
    return discharge("SPM", period="5 minutes")


def test_profiles_have_enough_time_points(spm, fine) -> None:
    assert len(spm["Time [s]"].entries) < simulate.MIN_PROFILE_TIME_POINTS <= len(fine["Time [s]"].entries)
    filled, steps = simulate.profile_times(spm)
    assert len(filled) >= simulate.MIN_PROFILE_TIME_POINTS
    assert steps is None
    own, steps = simulate.profile_times(fine)
    assert np.array_equal(own, np.asarray(fine["Time [s]"].entries)[steps])


@pytest.mark.parametrize("run", ["spm", "fine"])
def test_profiles_have_the_shape_and_the_values_of_the_solution(run, request, tmp_path) -> None:
    solution = request.getfixturevalue(run)
    manifest = simulate.write_profiles(solution, tmp_path, thermal=False)
    lengths = {key.removesuffix("_m"): len(values) for key, values in manifest["coordinates"].items()}
    for filename, entry in manifest["files"].items():
        data = np.fromfile(tmp_path / filename, dtype="<f4")
        for variable in entry["variables"]:
            axes = variable["domain"] if isinstance(variable["domain"], list) else [variable["domain"]] if variable["domain"] else []
            assert variable["shape"] == [manifest["time_points"], *(lengths[axis] for axis in axes)], variable["name"]
            array = data[variable["offset_bytes"] // 4:][:variable["length"]].reshape(variable["shape"])
            stored = np.asarray(solution[variable["name"]].entries).T      # time first; particles as (time, x, r)
            assert np.allclose(array[0], stored[0], rtol=1e-5), variable["name"]
            assert np.allclose(array[-1], stored[-1], rtol=1e-5), variable["name"]


def test_a_profile_of_another_shape_is_refused(fine, tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(simulate, "values_at", lambda variable, times, _steps: np.asarray(variable(t=times)))
    with pytest.raises(ValueError, match="its coordinates have"):
        simulate.write_profiles(fine, tmp_path, thermal=False)


@pytest.mark.parametrize("model", ["SPM", "DFN"])
def test_the_drawn_curve_follows_the_solution(model) -> None:
    t, capacity, voltage, _ = protocol.voltage_curve(discharge(model))
    drawn = simulate.curve(t, capacity, voltage, simulate.sample_by_shape(t, capacity, voltage))
    assert 100 < len(drawn["time_s"]) <= simulate.CURVE_POINTS
    assert (drawn["capacity_Ah"][0], drawn["voltage_V"][-1]) == (round(capacity[0], 6), round(voltage[-1], 5))
    assert np.abs(np.interp(capacity, drawn["capacity_Ah"], drawn["voltage_V"]) - voltage).max() < 0.002


def test_a_sharp_drop_keeps_its_points() -> None:
    """Half of the voltage range lies in the last thousandth of the capacity."""
    t = np.linspace(0, 1, 4001)
    voltage = 4 - 0.5 * t - 0.5 * np.clip((t - 0.999) / 0.001, 0, 1)
    idx = simulate.sample_by_shape(t, t, voltage)
    assert np.abs(np.interp(t, t[idx], voltage[idx]) - voltage).max() < 1e-5
    even = simulate.sample(len(t))
    assert np.abs(np.interp(t, t[even], voltage[even]) - voltage).max() > 0.1


def test_a_current_that_changes_sign_is_followed() -> None:
    t = np.linspace(0, 100, 4001)
    capacity, voltage = np.sin(t / 8), 3.7 + 0.2 * np.sin(t / 8 + 0.4)
    idx = simulate.sample_by_shape(t, capacity, voltage)
    assert len(idx) <= simulate.CURVE_POINTS and np.all(np.diff(idx) > 0)
    for values in (capacity, voltage):
        assert np.abs(np.interp(t, t[idx], values[idx]) - values).max() < 0.002


@pytest.mark.parametrize("n", [1, 2, 5])
def test_short_and_constant_curves(n) -> None:
    t = np.arange(n, dtype=float)
    idx = simulate.sample_by_shape(t, np.zeros(n), np.ones(n))
    assert list(idx) == ([0] if n == 1 else [0, n - 1])


def test_the_run_summary_uses_those_points(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(simulate, "sample_by_shape", lambda t, *_values: np.array([0, len(t) // 2, len(t) - 1]))
    monkeypatch.setattr(protocol, "STANDARD_C_RATES", (1.0,))
    export = importlib.util.spec_from_file_location("export_pybamm_bpx", SCRIPTS / "export-pybamm-bpx.py")
    module = importlib.util.module_from_spec(export)
    export.loader.exec_module(module)
    raw = json.dumps(module.export("Chen2020")[0]).encode("utf-8")
    body = {"id": "https://example.org/set", "name": "Example", "parameters_sha256": "0" * 64}
    dist = {"content_url": "https://example.org/set.json", "checksum": {"value": "0" * 64}}
    simulate.simulate_file("example", body, dist, raw, tmp_path)
    (run,) = json.loads(next(tmp_path.rglob("summary.json")).read_text(encoding="utf-8"))["runs"]
    assert run["status"] == "ok"
    assert len(run["curve"]["voltage_V"]) == 3
