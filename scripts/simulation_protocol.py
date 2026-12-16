"""The standard simulation protocol, shared by the record runs (simulate-parameter-sets.py) and the
PyBaMM version benchmark (benchmark_runner.py), so both apply exactly the same procedure.

Every parameter file gets the same runs, whether or not it carries measured data:

- standard runs: constant-current discharges at STANDARD_C_RATES of the file's own nominal
  capacity, from the initial state the file declares, at the file's own ambient temperature,
  to the file's own lower cut-off voltage;
- the model the file's header names (SPM, SPMe or DFN; DFN when the header names none);
- a lumped thermal model only when the file carries the thermal properties it needs.

When the file itself carries measured data (its BPX ``Validation`` section, and nothing from
elsewhere), each measured discharge is also replayed with its own current, and the two curves
are compared over the time both cover. BPX fixes no sign for current, so a case whose voltage
falls under a net negative current is read as a discharge. Standard runs above the highest
measured rate are marked as beyond the measured range.

The simulator benchmark also fixes the discretization, so every simulator solves the same discrete
problem: MESH_POINTS finite volumes in every domain, and backward Euler with a step of
1/STEPS_PER_DISCHARGE of the run's nominal duration (a measured current profile steps at its own
sample times), output on that grid, at full current from the first step. PyBaMM's solver may still
shorten a step where its error test fails (at SOLVER_RTOL), BattMo.jl only where Newton fails; both
record the steps they took. How BattMo's runs end is evened out in benchmark_battmo.py. The record
runs keep PyBaMM's own adaptive stepping and tolerances.

PyBaMM is imported where it is used, so a simulator that runs elsewhere (benchmark_battmo.py) can
take its cases from here without it.
"""
from __future__ import annotations

import json
import re
from typing import TYPE_CHECKING

import numpy as np

if TYPE_CHECKING:
    import pybamm

STANDARD_C_RATES = (0.05, 0.1, 0.2, 0.5, 1.0, 2.0)
DEFAULT_MODEL = "DFN"
MODELS = {"SPM": "SPM", "SPME": "SPMe", "DFN": "DFN", "P2D": "DFN"}
CONSTANT_CURRENT_TOLERANCE = 0.02  # relative spread below which a measured current counts as constant
MAX_REPLAY_POINTS = 5000  # a measured current profile is resampled to at most this many points
DENSE_POINTS = 4000  # even time points a solution is evaluated at, besides the solver's own steps
TIME_LIMIT_FACTOR = 5  # a constant-current run stops at the cut-off, or after five times its nominal duration
MESH_DOMAINS = ("x_n", "x_s", "x_p", "r_n", "r_p")
# Top-level keys a BPX file may carry that are not model parameters. bpx 1.1 refuses both.
NON_PARAMETER_KEYS = ("Metadata", "@context")
MESH_POINTS = 20  # finite volumes in every domain in the benchmark (PyBaMM's default)
STEPS_PER_DISCHARGE = 300  # the benchmark's time step is the run's nominal duration over this
# PyBaMM's solver in the benchmark. At its default rtol (1e-4) IDA's error test cuts backward Euler
# to 1.4 to 2.7 times the common steps; at 1e-3 to 1.1 to 1.5 times, with capacities within 0.006 %
# on the benchmark files (at 1e-2 they move by up to 0.3 %).
SOLVER_RTOL = 1e-3
SOLVER_ATOL = 1e-6


def model_choice(bpx: dict) -> tuple[str, str]:
    """The PyBaMM model the file says it was made for, and where that came from."""
    declared = str((bpx.get("Header") or {}).get("Model") or "").strip()
    model = MODELS.get(declared.upper())
    if model:
        return model, "the file's header"
    if declared:
        return DEFAULT_MODEL, f"the file names a model PyBaMM does not have ({declared}); {DEFAULT_MODEL} used"
    return DEFAULT_MODEL, f"the file names no model; {DEFAULT_MODEL} used"


