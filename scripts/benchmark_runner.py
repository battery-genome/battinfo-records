#!/usr/bin/env python3
"""Run the standard simulation protocol on BPX files inside one PyBaMM installation, timing each case.

Called by benchmark-simulators.py once per PyBaMM release, in an environment that has that
release installed. It applies the same protocol as the record runs (simulation_protocol.py):
the standard discharges for every file, plus a replay of each measured discharge the file itself
carries, compared with the measurement, on the benchmark's discretization (the same mesh and time
step as BattMo.jl's runs; see simulation_protocol.py).

Each case is solved once to warm up (discarded), then REPEATS times; the wall time includes model
building and solving, and the median is reported. Import time is reported once, separately.

With ``--isothermal-reference`` (given to the pinned release when BattMo.jl is benchmarked too), a
file the protocol runs with the lumped thermal model is also run isothermal, as ``isothermal_cases``:
BattMo.jl has no counterpart of that thermal model, and this gives its isothermal runs the same
problem to be compared with.

    python scripts/benchmark_runner.py --files files.json --out result.json [--isothermal-reference]
"""
from __future__ import annotations

import argparse
import json
import platform
import statistics
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

REPEATS = 3


def first_line(exc: Exception) -> str:
    return f"{type(exc).__name__}: {(str(exc).splitlines() or [''])[0][:300]}"


def run_cases(protocol, raw: bytes, bpx: dict, model: str, options: dict, thermal: bool) -> dict:
    """Every case of the protocol for one file, timed: {case id: result}."""
    cell = bpx["Parameterisation"]["Cell"]
    nominal = float(cell["Nominal cell capacity [A.h]"])
    lower = float(cell["Lower voltage cut-off [V]"])
    cases = protocol.measured_cases(bpx)
    cases_by_key = {case["key"]: case for case in cases}
    outcome = {}
    for spec in protocol.run_specs(bpx, nominal, cases):
        case = cases_by_key.get(spec.get("case", ""))
        about = {"kind": spec["kind"], "c_rate": spec["c_rate"], "case": spec.get("case"),
                 "beyond_measured_range": spec.get("beyond_measured_range")}
        try:
            protocol.solve(raw, spec, model, options, thermal, lower, case, benchmark=True)  # warm-up, discarded
            times = []
            for _ in range(REPEATS):
                start = time.perf_counter()
                _, solution = protocol.solve(raw, spec, model, options, thermal, lower, case, benchmark=True)
                times.append(time.perf_counter() - start)
        except Exception as exc:  # noqa: BLE001 - a case that does not solve is a result
            outcome[spec["id"]] = {**about, "status": "failed", "error": first_line(exc)}
            print(f"  {spec['id']}: failed ({first_line(exc)})", flush=True)
            continue
        t, capacity, voltage, _ = protocol.voltage_curve(solution)
        entry = {**about, "status": "ran", "median_s": round(statistics.median(times), 4),
                 "runs_s": [round(x, 4) for x in times], "capacity_Ah": round(float(capacity[-1]), 6),
                 "steps": protocol.solver_steps(solution)}
        if case is not None:
            entry["agreement"] = protocol.agreement(case, t, voltage, capacity, protocol.first_step_end(spec, case))
        outcome[spec["id"]] = entry
        print(f"  {spec['id']}{'' if thermal else ' (isothermal)'}: {entry['median_s']:.3f} s, "
              f"{entry['capacity_Ah']:.4f} Ah", flush=True)
    return outcome


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--files", type=Path, required=True, help="JSON list of {iri, path} for the BPX files")
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--isothermal-reference", action="store_true",
                        help="also run files that use the thermal model isothermal")
    args = parser.parse_args()

    started = time.perf_counter()
    import pybamm

    import simulation_protocol as protocol
    import_s = round(time.perf_counter() - started, 2)

    files = json.loads(args.files.read_text(encoding="utf-8"))
    results = {}
    for item in files:
        raw = Path(item["path"]).read_bytes()
        bpx = json.loads(raw)
        try:
            protocol.parameter_values(raw)
        except Exception as exc:  # noqa: BLE001 - this release cannot read the file: a result
            results[item["iri"]] = {"read": False, "error": first_line(exc)}
            print(f"{item['iri']}: cannot read ({first_line(exc)})", flush=True)
            continue
        model, _ = protocol.model_choice(bpx)
        options = protocol.model_options(bpx)
        thermal, _ = protocol.thermal_support(raw, model, options)
        results[item["iri"]] = {"read": True, "model": model, "thermal": thermal,
                                "cases": run_cases(protocol, raw, bpx, model, options, thermal)}
        if thermal and args.isothermal_reference:
            results[item["iri"]]["isothermal_cases"] = run_cases(protocol, raw, bpx, model, options, False)

    args.out.write_text(json.dumps({
        "pybamm": pybamm.__version__, "python": platform.python_version(), "import_s": import_s,
        "repeats": REPEATS, "files": results,
    }, indent=1), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
