#!/usr/bin/env python3
"""Precompute PyBaMM simulations for every parameter-set record with a runnable BPX file.

For each record under ``records/parameter-set/`` whose BPX file passed its
``simulation_smoke`` check (the ``runnable`` conversion when there is one,
otherwise the ``source``), the script downloads the file, checks its sha256,
and applies the standard protocol in ``simulation_protocol.py``: the same
constant-current discharges for every file, with the model, initial state,
ambient temperature and cut-off the file itself states. When the file carries
measured discharges (its own ``Validation`` section), each is also replayed
with its own current and compared.

Output is one run set per file, in a write-once layout:

    simulations/runs/<parameters_sha256>/pybamm-<version>/g<generator>/
        summary.json            voltage curves, measured curves, agreement
        <run>/manifest.json     variable names, units, shapes, coordinates
        <run>/profiles.f32      through-cell profiles and scalars
        <run>/particles.f32     concentration inside the particles
    simulations/indexes/<stamp>.json    every current run set (and the latest benchmark), with sha256
    simulations/latest.json             points at the newest index

Arrays are little-endian float32, row-major, time first, so a browser reads
them with ``new Float32Array(buffer, offset, length)`` and numpy with
``np.frombuffer(..., "<f4")``. Run-set files carry no timestamps or timings,
so the same input gives the same summary.

``--out`` writes the tree locally. ``--upload`` also copies it to the bucket
named by R2_BUCKET (credentials R2_ACCESS_KEY_ID, R2_SECRET_ACCESS_KEY,
R2_ENDPOINT): run-set files are never overwritten (existing keys are skipped),
nothing outside ``simulations/`` is ever written, and a new index plus
``latest.json`` are written only when the index changed. The uploaded index
lists a run set for every record with a runnable file: a record this run left
out (``--only``) or failed to simulate keeps its run set from the current index,
so one bad file never takes the others off the site; a record no longer in the
repository drops out.

    uv run --no-project --with "pybamm[bpx]==26.10.1.1" --with boto3 \\
        python scripts/simulate-parameter-sets.py --out ../sim-out [--upload]
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import numpy as np  # noqa: E402
import pybamm  # noqa: E402

import simulation_protocol as protocol  # noqa: E402
from simulation_files import PREFIX, Bucket, dumps, fetch, find_records, sha256  # noqa: E402

GENERATOR_VERSION = 5  # 2: one standard protocol for every file, no temperature grid, measured replays;
# 3: no 24 h limit on a discharge, measured current read with either sign;
# 4: curves, energy and agreement on dense times, not on the solver's own steps; curve points where the line needs them;
# 5: the other models on the measured discharges
CURVE_POINTS = 200
MIN_PROFILE_TIME_POINTS = 200  # a solution with fewer steps gets even time points in between
MAX_PROFILE_TIME_POINTS = 1000

# Through-cell profiles and scalars, (PyBaMM variable, coordinate). Temperature only for thermal runs.
PROFILE_VARIABLES = (
    ("Electrolyte concentration [mol.m-3]", "x"),
    ("Electrolyte potential [V]", "x"),
    ("Negative electrode potential [V]", "x_n"),
    ("Positive electrode potential [V]", "x_p"),
    ("Negative particle surface concentration [mol.m-3]", "x_n"),
    ("Positive particle surface concentration [mol.m-3]", "x_p"),
    ("Cell temperature [K]", "x"),
    ("Voltage [V]", None),
    ("Current [A]", None),
    ("Volume-averaged cell temperature [K]", None),
)
THERMAL_ONLY = {"Cell temperature [K]", "Volume-averaged cell temperature [K]"}
# Concentration inside the particles, (PyBaMM variable, radial coordinate, through-cell coordinate).
PARTICLE_VARIABLES = (
    ("Negative particle concentration [mol.m-3]", "r_n", "x_n"),
    ("Positive particle concentration [mol.m-3]", "r_p", "x_p"),
)
COORDINATES = {"x": "x [m]", "x_n": "x_n [m]", "x_p": "x_p [m]", "r_n": "r_n [m]", "r_p": "r_p [m]"}


def rounded(values, digits: int) -> list[float]:
    return [round(float(v), digits) for v in np.asarray(values).ravel()]


def sample(n: int, points: int = CURVE_POINTS) -> np.ndarray:
    """Indices of at most ``points`` samples, first and last included."""
    return np.unique(np.linspace(0, n - 1, min(points, n)).round().astype(int))


def split_unit(name: str) -> tuple[str, str]:
    match = re.match(r"^(.*?)\s*\[(.*)\]$", name)
    return (match.group(1), match.group(2)) if match else (name, "")


def sample_by_shape(t, capacity, voltage, points: int = CURVE_POINTS) -> np.ndarray:
    """Indices of at most ``points`` samples whose straight lines follow the solution closely.

    Starts with both ends and keeps adding the sample that the lines miss most. Even steps in time leave a
    few points for the voltage drop at the end of a discharge, where the lines then miss the solution by up
    to hundreds of millivolts.
    """
    t = np.asarray(t, dtype=float)
    scaled = [np.asarray(values, dtype=float) / (np.ptp(values) or 1.0) for values in (capacity, voltage)]
    keep = np.array([0, len(t) - 1])
    while len(keep) < min(points, len(t)):
        miss = np.max([np.abs(np.interp(t, t[keep], values[keep]) - values) for values in scaled], axis=0)
        worst = int(np.argmax(miss))
        if miss[worst] < 1e-6:
            break
        keep = np.sort(np.append(keep, worst))
    return np.unique(keep)


def curve(t, capacity, voltage, idx: np.ndarray) -> dict:
    return {
        "time_s": rounded(np.asarray(t)[idx], 1),
        "capacity_Ah": rounded(np.asarray(capacity)[idx], 6),
        "voltage_V": rounded(np.asarray(voltage)[idx], 5),
    }


def write_arrays(path: Path, arrays: list[tuple[str, str | list, np.ndarray]]) -> tuple[list[dict], str]:
    """Concatenate float32 arrays into one file; return their layout and the file's sha256."""
    layout, chunks, offset = [], [], 0
    for name, domain, array in arrays:
        data = np.ascontiguousarray(array, dtype="<f4")
        label, unit = split_unit(name)
        layout.append({
            "name": name, "label": label, "unit": unit, "domain": domain,
            "shape": list(data.shape), "offset_bytes": offset, "length": int(data.size),
        })
        chunks.append(data.tobytes())
        offset += data.nbytes
    blob = b"".join(chunks)
    path.write_bytes(blob)
    return layout, sha256(blob)