def model_options(bpx: dict) -> dict:
    """Particle phases from the file, as in ingest-bpx-file.py's smoke run."""
    params = bpx.get("Parameterisation", {})
    phases = tuple(
        str(len(params.get(block, {}).get("Particle") or {}) or 1)
        for block in ("Negative electrode", "Positive electrode")
    )
    return {"particle phases": phases} if phases != ("1", "1") else {}


def declared_initial_soc(bpx: dict) -> float | None:
    """The initial state of charge the file declares (BPX 1.x State, older Cell), or None."""
    state = (bpx.get("State") or {}).get("Initial conditions") or {}
    cell = (bpx.get("Parameterisation") or {}).get("Cell") or {}
    for value in (state.get("Initial state-of-charge"), cell.get("Initial state-of-charge")):
        if isinstance(value, (int, float)):
            return float(value)
    return None


def without_metadata(bpx: dict) -> dict:
    """A shallow copy of the file without its top-level Metadata and @context; the model is the same."""
    return {key: value for key, value in bpx.items() if key not in NON_PARAMETER_KEYS}


def parameter_values(raw: bytes) -> pybamm.ParameterValues:
    """The file's parameters as PyBaMM reads them, initial state and temperatures included."""
    import pybamm

    return pybamm.ParameterValues.create_from_bpx_obj(without_metadata(json.loads(raw)))  # it rewrites the dict it gets


def model_for(name: str, options: dict, thermal: bool):
    import pybamm

    return getattr(pybamm.lithium_ion, name)({**options, "thermal": "lumped"} if thermal else dict(options))


def thermal_support(raw: bytes, model: str, options: dict) -> tuple[bool, str]:
    """Whether PyBaMM's lumped thermal model runs on the file's own properties."""
    import pybamm

    try:
        sim = pybamm.Simulation(model_for(model, options, True), parameter_values=parameter_values(raw),
                                experiment=pybamm.Experiment(["Rest for 10 seconds"]))
        sim.solve()
    except KeyError:
        return False, "Isothermal: the file has no thermal properties."
    except Exception:  # noqa: BLE001
        return False, "Isothermal: the thermal model did not run on this file."
    return True, "Lumped thermal model."


def measured_cases(bpx: dict) -> list[dict]:
    """The measured discharges in the file's own Validation section."""
    cases = []
    for key, data in (bpx.get("Validation") or {}).items():
        try:
            t = np.asarray(data["Time [s]"], dtype=float)
            current = np.asarray(data["Current [A]"], dtype=float)
            voltage = np.asarray(data["Voltage [V]"], dtype=float)
        except (KeyError, TypeError, ValueError):
            continue
        if len(t) < 2 or not (len(t) == len(current) == len(voltage)):
            continue
        t = t - t[0]
        capacity = np.concatenate([[0.0], np.cumsum(np.diff(t) * (current[1:] + current[:-1]) / 2)]) / 3600
        # BPX fixes no sign for current: its own examples give a discharge as negative, other files as
        # positive, which is PyBaMM's convention. A case whose voltage falls while the net current is
        # negative is read with the sign reversed.
        reversed_sign = bool(capacity[-1] < 0 and voltage[-1] < voltage[0])
        if reversed_sign:
            current, capacity = -current, -capacity
        mean = float(np.mean(current))
        constant = mean > 0 and float(np.ptp(current)) <= CONSTANT_CURRENT_TOLERANCE * abs(mean)
        cases.append({
            "key": key, "constant": constant, "current_A": mean if constant else None, "reversed_sign": reversed_sign,
            "peak_current_A": float(np.max(np.abs(current))),
            "t": t, "current": current, "voltage": voltage, "capacity": capacity,
        })
    return cases


def slug(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9]+", "-", text).strip("-").lower() or "case"


