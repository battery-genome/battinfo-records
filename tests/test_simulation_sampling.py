"""Results do not depend on how few time steps the solver stores.

The tests need PyBaMM with bpx, as the scripts do:

    uv run --no-project --with "pybamm[bpx]==26.10.1.1" --with pytest pytest tests
"""
from __future__ import annotations

import importlib.util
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


def test_profiles_have_enough_time_points(spm, tmp_path):
    assert len(spm["Time [s]"].entries) < simulate.MIN_PROFILE_TIME_POINTS
    manifest = simulate.write_profiles(spm, tmp_path, thermal=False)
    assert manifest["time_points"] >= simulate.MIN_PROFILE_TIME_POINTS
    for entry in manifest["files"]["profiles.f32"]["variables"] + manifest["files"]["particles.f32"]["variables"]:
        assert entry["shape"][0] == manifest["time_points"]


def test_profiles_of_a_finely_stored_run_are_its_own_steps(tmp_path):
    solution = discharge("SPM", period="5 minutes")
    stored = np.asarray(solution["Time [s]"].entries)
    assert len(stored) >= simulate.MIN_PROFILE_TIME_POINTS
    assert np.array_equal(simulate.profile_times(solution), stored[simulate.sample(len(stored), simulate.MAX_PROFILE_TIME_POINTS)])
