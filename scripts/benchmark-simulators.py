#!/usr/bin/env python3
"""Benchmark simulators on the standard simulation protocol: PyBaMM releases and BattMo.jl.

For the latest patch of each PyBaMM release line published in the last ``--months`` months, plus
the version the record runs are pinned to, this installs the release in a fresh environment with
uv and runs ``benchmark_runner.py`` on every parameter file the record runs use: the same
standard discharges, and the same replays of the measured data each file carries. BattMo.jl, at
the commit ``--battmo-rev`` names, is installed into a fresh Julia project and runs the same cases
through ``benchmark_battmo.py``. Every simulator uses the same discretization (mesh and time step;
see simulation_protocol.py), and all run back to back on the same machine, so their timings
compare; a version that cannot read a file, fails to solve a case, or does not install is recorded
as such.

Output: ``simulations/benchmark/<stamp>.json`` under ``--out``, PyBaMM under ``versions`` and other
simulators under ``simulators``. With ``--upload`` it is written to the bucket named by R2_BUCKET
(never overwritten), and a new index (the current run sets plus this benchmark) becomes
``simulations/latest.json``, except with ``--only``, whose benchmark covers only some files.
``--publish`` uploads a file an earlier run wrote, so the job that runs simulators needs no key.

    uv run --no-project --with boto3 --with numpy python scripts/benchmark-simulators.py --out ../bench-out
    uv run --no-project --with boto3 --with numpy python scripts/benchmark-simulators.py --publish <file>
"""
from __future__ import annotations

import argparse
import json
import os
import platform
import re
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.request import Request, urlopen

sys.path.insert(0, str(Path(__file__).resolve().parent))

import simulation_protocol as protocol  # noqa: E402
from simulation_files import PREFIX, USER_AGENT, Bucket, dumps, fetch, find_records, sha256  # noqa: E402

BENCHMARK_VERSION = 3  # 2: agreement on dense times, not on the solver's own steps;
# 3: one discretization for every simulator, BattMo.jl under "simulators"
RUNNER = Path(__file__).resolve().parent / "benchmark_runner.py"
BATTMO_RUNNER = Path(__file__).resolve().parent / "benchmark_battmo.py"
DEFAULT_PINNED = os.environ.get("PYBAMM_VERSION", "26.10.1.1")
BATTMO_REPOSITORY = "BattMoTeam/BattMo.jl"
DEFAULT_BATTMO_REV = os.environ.get("BATTMO_REV", "")
STAMP = re.compile(r"[A-Za-z0-9._-]+")


def release_lines(months: int, pinned: str) -> list[dict]:
    """The latest patch of each release line (year.month) uploaded within ``months``, plus the pin."""
    with urlopen(Request("https://pypi.org/pypi/pybamm/json", headers={"User-Agent": USER_AGENT}), timeout=60) as r:
        releases = json.loads(r.read())["releases"]
    since = datetime.now(timezone.utc) - timedelta(days=round(months * 30.44))
    latest: dict[tuple[int, int], tuple[tuple[int, ...], str, str]] = {}
    for version, files in releases.items():
        if not files or all(f.get("yanked") for f in files) or not re.fullmatch(r"\d+(\.\d+)+", version):
            continue
        uploaded = min(f["upload_time_iso_8601"] for f in files)
        if datetime.fromisoformat(uploaded.replace("Z", "+00:00")) < since and version != pinned:
            continue
        parts = tuple(int(p) for p in version.split("."))
        line = parts[:2]
        if line not in latest or parts > latest[line][0]:
            latest[line] = (parts, version, uploaded[:10])
    chosen = {version: released for _, version, released in latest.values()}
    if pinned in releases and pinned not in chosen:
        chosen[pinned] = min(f["upload_time_iso_8601"] for f in releases[pinned])[:10]
    return [{"version": v, "released": chosen[v]}
            for v in sorted(chosen, key=lambda v: tuple(int(p) for p in v.split(".")))]


def cpu_model() -> str:
    try:
        for line in Path("/proc/cpuinfo").read_text().splitlines():
            if line.startswith("model name"):
                return line.split(":", 1)[1].strip()
    except OSError:
        pass
    return platform.processor() or platform.machine()


def run_release(version: str, python: str, files_json: Path, work: Path, isothermal_reference: bool = False) -> dict:
    out = work / f"result-{version}.json"
    command = ["uv", "run", "--no-project", "--python", python, "--with", f"pybamm[bpx]=={version}",
               "python", str(RUNNER), "--files", str(files_json), "--out", str(out)]
    if isothermal_reference:
        command.append("--isothermal-reference")
    print(f"== PyBaMM {version}", flush=True)
    try:
        proc = subprocess.run(command, capture_output=True, text=True, timeout=3600)
    except subprocess.TimeoutExpired:
        return {"status": "timed_out", "error": "no result within an hour"}
    print("\n".join(line for line in proc.stdout.splitlines() if not line.startswith(" ")), flush=True)
    if proc.returncode != 0 or not out.exists():
        tail = [line for line in proc.stderr.splitlines() if line.strip()][-3:]
        return {"status": "not_installed" if not out.exists() else "errored", "error": " | ".join(tail)[:600]}
    return {"status": "ran", **json.loads(out.read_text(encoding="utf-8"))}


