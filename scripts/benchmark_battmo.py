#!/usr/bin/env python3
"""Run the standard simulation protocol on BPX files with BattMo.jl, timing each case.

Called by benchmark-simulators.py once per BattMo.jl version, with a Julia project that has that
version installed; the counterpart of benchmark_runner.py for PyBaMM. The cases come from
simulation_protocol.py (benchmark_cases), so BattMo runs exactly what PyBaMM runs, on the same
discretization. battmo_runner.jl only executes them and returns the curves; the comparison with
each file's measured data is the protocol's own agreement(). Needs numpy, not PyBaMM.

Two differences in how the codes end a run are evened out here, both within one time step:

- BattMo keeps no step past the lower cut-off, where PyBaMM locates the crossing. When a
  constant-current run stopped before its step limit, so the crossing lies within the next step, the
  curve and the capacity are extended to the cut-off along a parabola through the last three points
  (a line through the last two if the parabola doesn't reach it), never by more than that one step
  (``cutoff_extrapolated_s`` says by how much). On the benchmark files this puts BattMo's capacity
  within 0.3 % of PyBaMM's, and within 0.15 % in all but one case. Without it BattMo reads up to one step (0.33 %) low.
- BattMo follows a measured current profile at constant voltage once it reaches the cut-off, where
  PyBaMM stops. The curve is cut where it first reaches the cut-off.

A case whose median current differs from the one asked for by more than CURRENT_TOLERANCE is marked
failed (the median, so a current ramp doesn't count): BattMo sets the current through a rate of the capacity it computes itself. A case BattMo
could only complete with its own current ramp over the first seconds carries ``current_ramp``.

    python scripts/benchmark_battmo.py --files files.json --project <julia project> --out result.json
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))

import simulation_protocol as protocol  # noqa: E402

RUNNER = Path(__file__).resolve().parent / "battmo_runner.jl"
ABOUT = ("kind", "c_rate", "case", "beyond_measured_range")
CURRENT_TOLERANCE = 1e-3  # relative
AT_CUTOFF_V = 1e-4  # a profile's voltage this close to the cut-off counts as having reached it


def to_cutoff(t, voltage, capacity, current: float, cutoff: float, step: float):
    """A constant-current curve that stopped at the cut-off, extended to it within one step, and by how
    many seconds."""
    if len(t) < 3 or voltage[-1] <= cutoff:
        return t, voltage, capacity, None
    ahead = t[-3:] - t[-1]
    roots = np.roots(np.polyfit(ahead, voltage[-3:] - cutoff, 2))
    crossings = [root.real for root in roots if abs(root.imag) < 1e-9 and root.real > 0]
    slope = (voltage[-1] - voltage[-2]) / (t[-1] - t[-2])
    if crossings:
        extra = min(crossings)
    elif slope < 0:
        extra = (voltage[-1] - cutoff) / -slope
    else:
        extra = step
    extra = float(min(extra, step))
    return (np.append(t, t[-1] + extra), np.append(voltage, cutoff),
            np.append(capacity, capacity[-1] + current * extra / 3600), extra)


def until_cutoff(t, voltage, capacity, cutoff: float):
    """A profile replay up to the first point at the cut-off."""
    reached = np.nonzero(voltage[1:] <= cutoff + AT_CUTOFF_V)[0]
    if reached.size == 0:
        return t, voltage, capacity
    end = int(reached[0]) + 2
    return t[:end], voltage[:end], capacity[:end]


def case_result(case: dict, got: dict, cutoff: float, max_steps: int, measured: dict) -> dict:
    about = {key: case[key] for key in ABOUT}
    if got["status"] != "ran":
        return {**about, "status": "failed", "error": got.get("error", "")}
    t, voltage = np.asarray(got["t"]), np.asarray(got["voltage"])
    current, capacity = np.asarray(got["current"]), np.asarray(got["capacity"])
    extra = None
    if case["current_A"] is not None:
        applied = float(np.median(current[t > 0])) if np.any(t > 0) else 0.0
        if abs(applied - case["current_A"]) > CURRENT_TOLERANCE * case["current_A"]:
            return {**about, "status": "failed",
                    "error": f"BattMo.jl applied {applied:.6g} A where {case['current_A']:.6g} A was asked for"}
        if len(t) - 1 < max_steps:  # it stopped at the cut-off, not at the time limit
            t, voltage, capacity, extra = to_cutoff(t, voltage, capacity, float(current[-1]), cutoff, case["time_step_s"])
    else:
        t, voltage, capacity = until_cutoff(t, voltage, capacity, cutoff)
    entry = {**about, "status": "ran", "median_s": round(got["median_s"], 4),
             "runs_s": [round(x, 4) for x in got["runs_s"]], "first_s": round(got["first_s"], 2),
             "capacity_Ah": round(float(capacity[-1]), 6), "steps": got["steps"]}
    if got.get("current_ramp"):
        entry["current_ramp"] = True
    if extra is not None:
        entry["cutoff_extrapolated_s"] = round(extra, 2)
    measured_case = measured.get(case["case"] or "")
    if measured_case is not None:
        start = protocol.first_step_end(case, measured_case)
        entry["agreement"] = protocol.agreement(measured_case, t, voltage, capacity, start)
    return entry


def results_for(job: dict, file: dict, measured: dict) -> dict:
    """One file's results in benchmark_runner.py's shape."""
    if not file.get("read") or "not_run" in file:
        return file
    cases = {case["id"]: case_result(case, file["cases"].get(case["id"], {"status": "failed", "error": "no result"}),
                                     job["lower_cutoff_V"], job["max_steps"], measured)
             for case in job["cases"]}
    return {"read": True, "model": file["model"], "thermal": False, "cases": cases}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--files", type=Path, required=True, help="JSON list of {iri, path} for the BPX files")
    parser.add_argument("--project", type=Path, required=True, help="Julia project with BattMo installed")
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--julia", default="julia")
    parser.add_argument("--timeout", type=int, default=2 * 3600, help="seconds for all files")
    args = parser.parse_args()

    jobs, measured = [], {}
    for item in json.loads(args.files.read_text(encoding="utf-8")):
        bpx = json.loads(Path(item["path"]).read_bytes())
        jobs.append({"iri": item["iri"], "path": item["path"], **protocol.benchmark_cases(bpx)})
        measured[item["iri"]] = {case["key"]: case for case in protocol.measured_cases(bpx)}
    cases_json = args.out.with_name(f"{args.out.stem}-cases.json")
    curves_json = args.out.with_name(f"{args.out.stem}-curves.json")
    cases_json.write_text(json.dumps(jobs), encoding="utf-8")

    command = [args.julia, "--startup-file=no", f"--project={args.project}", str(RUNNER), str(cases_json),
               str(curves_json)]
    proc = subprocess.run(command, check=False, timeout=args.timeout)
    if proc.returncode != 0 or not curves_json.exists():
        return proc.returncode or 1
    raw = json.loads(curves_json.read_text(encoding="utf-8"))
    results = {job["iri"]: results_for(job, raw["files"][job["iri"]], measured[job["iri"]]) for job in jobs}
    args.out.write_text(json.dumps({
        "battmo": raw["battmo_version"], "julia": raw["julia"], "import_s": round(raw["import_s"], 2),
        "repeats": raw["repeats"], "files": results,
    }, indent=1), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