def profile_times(solution) -> tuple[np.ndarray, np.ndarray | None]:
    """The times of the profiles, and the solver steps they are, or None when they lie between steps too.

    They are the solver's own steps, thinned when there are many and filled in when there are few.
    """
    stored = np.asarray(solution["Time [s]"].entries)
    if len(stored) < MIN_PROFILE_TIME_POINTS:
        return protocol.dense_times(solution, MIN_PROFILE_TIME_POINTS), None
    keep = sample(len(stored), MAX_PROFILE_TIME_POINTS)
    return stored[keep], keep


def values_at(variable, times: np.ndarray, steps: np.ndarray | None) -> np.ndarray:
    """A variable at the profile times, time last.

    At the solver's own steps the stored values are read. PyBaMM, called with exactly those times, returns its
    plotting array instead, which has extra nodes at the edges of the domain.
    """
    return np.asarray(variable(t=times) if steps is None else variable.entries[..., steps])


def write_profiles(solution, run_dir: Path, thermal: bool) -> dict:
    run_dir.mkdir(parents=True, exist_ok=True)
    times, steps = profile_times(solution)
    coordinates = {"time_s": rounded(times, 3)}
    for key, variable in COORDINATES.items():
        entries = np.asarray(solution[variable].entries)
        first = entries[:, 0] if entries.ndim == 2 else entries[:, 0, 0]
        coordinates[f"{key}_m"] = [float(f"{v:.6g}") for v in first]

    unavailable, profile_arrays, particle_arrays = [], [], []
    for name, domain in PROFILE_VARIABLES:
        if name in THERMAL_ONLY and not thermal:
            continue
        try:
            values = values_at(solution[name], times, steps)
        except KeyError:
            unavailable.append(name)
            continue
        profile_arrays.append((name, domain, values.T if domain else values))  # (time, x) or (time,)
    for name, radial, through in PARTICLE_VARIABLES:
        try:
            values = values_at(solution[name], times, steps)  # (r, x, time)
        except KeyError:
            unavailable.append(name)
            continue
        particle_arrays.append((name, [through, radial], values.transpose(2, 1, 0)))  # (time, x, r)

    for name, domain, array in profile_arrays + particle_arrays:
        axes = [domain] if isinstance(domain, str) else domain or []
        expected = (len(times), *(len(coordinates[f"{axis}_m"]) for axis in axes))
        if array.shape != expected:
            raise ValueError(f"{name} has the shape {array.shape}, and its coordinates have {expected}")

    files = {}
    for filename, arrays in (("profiles.f32", profile_arrays), ("particles.f32", particle_arrays)):
        if not arrays:
            continue
        layout, digest = write_arrays(run_dir / filename, arrays)
        files[filename] = {"sha256": digest, "variables": layout}
    manifest = {
        "dtype": "float32", "byte_order": "little", "layout": "row-major, time first",
        "time_points": int(len(times)), "coordinates": coordinates, "files": files,
        "unavailable": unavailable,
    }
    (run_dir / "manifest.json").write_bytes(dumps(manifest))
    return manifest