def battmo_commit(rev: str) -> tuple[str, str | None]:
    """The full commit hash and its date for a BattMo.jl revision; the revision itself when GitHub
    doesn't answer."""
    url = f"https://api.github.com/repos/{BATTMO_REPOSITORY}/commits/{rev}"
    try:
        with urlopen(Request(url, headers={"User-Agent": USER_AGENT}), timeout=60) as r:
            data = json.loads(r.read())
        return data["sha"], data["commit"]["committer"]["date"][:10]
    except (OSError, ValueError, KeyError):
        return rev, None


def run_battmo(rev: str, label: str, julia: str, python: str, files_json: Path, work: Path) -> dict:
    """BattMo.jl at ``rev``, installed into a fresh Julia project, on every file."""
    commit, released = battmo_commit(rev)
    entry = {"version": label, "commit": commit, "released": released}
    project = work / "battmo-env"
    project.mkdir(parents=True, exist_ok=True)
    install = f'using Pkg; Pkg.add(url="https://github.com/{BATTMO_REPOSITORY}", rev="{commit}"); Pkg.precompile()'
    print(f"== BattMo.jl {label} ({commit[:9]})", flush=True)
    started = time.perf_counter()
    try:
        proc = subprocess.run([julia, "--startup-file=no", f"--project={project}", "-e", install],
                              capture_output=True, text=True, timeout=3600)
    except subprocess.TimeoutExpired:
        return {**entry, "status": "timed_out", "error": "not installed within an hour"}
    if proc.returncode != 0:
        tail = [line for line in proc.stderr.splitlines() if line.strip()][-3:]
        return {**entry, "status": "not_installed", "error": " | ".join(tail)[:600]}
    entry["install_s"] = round(time.perf_counter() - started, 1)
    out = work / "result-battmo.json"
    command = ["uv", "run", "--no-project", "--python", python, "--with", "numpy", "python", str(BATTMO_RUNNER),
               "--files", str(files_json), "--project", str(project), "--julia", julia, "--out", str(out)]
    try:
        proc = subprocess.run(command, capture_output=True, text=True, timeout=3 * 3600)
    except subprocess.TimeoutExpired:
        return {**entry, "status": "timed_out", "error": "no result within three hours"}
    print("\n".join(line for line in proc.stdout.splitlines() if not line.startswith(" ")), flush=True)
    if proc.returncode != 0 or not out.exists():
        tail = [line for line in proc.stderr.splitlines() if line.strip()][-3:]
        return {**entry, "status": "errored", "error": " | ".join(tail)[:600]}
    return {**entry, "status": "ran", **json.loads(out.read_text(encoding="utf-8"))}


def without_result(benchmark: dict) -> list[str]:
    """The simulators of a benchmark of which no version ran."""
    rows = {"PyBaMM": benchmark["versions"], **{s["name"]: s["versions"] for s in benchmark["simulators"].values()}}
    return [name for name, versions in rows.items() if versions and not any(v["status"] == "ran" for v in versions)]


