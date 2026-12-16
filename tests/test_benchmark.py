"""The simulator benchmark compares both codes from the first common time step, and an incomplete one never becomes current.

    uv run --no-project --with "pybamm[bpx]==26.10.1.1" --with pytest pytest tests
"""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import numpy as np
import pytest

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS))

import simulation_protocol as protocol  # noqa: E402

spec = importlib.util.spec_from_file_location("benchmark_simulators", SCRIPTS / "benchmark-simulators.py")
benchmark = importlib.util.module_from_spec(spec)
spec.loader.exec_module(benchmark)


def test_the_point_at_rest_does_not_count() -> None:
    t = np.linspace(0, 3600, 361)
    case = {"t": t, "voltage": np.full(361, 4.0), "capacity": t / 3600}
    loaded = np.full(361, 4.0)
    at_rest = loaded.copy()
    at_rest[0] = 4.2
    start = protocol.first_step_end({"current_A": 1.0, "c_rate": 1.0}, case)
    assert start == 12
    assert protocol.agreement(case, t, at_rest, t / 3600)["rmse_mV"] > 0
    assert protocol.agreement(case, t, at_rest, t / 3600, start)["rmse_mV"] == 0
    assert protocol.agreement(case, t, loaded, t / 3600, start)["compared_points"] == 359
    assert protocol.first_step_end({"current_A": None, "c_rate": None}, case) == 10


class FakeBucket:
    def __init__(self) -> None:
        self.files, self.index = {}, None

    def exists(self, key):
        return key in self.files

    def put(self, key, body):
        self.files[key] = body

    def current_index(self):
        return None, {"generated": "before", "run_sets": [1]}

    def publish_index(self, key, index):
        self.index = index


def body(battmo: str, pybamm: tuple[str, ...] = ("ran",)) -> bytes:
    return json.dumps({"versions": [{"status": s} for s in pybamm],
                       "simulators": {"battmo": {"name": "BattMo.jl", "versions": [{"status": battmo}]}}}).encode()


@pytest.mark.parametrize(
    ("content", "partial", "code", "moved"),
    [
        (body("ran"), False, 0, True),
        (body("ran", ("not_installed", "ran")), False, 0, True),
        (body("timed_out"), False, 1, False),
        (body("ran", ("errored", "not_installed")), False, 1, False),
        (body("timed_out"), True, 0, False),
    ],
)
def test_a_benchmark_without_a_simulators_result_is_kept_but_not_current(monkeypatch, content, partial, code, moved) -> None:
    bucket = FakeBucket()
    monkeypatch.setattr(benchmark, "Bucket", lambda: bucket)
    assert benchmark.publish("simulations/benchmark/x.json", content, partial) == code
    assert bucket.files == {"simulations/benchmark/x.json": content}
    assert (bucket.index is not None) == moved
    if moved:
        assert bucket.index["run_sets"] == [1]
        assert bucket.index["benchmark"]["key"] == "simulations/benchmark/x.json"


@pytest.mark.parametrize(("battmo", "code"), [("ran", 0), ("errored", 1)])
def test_the_upload_job_fails_with_it(monkeypatch, tmp_path, battmo, code) -> None:
    """As the workflow's second job calls it: --publish with the file the first job wrote."""
    bucket = FakeBucket()
    monkeypatch.setattr(benchmark, "Bucket", lambda: bucket)
    path = tmp_path / "2026-01-01-1.json"
    path.write_bytes(json.dumps({**json.loads(body(battmo)), "generated": "2026-01-01-1", "benchmark_version": benchmark.BENCHMARK_VERSION}).encode())
    monkeypatch.setattr(sys, "argv", ["benchmark-simulators.py", "--publish", str(path)])
    assert benchmark.main() == code
    assert list(bucket.files) == ["simulations/benchmark/2026-01-01-1.json"]