def other_models(raw: bytes, specs: list[dict], cases: dict[str, dict], model: str, options: dict, thermal: bool,
                 lower: float) -> dict[str, dict[str, dict]]:
    """How the models the file does not name agree with each measured discharge: {run id: {model: agreement}}.

    The same file, options, thermal model and cut-off as the file's own runs, so only the model differs.
    A model that does not run on the file says why.
    """
    results: dict[str, dict[str, dict]] = {}
    for name in dict.fromkeys(protocol.MODELS.values()):
        if name == model:
            continue
        for spec in specs:
            if spec["kind"] != "measured_replay":
                continue
            case = cases[spec["case"]]
            try:
                _, solution = protocol.solve(raw, spec, name, options, thermal, lower, case)
                t, capacity, voltage, _ = protocol.voltage_curve(solution)
                result = protocol.agreement(case, t, voltage, capacity)
            except Exception as exc:  # noqa: BLE001 - a model that does not run is a result
                result = {"error": f"{type(exc).__name__}: {str(exc).splitlines()[0][:300]}"}
            results.setdefault(spec["id"], {})[name] = result
            print(f"  {spec['id']} with {name}: {result.get('rmse_mV', result.get('error'))}")
    return results


def simulate_file(folder: str, body: dict, dist: dict, raw: bytes, out_root: Path) -> dict:
    bpx = json.loads(raw)
    cell = bpx.get("Parameterisation", {}).get("Cell", {})
    nominal = float(cell["Nominal cell capacity [A.h]"])
    lower, upper = float(cell["Lower voltage cut-off [V]"]), float(cell["Upper voltage cut-off [V]"])
    model, model_source = protocol.model_choice(bpx)
    options = protocol.model_options(bpx)
    thermal, thermal_note = protocol.thermal_support(raw, model, options)
    values = protocol.parameter_values(raw)
    ambient_c = round(float(values["Ambient temperature [K]"]) - 273.15, 2)
    initial_soc = protocol.declared_initial_soc(bpx)

    cases = protocol.measured_cases(bpx)
    specs = protocol.run_specs(bpx, nominal, cases)
    cases_by_key = {case["key"]: case for case in cases}
    max_measured = max((c["peak_current_A"] / nominal for c in cases), default=None)

    run_set = f"{PREFIX}/runs/{body['parameters_sha256']}/pybamm-{pybamm.__version__}/g{GENERATOR_VERSION}"
    run_set_dir = out_root / run_set
    runs, solutions, numerics = [], {}, None
    for spec in specs:
        entry = {**spec, "temperature_C": ambient_c}
        case = cases_by_key.get(spec.get("case", ""))
        try:
            sim, solution = protocol.solve(raw, spec, model, options, thermal, lower, case)
        except Exception as exc:  # noqa: BLE001 - a failed run is a result, not a crash
            entry.update(status="failed", error=f"{type(exc).__name__}: {str(exc).splitlines()[0][:300]}")
            print(f"  {spec['id']}: failed ({entry['error']})")
            runs.append(entry)
            continue
        numerics = numerics or protocol.mesh_and_solver(sim)
        t, capacity, voltage, current = protocol.voltage_curve(solution)
        solutions[spec["id"]] = (t, capacity, voltage)
        # PyBaMM reports discharge energy only when asked to; integrate V*I here instead.
        power = voltage * current
        energy = round(float(np.sum(np.diff(t) * (power[1:] + power[:-1]) / 2)) / 3600, 5)
        entry.update(
            status="ok", curve=curve(t, capacity, voltage, sample_by_shape(t, capacity, voltage)),
            end={"capacity_Ah": round(float(capacity[-1]), 6), "energy_Wh": energy,
                 "duration_s": round(float(t[-1]), 1), "voltage_V": round(float(voltage[-1]), 5)},
        )
        if spec["kind"] == "standard":  # profiles for the standard runs only: the same for every file
            manifest = write_profiles(solution, run_set_dir / spec["id"], thermal)
            entry["profiles"] = {
                "manifest": f"{run_set}/{spec['id']}/manifest.json",
                "manifest_sha256": sha256((run_set_dir / spec["id"] / "manifest.json").read_bytes()),
                "files": {name: f"{run_set}/{spec['id']}/{name}" for name in manifest["files"]},
                "time_points": manifest["time_points"],
            }
        print(f"  {spec['id']}: {entry['end']['capacity_Ah']:.4f} Ah")
        runs.append(entry)

    compared = other_models(raw, specs, cases_by_key, model, options, thermal, lower)
    measured = []
    for spec in (s for s in specs if s["kind"] == "measured_replay"):
        case = cases_by_key[spec["case"]]
        item = {"key": case["key"], "run": spec["id"], "constant_current": case["constant"],
                "current_A": round(case["current_A"], 6) if case["current_A"] else None,
                "current_sign_reversed": case["reversed_sign"],
                "temperature_C": ambient_c, "curve": curve(case["t"], case["capacity"], case["voltage"], sample(len(case["t"])))}
        if spec["id"] in solutions:
            t, capacity, voltage = solutions[spec["id"]]
            item["agreement"] = protocol.agreement(case, t, voltage, capacity)
        item["other_models"] = compared[spec["id"]]
        measured.append(item)

    beyond = max_measured is not None and any(rate > max_measured * 1.001 for rate in protocol.STANDARD_C_RATES)
    summary = {
        "generator": {"name": "battinfo-records/scripts/simulate-parameter-sets.py", "version": GENERATOR_VERSION},
        "parameter_set": {
            "iri": body["id"], "name": body.get("name"), "record": folder,
            "parameters_sha256": body["parameters_sha256"],
            "file": {"name": dist.get("name"), "role": dist.get("role"), "content_url": dist["content_url"],
                     "sha256": dist["checksum"]["value"], "conforms_to": dist.get("conforms_to")},
        },
        "engine": {"name": "PyBaMM", "version": pybamm.__version__, "model": model, "model_source": model_source,
                   "options": options, **(numerics or {}),
                   "thermal": "lumped" if thermal else "isothermal", "thermal_note": thermal_note},
        "cell": {"nominal_capacity_Ah": nominal, "lower_cutoff_V": lower, "upper_cutoff_V": upper,
                 "ambient_temperature_C": ambient_c, "initial_soc": initial_soc},
        "grid": {
            "c_rates": list(protocol.STANDARD_C_RATES),
            "max_measured_c_rate": round(max_measured, 4) if max_measured is not None else None,
            "c_rate_note": f"Rates above {max_measured:.3g}C are beyond the measured range." if beyond else "",
        },
        "measured_source": "the file's own Validation section" if measured else None,
        "measured": measured,
        "runs": runs,
    }
    (run_set_dir / "summary.json").write_bytes(dumps(summary))
    return {"iri": body["id"], "name": body.get("name"), "record": folder,
            "parameters_sha256": body["parameters_sha256"], "pybamm": pybamm.__version__,
            "generator": GENERATOR_VERSION, "summary": f"{run_set}/summary.json",
            "summary_sha256": sha256((run_set_dir / "summary.json").read_bytes())}