def run_specs(bpx: dict, nominal: float, cases: list[dict]) -> list[dict]:
    """Standard runs for every file, then one replay per measured discharge the file carries."""
    max_measured = max((c["peak_current_A"] / nominal for c in cases), default=None)
    specs = []
    for rate in STANDARD_C_RATES:
        specs.append({
            "id": f"standard_{rate:g}C", "kind": "standard", "c_rate": rate,
            "current_A": round(rate * nominal, 6), "protocol": f"constant-current discharge at {rate:g}C",
            "beyond_measured_range": None if max_measured is None else bool(rate > max_measured * 1.001),
        })
    for case in cases:
        if case["constant"]:
            specs.append({
                "id": f"measured_{slug(case['key'])}", "kind": "measured_replay", "case": case["key"],
                "c_rate": round(case["current_A"] / nominal, 4), "current_A": round(case["current_A"], 6),
                "protocol": "constant-current discharge at the measured mean current",
            })
        else:
            points = min(len(case["t"]), MAX_REPLAY_POINTS)
            specs.append({
                "id": f"measured_{slug(case['key'])}", "kind": "measured_replay", "case": case["key"],
                "c_rate": None, "current_A": None,
                "protocol": f"the measured current profile ({points} points)",
            })
    return specs


def replay_profile(case: dict) -> np.ndarray:
    """(time, current) for a measured current profile, resampled when it has too many points."""
    t, current = case["t"], case["current"]
    if len(t) > MAX_REPLAY_POINTS:
        grid = np.linspace(t[0], t[-1], MAX_REPLAY_POINTS)
        current = np.interp(grid, t, current)
        t = grid
    return np.column_stack([t, current])


def time_step(spec: dict) -> float | None:
    """The benchmark's time step for a constant-current run, in seconds; None for a measured current
    profile, which steps at its own sample times."""
    return 3600 / spec["c_rate"] / STEPS_PER_DISCHARGE if spec["current_A"] is not None else None


def benchmark_cases(bpx: dict) -> dict:
    """Everything a simulator outside PyBaMM needs to run a file's benchmark cases: the model as PyBaMM
    picks it, currents in ampere, positive for discharge, the cut-off, the time step and how many steps
    a constant-current run may take (the same time limit as PyBaMM's), and each measured profile, so
    that it decides no sign, rate, cut-off or step itself."""
    cell = bpx["Parameterisation"]["Cell"]
    nominal = float(cell["Nominal cell capacity [A.h]"])
    cases = measured_cases(bpx)
    by_key = {case["key"]: case for case in cases}
    out = []
    for spec in run_specs(bpx, nominal, cases):
        entry = {key: spec.get(key) for key in ("id", "kind", "c_rate", "current_A", "case", "beyond_measured_range")}
        entry["time_step_s"] = time_step(spec)
        if spec["current_A"] is None:
            profile = replay_profile(by_key[spec["case"]])
            entry["times_s"] = profile[:, 0].tolist()
            entry["currents_A"] = profile[:, 1].tolist()
        out.append(entry)
    return {"model": model_choice(bpx)[0], "declared_model": (bpx.get("Header") or {}).get("Model"),
            "nominal_capacity_Ah": nominal, "lower_cutoff_V": float(cell["Lower voltage cut-off [V]"]),
            "max_steps": TIME_LIMIT_FACTOR * STEPS_PER_DISCHARGE, "cases": out}


def experiment_step(spec: dict, lower_cutoff: float, case: dict | None = None):
    """The one experiment step of a run."""
    import pybamm

    if spec["current_A"] is not None:
        # PyBaMM stops a step after 24 h by default, before the cut-off at low rates when the cell
        # holds more than its nominal capacity.
        hours = TIME_LIMIT_FACTOR / spec["c_rate"]
        return f"Discharge at {spec['current_A']:.6g} A for {hours:.6g} hours or until {lower_cutoff:.6g} V"
    # A current profile has no single direction, so the cut-off needs its operator spelled out.
    return pybamm.step.current(replay_profile(case), termination=f"< {lower_cutoff:.6g} V")