def publish(key: str, body: bytes, partial: bool) -> int:
    """Write the benchmark to the bucket and make it current, unless it covers only some files or a simulator gave
    no result. The exit code is 1 in the second case."""
    bucket = Bucket()
    if bucket.exists(key):
        raise SystemExit(f"{key} already exists; use another --stamp")
    bucket.put(key, body)
    if partial:
        print(f"{PREFIX}/latest.json not moved: --only selects some records")
        return 0
    if lost := without_result(json.loads(body)):
        print(f"{PREFIX}/latest.json not moved: no result from {', '.join(lost)}")
        return 1
    _, current = bucket.current_index()
    stamp = key.rsplit("/", 1)[-1].removesuffix(".json")
    index = {**(current or {"generated": stamp, "run_sets": []}),
             "benchmark": {"key": key, "sha256": sha256(body), "generated": stamp}}
    bucket.publish_index(f"{PREFIX}/indexes/{stamp}-benchmark.json", index)
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--out", type=Path, help="local folder for the output")
    parser.add_argument("--cache-dir", type=Path, default=None, help="downloaded BPX files (default <out>/_cache)")
    parser.add_argument("--only", help="glob on record folder names, e.g. 'schmitt*'")
    parser.add_argument("--stamp", default=None, help="file name, e.g. <date>-<workflow run id>")
    parser.add_argument("--pinned", default=DEFAULT_PINNED, help="the PyBaMM version the record runs use")
    parser.add_argument("--months", type=int, default=12)
    parser.add_argument("--versions", help="comma-separated releases instead of the release lines")
    parser.add_argument("--python", default="3.12")
    parser.add_argument("--simulators", default="pybamm,battmo", help="comma-separated: pybamm, battmo")
    parser.add_argument("--battmo-rev", default=DEFAULT_BATTMO_REV, help="BattMo.jl commit (default $BATTMO_REV)")
    parser.add_argument("--battmo-label", default="main", help="the BattMo.jl row's name")
    parser.add_argument("--julia", default="julia")
    parser.add_argument("--upload", action="store_true")
    parser.add_argument("--publish", type=Path, help="upload this benchmark file from an earlier run; run nothing")
    args = parser.parse_args()

    if args.publish:
        body = args.publish.read_bytes()
        benchmark = json.loads(body)
        stamp = benchmark.get("generated", "")
        if not STAMP.fullmatch(stamp) or args.publish.name != f"{stamp}.json":
            raise SystemExit(f"{args.publish} is not a benchmark file named after its stamp")
        return publish(f"{PREFIX}/benchmark/{stamp}.json", body, bool(benchmark.get("only")))

    if not args.out:
        parser.error("--out is needed unless --publish is given")
    out_root = args.out.resolve()
    work = out_root / "_benchmark"
    work.mkdir(parents=True, exist_ok=True)
    cache_dir = (args.cache_dir or out_root / "_cache").resolve()
    stamp = args.stamp or f"{datetime.now(timezone.utc):%Y-%m-%d}-local"
    if not STAMP.fullmatch(stamp):
        raise SystemExit(f"--stamp may only contain letters, digits, '.', '_' and '-': {stamp}")

    files, listed = [], []
    for folder, body, dist, credit in find_records(args.only):
        raw = fetch(dist, cache_dir)
        path = work / f"{dist['checksum']['value']}.json"
        path.write_bytes(raw)
        files.append({"iri": body["id"], "path": str(path)})
        listed.append({"iri": body["id"], "name": body.get("name"), "credit": credit, "record": folder,
                       "parameters_sha256": body["parameters_sha256"], "file_sha256": dist["checksum"]["value"]})
    files_json = work / "files.json"
    files_json.write_text(json.dumps(files), encoding="utf-8")

    simulators = {name.strip() for name in args.simulators.split(",") if name.strip()}
    results = []
    if "pybamm" in simulators:
        if args.versions:
            versions = [{"version": v.strip(), "released": None} for v in args.versions.split(",") if v.strip()]
        else:
            versions = release_lines(args.months, args.pinned)
        print(f"{len(files)} file(s), PyBaMM releases: {', '.join(v['version'] for v in versions)}", flush=True)
        # The pinned release is BattMo.jl's reference, so it also runs thermal files isothermal
        results = [{**release, **run_release(release["version"], args.python, files_json, work,
                                             "battmo" in simulators and release["version"] == args.pinned)}
                   for release in versions]
    others = {}
    if "battmo" in simulators:
        if not args.battmo_rev:
            raise SystemExit("BattMo.jl needs --battmo-rev or BATTMO_REV")
        battmo = run_battmo(args.battmo_rev, args.battmo_label, args.julia, args.python, files_json, work)
        others["battmo"] = {"name": "BattMo.jl", "source": f"https://github.com/{BATTMO_REPOSITORY}",
                            "pinned": args.battmo_label, "versions": [battmo]}
    benchmark = {
        "generated": stamp, "benchmark_version": BENCHMARK_VERSION, "pinned": args.pinned,
        "protocol": "scripts/simulation_protocol.py: standard discharges plus replays of each file's measured data",
        "discretization": {
            "mesh_points": protocol.MESH_POINTS, "steps_per_discharge": protocol.STEPS_PER_DISCHARGE,
            "scheme": "backward Euler", "rtol": protocol.SOLVER_RTOL, "atol": protocol.SOLVER_ATOL,
        },
        "runner": {"os": platform.platform(), "cpu": cpu_model(), "cpus": os.cpu_count(), "python": args.python},
        **({"only": args.only} if args.only else {}),
        "files": listed, "versions": results, "simulators": others,
    }
    key = f"{PREFIX}/benchmark/{stamp}.json"
    body = dumps(benchmark)
    (out_root / key).parent.mkdir(parents=True, exist_ok=True)
    (out_root / key).write_bytes(body)
    print(f"wrote {key} under {out_root}", flush=True)

    if args.upload:
        return publish(key, body, bool(args.only))
    return 0


if __name__ == "__main__":
    sys.exit(main())