def carried_forward(simulated: list[dict], current: dict | None, records: list) -> list[dict]:
    """Run sets in the current index for records this run did not simulate (left out by --only, or
    failed), with the record's name and credit as they are now."""
    done = {entry["iri"] for entry in simulated}
    names = {body["id"]: (body.get("name"), credit) for _, body, _, credit in records}
    kept = []
    for entry in (current or {}).get("run_sets", []):
        if entry["iri"] in done:
            continue
        if entry["iri"] not in names:
            print(f"dropped from the index: {entry.get('name') or entry['iri']} (no runnable record)")
            continue
        name, credit = names[entry["iri"]]
        kept.append({**entry, "name": name, "credit": credit})
    return kept


def upload(out_root: Path, run_set_entries: list[dict], index_key: str, index: dict, records: list) -> None:
    """Copy new run-set files, then move latest.json to a new index if the run sets changed."""
    bucket = Bucket()
    written = skipped = 0
    for entry in run_set_entries:
        run_set_dir = out_root / Path(entry["summary"]).parent
        for path in sorted(p for p in run_set_dir.rglob("*") if p.is_file()):
            key = path.relative_to(out_root).as_posix()
            metadata = bucket.metadata(key)
            if metadata is None:
                bucket.put(key, path.read_bytes())
                written += 1
                continue
            skipped += 1
            stored = metadata.get("sha256")
            if key == entry["summary"] and stored and stored != entry["summary_sha256"]:
                # Run-set files are never overwritten, so the index describes the summary already there.
                print(f"  {key}: differs from this run's summary; the index keeps the stored one")
                entry["summary_sha256"] = stored
    print(f"run-set files: {written} written, {skipped} already there")

    current_key, current = bucket.current_index()
    run_sets = run_set_entries + carried_forward(run_set_entries, current, records)
    index = {**index, "run_sets": sorted(run_sets, key=lambda e: e["summary"]),
             # The benchmark job writes its own entry; a new run-set index keeps the latest one.
             "benchmark": (current or {}).get("benchmark")}

    def listing(ix: dict) -> list:
        return sorted((r["summary"], r["summary_sha256"], r.get("name"), r.get("credit"))
                      for r in ix.get("run_sets", []))

    if current and listing(current) == listing(index):
        print(f"unchanged: {PREFIX}/latest.json still points at {current_key}")
        return
    if current and current.get("run_sets") and not index["run_sets"]:
        raise SystemExit(f"refusing to replace {current_key} with an index of no run sets")
    bucket.publish_index(index_key, index)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--out", type=Path, required=True, help="local folder for the output tree")
    parser.add_argument("--only", help="glob on record folder names, e.g. 'schmitt*'")
    parser.add_argument("--cache-dir", type=Path, default=None, help="downloaded BPX files (default <out>/_cache)")
    parser.add_argument("--stamp", default=None,
                        help="index name, e.g. <date>-<workflow run id> (default <UTC date>-local)")
    parser.add_argument("--upload", action="store_true", help="also copy the tree to the bucket in R2_BUCKET")
    args = parser.parse_args()

    out_root = args.out.resolve()
    cache_dir = (args.cache_dir or out_root / "_cache").resolve()
    stamp = args.stamp or f"{datetime.now(timezone.utc):%Y-%m-%d}-local"
    if not re.fullmatch(r"[A-Za-z0-9._-]+", stamp):
        raise SystemExit(f"--stamp may only contain letters, digits, '.', '_' and '-': {stamp}")

    records = find_records(args.only)
    print(f"PyBaMM {pybamm.__version__}, {len(records)} file(s) to simulate")
    entries, failures = [], 0
    for folder, body, dist, credit in records:
        print(f"{folder}: {dist['name']} ({dist['role']})")
        try:
            raw = fetch(dist, cache_dir)
            # Name and credit go in the index, which every run rewrites; a run set's summary is written once.
            entries.append({**simulate_file(folder, body, dist, raw, out_root), "credit": credit})
        except Exception as exc:  # noqa: BLE001 - one bad file must not stop the others
            failures += 1
            print(f"  FAILED: {type(exc).__name__}: {exc}")

    index_key = f"{PREFIX}/indexes/{stamp}.json"
    index = {"generated": stamp, "generator_version": GENERATOR_VERSION,
             "run_sets": sorted(entries, key=lambda e: e["summary"]), "benchmark": None}
    (out_root / index_key).parent.mkdir(parents=True, exist_ok=True)
    (out_root / index_key).write_bytes(dumps(index))
    (out_root / PREFIX / "latest.json").write_bytes(
        dumps({"index": index_key, "index_sha256": sha256((out_root / index_key).read_bytes())}))
    print(f"wrote {len(entries)} run set(s) and {index_key} under {out_root}")

    if args.upload:
        upload(out_root, entries, index_key, index, find_records(None) if args.only else records)
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