def solve(raw: bytes, spec: dict, model: str, options: dict, thermal: bool, lower_cutoff: float,
          case: dict | None = None, benchmark: bool = False):
    """One run of the protocol; returns (simulation, solution). With ``benchmark``, on the benchmark's
    discretization (see the module docstring); otherwise with PyBaMM's defaults."""
    import pybamm

    step = experiment_step(spec, lower_cutoff, case)
    if not benchmark:
        sim = pybamm.Simulation(model_for(model, options, thermal), parameter_values=parameter_values(raw),
                                experiment=pybamm.Experiment([step]))
        return sim, sim.solve()
    dt = time_step(spec)
    if dt is None:
        spacing = np.diff(replay_profile(case)[:, 0])
        first, largest = float(spacing[0]), float(spacing.max())
    else:
        first = largest = dt
    # Backward Euler (BDF order 1) starting at the full step and never above it. A fixed step can't
    # be forced: IDA can't take the jump from rest to full current in one step of this size.
    solver = pybamm.IDAKLUSolver(rtol=SOLVER_RTOL, atol=SOLVER_ATOL,
                                 options={"max_order_bdf": 1, "dt_init": first, "dt_max": largest})
    experiment = pybamm.Experiment([step], period=f"{dt:.6g} seconds") if dt else pybamm.Experiment([step])
    built = model_for(model, options, thermal)
    # Every spatial variable in the model's default mesh, particle phases included (and those this
    # model doesn't use, such as y, z and the particle-size variables, which change nothing)
    sim = pybamm.Simulation(built, parameter_values=parameter_values(raw), experiment=experiment, solver=solver,
                            var_pts={name: MESH_POINTS for name in built.default_var_pts})
    return sim, sim.solve()


def dense_times(solution, points: int = DENSE_POINTS) -> np.ndarray:
    """The solver's own time steps together with an even grid.

    The solver takes long steps where the solution is smooth, hours apart for an SPM at a low rate.
    A straight line between two such steps is far from the solution, so results are evaluated here.
    """
    stored = np.asarray(solution["Time [s]"].entries, dtype=float)
    return np.union1d(stored, np.linspace(stored[0], stored[-1], points))


def voltage_curve(solution) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """(time, discharge capacity, voltage, current) of a run, on the dense times."""
    t = dense_times(solution)
    names = ("Discharge capacity [A.h]", "Voltage [V]", "Current [A]")
    return t, *(np.asarray(solution[name](t=t), dtype=float) for name in names)


def solver_steps(solution) -> int | None:
    """The time steps PyBaMM's solver took, where the release reports them."""
    counts = [getattr(getattr(sub, "solver_statistics", None), "number_of_steps", None)
              for sub in getattr(solution, "sub_solutions", [])]
    counts = [count for count in counts if isinstance(count, int)]
    return sum(counts) if counts else None


def mesh_and_solver(sim) -> dict:
    points = {getattr(k, "name", str(k)): int(v) for k, v in (getattr(sim, "var_pts", None) or {}).items()}
    return {
        "mesh_points": {name: points[name] for name in MESH_DOMAINS if name in points},
        "solver": type(sim.solver).__name__,
        "solver_rtol": getattr(sim.solver, "rtol", None),
        "solver_atol": getattr(sim.solver, "atol", None),
    }


def first_step_end(spec: dict, case: dict) -> float:
    """When the benchmark's first time step of a replay ends. Before that, the simulators do not state the same voltage:
    the first point is the cell under load in PyBaMM and at rest in BattMo.jl."""
    return time_step(spec) or float(case["t"][1])


def agreement(case: dict, t_sim, voltage_sim, capacity_sim, start: float = 0.0) -> dict:
    """Voltage difference from ``start`` over the time both curves cover, and the capacity difference at the end.

    The simulated curve is read with straight lines between its points, so pass it on dense times.
    """
    t, voltage = case["t"], case["voltage"]
    covered = (t >= start) & (t <= t_sim[-1])
    if covered.sum() < 2:
        return {"compared_points": int(covered.sum())}
    difference = np.interp(t[covered], t_sim, voltage_sim) - voltage[covered]
    measured_end = float(case["capacity"][-1])
    return {
        "rmse_mV": round(float(np.sqrt(np.mean(difference ** 2))) * 1000, 1),
        "max_abs_difference_mV": round(float(np.max(np.abs(difference))) * 1000, 1),
        "capacity_difference_percent": (
            round((float(capacity_sim[-1]) - measured_end) / measured_end * 100, 2) if measured_end else None
        ),
        "measured_time_covered_percent": round(min(1.0, float(t_sim[-1]) / float(t[-1])) * 100, 1),
        "compared_points": int(covered.sum()),
    }
