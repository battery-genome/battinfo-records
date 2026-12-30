#!/usr/bin/env python3
"""Ingest a BPX parameter file as one published, runnable parameter-set record.

One BPX file becomes ONE parameter-set record: every value in the file as a
claim, grouped by part (cell, each electrode's material and build, separator,
electrolyte, initial state), the User-defined block verbatim, and the file
itself under ``distributions``:

- ``source``: the bytes exactly as their authors published them;
- ``runnable``: a declared conversion, made only when the official parser
  rejects the source (for example a v0.x layout declared as BPX 1.0);
- ``mirror``: the same bytes held elsewhere (the source repository at a pinned
  commit), with the same checksum.

The record is addressed by the file's parameters (IDENTIFIER_POLICY 6.3), so
its IRI always resolves to the same values.

Which cell the file describes is stated per source, never guessed:

- ``existing``: a cell spec already in the genome; the record links to it and
  nothing else is created;
- ``new``: a real cell not yet in the genome; the script searches the registry
  and this corpus for the maker and model first and stops on a match, then
  writes an identity-only cell spec (name, maker, model, format, chemistry; the
  BPX numbers stay on the parameter set) and, if missing, the maker's
  organization record;
- ``virtual``: no cell record.

Checks recorded on each file: the official ``bpx`` parser's verdict, and a
PyBaMM smoke run (1C discharge to the lower cut-off, the model the header
names, particle phases set from the file) when ``--sim-python`` points at an
interpreter with pybamm and bpx.

The files are NOT committed here: they are written to ``--out-dir`` for upload
to the registry's artifact store, and the record carries their sha256.

Requires BattINFO with ``to_parameter_set`` (BIG-MAP/BattINFO#421). Run from
the repo root with that checkout's environment:

    ../BattINFO/.venv/Scripts/python scripts/ingest-bpx-file.py schmitt2026-hydra \\
        --artifacts-base-url https://<public artifacts base> \\
        --sim-python C:/t/bpxsim/Scripts/python.exe --out-dir ../bpx-artifacts

Licences are set here, as conditions of the source, and so is the grant where
the source names one. The contributor and the default grant are stamped at publish.
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from datetime import date
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import urlopen

REPO = Path(__file__).resolve().parent.parent
PARAMETER_SET_DIR = REPO / "records" / "parameter-set"
CELL_SPEC_DIR = REPO / "records" / "cell-spec"
ORGANIZATION_DIR = REPO / "records" / "organization"

# One entry per published BPX file. The URL pins a commit, so the bytes the
# record describes can always be fetched again from the source as well.
SOURCES: dict[str, dict] = {
    "schmitt2026-hydra": {
        "url": (
            "https://raw.githubusercontent.com/BattMoTeam/schmitt-2026-lnmo-graphite-hydra-publication/"
            "51092701d66b8dcaa88febaa132ff877f7ebc6db/parameters/"
            "IMP5-70-120-H0B_graphite-lnmo_schmitt-2026_validation.bpx.json"
        ),
        "license": "cc-by-4.0",
        "attribution": (
            "Parameters from Schmitt et al. 2026, 'Comprehensive parameter set and electrochemical data "
            "for a 1 Ah graphite/LNMO battery cell for physical modelling as a blueprint for data reporting "
            "in battery research', Scientific Data, https://doi.org/10.1038/s41597-026-08762-3 "
            "(preprint arXiv:2601.10507), released by the authors under CC-BY-4.0. The file is the BPX export in "
            "BattMoTeam/schmitt-2026-lnmo-graphite-hydra-publication at commit 5109270; that "
            "repository's GPL-3.0-or-later licence covers its code."
        ),
        "citation": "https://doi.org/10.1038/s41597-026-08762-3",
        "citation_doi": "10.1038/s41597-026-08762-3",
        "funding": {
            "type": "Grant",
            "identifier": "875527",
            "id": "https://cordis.europa.eu/project/id/875527",
            "name": "Hybrid power-energy electrodes for next generation lithium-ion batteries",
            "acronym": "HYDRA",
            "funder": {"type": "Organization", "name": "European Commission"},
            "program": "H2020",
        },
        "label": ("LNMO", "pouch", ""),
        "credit": "Schmitt et al. 2026",
        "notes": [
            "Calibrated against the HYDRA0 measurements published at https://doi.org/10.5281/zenodo.18256663 "
            "(CC-BY-4.0). The file's Validation section holds five discharge-rate curves from that campaign.",
        ],
        "materials": {"negative": "graphite", "positive": "lnmo"},
        # Published under spec/ on 2026-10-11, before parameter sets moved to dataset/.
        "supersedes": "https://w3id.org/battinfo/spec/szxp-xwnx-vhyf-rvm0",
        "software_requirements": None,
        # The cell was described from this source on 2026-10-11 (records/cell-spec/cea--imp5-70-120-h0b--2026).
        "cell": {"case": "existing", "cell_spec_id": "https://w3id.org/battinfo/spec/3xf1-1f61-6nsc-6qtp"},
    },
}

# PyBaMM run in a separate interpreter. Particle phases come from the file:
# a BPX 1.x electrode with a Particle block of N phases needs N phases in the
# model, or PyBaMM asks for parameters the file does not have.
SMOKE_RUN = r"""
import json, sys, time
import pybamm
doc = json.load(open(sys.argv[1], encoding="utf-8"))
# A top-level Metadata or @context is not a model parameter, and bpx 1.1 refuses both.
doc = {key: value for key, value in doc.items() if key not in ("Metadata", "@context")}
model_name = sys.argv[2]
params = doc.get("Parameterisation", {})
phases = tuple(
    str(len(params.get(block, {}).get("Particle") or {}) or 1)
    for block in ("Negative electrode", "Positive electrode")
)
options = {"particle phases": phases} if phases != ("1", "1") else {}
pv = pybamm.ParameterValues.create_from_bpx_obj(doc)
low = pv["Lower voltage cut-off [V]"]
model = {"DFN": pybamm.lithium_ion.DFN, "SPMe": pybamm.lithium_ion.SPMe, "SPM": pybamm.lithium_ion.SPM}[model_name](options)
start = time.time()
sim = pybamm.Simulation(model, parameter_values=pv, experiment=pybamm.Experiment([f"Discharge at 1C until {low} V"]))
sol = sim.solve()
print(json.dumps({
    "pybamm": pybamm.__version__,
    "seconds": round(time.time() - start, 2),
    "capacity_ah": float(sol["Discharge capacity [A.h]"].entries[-1]),
    "lower_cutoff_v": float(low),
    "options": options,
}))
"""

# The examples distributed with the BPX standard, at a pinned commit. None describes a real cell. The two
# full parameterisations are About:Energy's (December 2022); the test cases are built from the pouch cell's.
_BPX_EXAMPLES = "https://raw.githubusercontent.com/FaradayInstitution/BPX/9b73d69fb758b9422e463478989bd3d3e0807024/examples/"
_BPX_ATTRIBUTION = (
    "Parameterisation by About:Energy Limited (December 2022), distributed as an example with the BPX standard "
    "(FaradayInstitution/BPX, MIT licence) at commit 9b73d69."
)
_BPX_TEST_CASE_ATTRIBUTION = (
    "A test case in the BPX standard's examples (FaradayInstitution/BPX, MIT licence, commit 9b73d69), built from "
    "About:Energy Limited's NMC111 pouch cell parameterisation (December 2022)."
)
for _key, _file, _label, _attribution, _materials, _notes in (
    ("bpx-example-nmc-pouch", "nmc_pouch_cell_BPX.json", ("NMC111", "pouch", ""), _BPX_ATTRIBUTION,
     {"negative": "graphite", "positive": "nmc111"}, []),
    ("bpx-example-nmc-pouch-spm", "nmc_pouch_cell_BPX_SPM.json", ("NMC111", "pouch", "SPM"), _BPX_TEST_CASE_ATTRIBUTION,
     {"negative": "graphite", "positive": "nmc111"},
     ["PyBaMM 26.10 cannot read SPM parameter files (its BPX importer needs an electrolyte section), "
      "so its smoke run fails."]),
    # The positive electrode is a blend: BattINFO cannot name its materials yet.
    ("bpx-example-nmc-pouch-blended", "nmc_pouch_cell_BPX_blended_electrode.json", ("NMC111", "pouch", "blended"),
     _BPX_TEST_CASE_ATTRIBUTION, {"negative": "graphite"}, []),
    ("bpx-example-nmc-pouch-hysteresis", "nmc_pouch_cell_BPX_user-defined_hysteresis.json",
     ("NMC111", "pouch", "hysteresis"), _BPX_TEST_CASE_ATTRIBUTION,
     {"negative": "silicon_graphite", "positive": "nmc111"}, []),
    ("bpx-example-lfp-18650", "lfp_18650_cell_BPX.json", ("LFP", "18650", ""), _BPX_ATTRIBUTION,
     {"negative": "graphite", "positive": "lfp"}, []),
):
    SOURCES[_key] = {
        "url": _BPX_EXAMPLES + _file,
        "label": _label,
        "credit": "About:Energy 2022",
        "license": "mit",
        "attribution": _attribution,
        "citation": "https://github.com/FaradayInstitution/BPX",
        "notes": _notes,
        "materials": _materials,
        "software_requirements": None,
        "cell": {"case": "virtual"},
    }

# PyBaMM's parameter sets that already have records in the registry, exported to BPX by
# scripts/export-pybamm-bpx.py (files and their checks in --exports-dir). Ai2020 and Chen2020_composite
# are not listed. BPX has no thermodynamic factor, and without it the Ai2020 file differs from PyBaMM's
# set by up to 57 mV; Chen2020_composite's negative electrode is blended, which BattINFO does not import yet.
_PYBAMM_PARAMETERS = (
    "https://github.com/pybamm-team/PyBaMM/blob/pybamm-v26.10.1.1/packages/pybamm/src/pybamm/input/parameters/lithium_ion/"
)
for _key, _name, _doi, _label, _credit, _materials, _cell, _notes in (
    ("pybamm-chen2020", "Chen2020", "10.1149/1945-7111/ab9050", ("NMC811", "21700", ""), "Chen et al. 2020",
     {"negative": "silicon_graphite", "positive": "nmc811"},
     {"case": "existing", "cell_spec_id": "https://w3id.org/battinfo/spec/2c16-qpzn-d6xc-3shs"}, []),  # LG INR21700 M50
    ("pybamm-mohtat2020", "Mohtat2020", "10.1149/1945-7111/aba5d1", ("NMC532", "pouch", ""), "Mohtat et al. 2020",
     {"negative": "graphite", "positive": "nmc532"}, {"case": "virtual"}, []),  # pouch cells made for the study
    # No specific cell named, so no format; graphite OCP and j0 from Chen2020.
    ("pybamm-prada2013", "Prada2013", "10.1149/2.053304jes", ("LFP", "", ""), "Prada et al. 2013",
     {"negative": "graphite", "positive": "lfp"}, {"case": "virtual"}, []),
):
    SOURCES[_key] = {
        "label": _label,
        "credit": _credit,
        "file": f"{_name.lower()}--pybamm.bpx.json",
        "check": f"{_name.lower()}--pybamm.check.json",
        "source_url": f"{_PYBAMM_PARAMETERS}{_name}.py",
        "source_description": f"Exported from PyBaMM's {_name} parameter set by scripts/export-pybamm-bpx.py.",
        "license": "bsd-3-clause",
        "attribution": (
            f"Parameter values from https://doi.org/{_doi} as implemented in PyBaMM's {_name} parameter set "
            "(PyBaMM 26.10.1.1, BSD-3-Clause), exported to BPX by battinfo-records."
        ),
        "citation": f"https://doi.org/{_doi}",
        "citation_doi": _doi,
        "notes": _notes,
        "materials": _materials,
        "software_requirements": None,
        "cell": _cell,
    }

# HYDRA's parameters with the Flores OCP claims in place of HYDRA's OCPs, made by scripts/derive-hydra-flores-bpx.py
# (the file in --exports-dir). The Flores LNMO is another powder than HYDRA's, so the cell is virtual. Each OCP in
# the file is one published claim, named in ocp_claims by the batch that holds it.
SOURCES["hydra-flores2026-ocp"] = {
    "label": ("LNMO", "pouch", "Flores OCP"),
    "credit": "Schmitt et al. 2026 and Flores et al. 2026",
    "file": "hydra-graphite-lnmo_flores-2026-ocp.bpx.json",
    "source_description": (
        "Made by scripts/derive-hydra-flores-bpx.py from HYDRA's runnable file: both OCP tables replaced by Flores "
        "claims, the open-circuit voltages at 0% and 100% SOC recomputed for them, the upper cut-off set to the "
        "100% SOC value, the Validation section removed."
    ),
    "license": "cc-by-4.0",
    "attribution": (
        "Parameters from Schmitt et al. 2026, 'Comprehensive parameter and electrochemical dataset for a 1 Ah "
        "graphite/LNMO battery cell for physical modelling' (arXiv:2601.10507), released by the authors under "
        "CC-BY-4.0, as in their BPX file (https://w3id.org/battinfo/dataset/7jnc-cjtw-5h3a-5t52). Both electrode "
        "OCPs are from the half-cell p-OCV data of Flores et al. 2026 (https://doi.org/10.5281/zenodo.20086298, "
        "CC-BY-4.0). Changes: the OCP tables were replaced, the User-defined open-circuit voltages at 0% and 100% "
        "SOC were recomputed for them at HYDRA's stoichiometry windows, the upper voltage cut-off was set to the "
        "100% SOC value, and the Validation section was removed."
    ),
    "citation": "https://arxiv.org/abs/2601.10507",
    "notes": [
        "A virtual cell: the Flores LNMO is another powder than HYDRA's, and no cell with these OCPs was measured.",
        "The upper voltage cut-off is 4.642 V, the file's open-circuit voltage at 100% SOC, so that charging does "
        "not go past the stated full state; HYDRA's 4.9 V lies beyond the Flores LNMO curve, which ends at 4.8 V "
        "vs Li/Li+.",
        "The x of both OCP tables is the lithium fraction normalised to the measured capacity window of the "
        "half-cells, not absolute stoichiometry, and the file uses it as stoichiometry.",
    ],
    "materials": {"negative": "graphite", "positive": "lnmo"},
    "software_requirements": None,
    "cell": {"case": "virtual"},
    "based_on": ["https://w3id.org/battinfo/dataset/7jnc-cjtw-5h3a-5t52",
                 "graphite--flores2026-gr-aq-1--p-ocv", "lnmo--flores2026-lnmo-aq-2--p-ocv"],
    "ocp_claims": {"negative_material": "graphite--flores2026-gr-aq-1--p-ocv",
                   "positive_material": "lnmo--flores2026-lnmo-aq-2--p-ocv"},
}

# One rule for every name: BPX, the positive electrode material, the cell format (when the source states
# one) and, where needed, what sets the file apart from others with the same three. Who made the values
# is the record's credit (provenance source_name), shown beside the name rather than in it.
for _source in SOURCES.values():
    _source["name"] = " ".join(["BPX", *(part for part in _source["label"] if part)])
if len({_source["name"] for _source in SOURCES.values()}) != len(SOURCES):
    raise SystemExit("two sources would share a name: give one a variation")


def export_check_notes(check_path: Path) -> list[str]:
    """The export check, as one short note: the largest difference from PyBaMM's native set."""
    report = json.loads(check_path.read_text(encoding="utf-8"))
    runs = [r for r in report["check"] if "error" not in r]
    if not runs:
        return ["PyBaMM's native set and this file could not be compared."]
    rms = max(r["voltage_rms_difference_mV"] for r in runs)
    capacity = max(abs(r["capacity_difference_percent"]) for r in runs)
    rates = [r["c_rate"] for r in runs if "temperature_K" not in r]
    where = [f"from {min(rates):g}C to {max(rates):g}C" if len(rates) > 1 else f"at {rates[0]:g}C"] if rates else []
    if any("temperature_K" in r for r in runs):
        where.append("at 1C 20 K warmer")
    notes = [f"Matches PyBaMM {report['pybamm']}'s native set within {rms:g} mV RMS and {capacity:g}% capacity "
             f"({report.get('model', 'DFN')} discharges {', and '.join(where)})."]
    return notes + list(report.get("notes", []))


def fetch(url: str) -> bytes:
    with urlopen(url, timeout=120) as response:
        return response.read()


def smoke_check(sim_python: str, path: Path, model: str) -> dict:
    """Run a 1C discharge in PyBaMM in a separate interpreter and report it as a check."""
    today = date.today().isoformat()
    proc = subprocess.run(
        [sim_python, "-c", SMOKE_RUN, str(path), model],
        capture_output=True, text=True, timeout=1800,
    )
    if proc.returncode != 0:
        lines = [line for line in proc.stderr.strip().splitlines() if line.strip()]
        return {
            "check": "simulation_smoke",
            "tool": "pybamm",
            "passed": False,
            "detail": f"{model}, 1C discharge to the lower cut-off failed: {lines[-1] if lines else 'no output'}"[:600],
            "checked_at": today,
        }
    result = json.loads(proc.stdout.strip().splitlines()[-1])
    options = f" with {result['options']}" if result["options"] else ""
    return {
        "check": "simulation_smoke",
        "tool": f"pybamm {result['pybamm']}",
        "passed": True,
        "detail": (
            f"{model}{options}, 1C discharge to {result['lower_cutoff_v']:g} V solved in {result['seconds']:g} s; "
            f"{result['capacity_ah']:.3f} Ah delivered."
        ),
        "checked_at": today,
    }


def battinfo_label(battinfo) -> str:
    """'battinfo <version>', plus the commit when it runs from a git checkout."""
    label = f"battinfo {battinfo.__version__}"
    try:
        sha = subprocess.run(
            ["git", "-C", str(Path(battinfo.__file__).parent), "rev-parse", "--short", "HEAD"],
            capture_output=True, text=True, timeout=30, check=True,
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return label
    return f"{label} (BIG-MAP/BattINFO@{sha})" if sha else label


def _norm(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", text.lower())


def find_existing_cell(registry_url: str, manufacturer: str, model: str) -> list[str]:
    """Cell specs that already describe this maker and model: registry first, then this corpus."""
    hits: list[str] = []
    query = urlencode({"resource_type": "cell_spec", "q": model, "limit": 50})
    try:
        with urlopen(f"{registry_url.rstrip('/')}/resources?{query}", timeout=60) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except (OSError, ValueError) as exc:
        raise SystemExit(f"duplicate search failed ({exc}); rerun when the registry answers, never skip it") from exc
    items = payload if isinstance(payload, list) else payload.get("items", [])
    for item in items:
        title = _norm(str(item.get("title") or ""))
        if _norm(model) in title:
            hits.append(f"{item.get('canonical_iri')} ({item.get('title')})")
    for path in CELL_SPEC_DIR.glob("*/record.json"):
        body = json.loads(path.read_text(encoding="utf-8")).get("cell_spec", {})
        maker = body.get("manufacturer") or {}
        maker_name = maker.get("name", "") if isinstance(maker, dict) else str(maker)
        if _norm(str(body.get("model", ""))) == _norm(model) and _norm(maker_name) == _norm(manufacturer):
            hits.append(f"{body.get('id')} ({path.parent.name})")
    return hits


def parameter_set_iri(ref: str) -> str:
    """An IRI as given, or the IRI of the record in records/parameter-set/<ref>."""
    if ref.startswith("https://"):
        return ref
    return json.loads((PARAMETER_SET_DIR / ref / "record.json").read_text(encoding="utf-8"))["parameter_set"]["id"]


def link_ocp_claims(body: dict, ocp_claims: dict[str, str]) -> None:
    """Tie each named part's OCP to the one published claim it is: same curve, that claim's class, is_based_on."""
    for part_name, slug in ocp_claims.items():
        batch = json.loads((PARAMETER_SET_DIR / slug / "record.json").read_text(encoding="utf-8"))["parameter_set"]
        part = next(p for p in body["parts"] if p["part"] == part_name)
        ocps = [c for c in part["claims"] if c["parameter"] == "ocp" and "curve" in c]
        if len(ocps) != 1:
            raise SystemExit(f"{part_name}: expected one tabulated OCP, found {len(ocps)}")
        claim = ocps[0]
        same = [c for c in batch["claims"] if c["parameter"] == "ocp" and "curve" in c
                and c["curve"]["x"] == claim["curve"]["x"] and c["curve"]["y"] == claim["curve"]["y"]]
        if len(same) != 1:
            raise SystemExit(f"{part_name}: the file's OCP is not exactly one claim of {batch['id']} ({slug})")
        claim["provenance_class"] = same[0]["provenance_class"]
        claim["method"] = f"The {same[0]['curve'].get('branch', 'only')}-branch OCP claim of {batch['id']}, unchanged."
        claim["is_based_on"] = [batch["id"]]


def write_record(path: Path, record: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(record, indent=2, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n")


def saved_base(path: Path, uid: str, supersedes: str | None) -> str | None:
    """The base of the record already saved at path for this file, so it keeps its IRI in either form.

    None when nothing is saved there, or when the saved record is another file's and the source says this one
    supersedes it: the record is new and mints under BattINFO's default base, /id/1001/ (IDENTIFIER_POLICY 5.6).
    Any other record at path stops the run rather than being overwritten.
    """
    if not path.exists():
        return None
    saved = json.loads(path.read_text(encoding="utf-8")).get("parameter_set", {}).get("id", "")
    match = re.fullmatch(rf"(https://w3id\.org/battinfo/(?:id/\d{{4,}}/)?)dataset/{re.escape(uid)}", saved)
    if match:
        return match.group(1)
    saved_uid = saved.rstrip("/").rsplit("/", 1)[-1]
    if supersedes and saved_uid and supersedes.rstrip("/").rsplit("/", 1)[-1] == saved_uid:
        return None
    raise SystemExit(
        f"{path.relative_to(REPO)} holds {saved or 'a record with no id'}, another file's record, and this file "
        f"mints dataset/{uid}. Name it in the source's supersedes if this file replaces it, or remove the record "
        "file if it was never published."
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("source", choices=sorted(SOURCES))
    parser.add_argument("--artifacts-base-url", required=True,
                        help="public base URL of the registry artifact store (STORAGE_ARTIFACTS_BASE_URL)")
    parser.add_argument("--artifact-version", default="v1")
    parser.add_argument("--exports-dir", type=Path, default=REPO.parent / "bpx-exports",
                        help="files made by export-pybamm-bpx.py, for sources that are local files")
    parser.add_argument("--out-dir", type=Path, default=REPO.parent / "bpx-artifacts",
                        help="where the files to upload are written (outside the repo)")
    parser.add_argument("--sim-python", default=None,
                        help="python with pybamm and bpx installed, for the smoke run")
    parser.add_argument("--registry-url", default="https://battinfo-registry.onrender.com",
                        help="registry searched for an existing description of a 'new' cell")
    parser.add_argument("--dry-run", action="store_true", help="build and validate; write no records")
    args = parser.parse_args()

    import battinfo
    from battinfo.api import create_organization, save_cell_spec
    from battinfo.interop import bpx_file_distribution, check_bpx, from_bpx_parameters, upgrade_bpx
    from battinfo.validate import validate_record_report

    source = SOURCES[args.source]
    cell = source["cell"]
    if "file" in source:
        raw = (args.exports_dir / source["file"]).read_bytes()
        file_name = source["file"]
    else:
        raw = fetch(source["url"])
        file_name = source["url"].rsplit("/", 1)[-1]

    # The uid is the file's: known before any record exists, so the upload
    # path and the record agree by construction.
    probe_dir = args.out_dir / "_incoming"
    probe_dir.mkdir(parents=True, exist_ok=True)
    (probe_dir / file_name).write_bytes(raw)
    imported = from_bpx_parameters(probe_dir / file_name)
    uid = imported.file_uid()
    record_path = PARAMETER_SET_DIR / f"{args.source}--bpx" / "record.json"
    # A record already saved for this file keeps its IRI (HYDRA's is in the old form); a new one takes
    # the default, /id/1001/. The uid is the file's either way.
    record_base = saved_base(record_path, uid, source.get("supersedes"))
    file_dir = args.out_dir / uid
    file_dir.mkdir(parents=True, exist_ok=True)
    source_path = file_dir / file_name
    source_path.write_bytes(raw)
    (probe_dir / file_name).unlink()
    base = args.artifacts_base_url.rstrip("/")

    def content_url(name: str) -> str:
        return f"{base}/parameter-sets/{uid}/{args.artifact_version}/{name}"

    model = (imported.model_type or "DFN").strip()
    source_checks = [check_bpx(source_path)]
    runnable_path = None
    runnable_checks: list[dict] = []
    if not source_checks[0]["passed"]:
        upgraded = upgrade_bpx(source_path)
        if upgraded.changed:
            stem = file_name[: -len(".bpx.json")] if file_name.endswith(".bpx.json") else Path(file_name).stem
            runnable_path = file_dir / f"{stem}.bpx-v1.json"
            upgraded.save(runnable_path)
            runnable_checks = [check_bpx(runnable_path)]
    if args.sim_python:
        if source_checks[0]["passed"]:
            source_checks.append(smoke_check(args.sim_python, source_path, model))
        if runnable_path is not None and runnable_checks[0]["passed"]:
            runnable_checks.append(smoke_check(args.sim_python, runnable_path, model))

    distributions = [
        bpx_file_distribution(
            source_path,
            content_url=content_url(file_name),
            description=source.get("source_description", "The BPX file exactly as its authors published it."),
            software_requirements=source["software_requirements"],
            checks=source_checks,
        )
    ]
    if runnable_path is not None:
        distributions.append(
            bpx_file_distribution(
                runnable_path,
                content_url=content_url(runnable_path.name),
                role="runnable",
                description="The source in the BPX v1 layout, which the current parser and PyBaMM require; "
                "State defaults are added as the bpx package's own v0-to-v1 migration adds them.",
                derived_from=distributions[0]["checksum"]["value"],
                conversion=upgraded.conversion_note(f"{battinfo_label(battinfo)} upgrade_bpx"),
                software_requirements=source["software_requirements"],
                checks=runnable_checks,
            )
        )
    if "url" in source:
        distributions.append(
            bpx_file_distribution(
                source_path,
                content_url=source["url"],
                role="mirror",
                description="The same bytes in the source repository, at a pinned commit.",
            )
        )

    out: dict[Path, dict] = {}
    link: dict[str, object]
    if cell["case"] == "existing":
        link = {"cell_spec_id": cell["cell_spec_id"]}
    elif cell["case"] == "virtual":
        link = {"virtual_cell": True}
    elif cell["case"] == "new":
        spec_fields = dict(cell["spec"])
        matches = find_existing_cell(args.registry_url, spec_fields["manufacturer"], spec_fields["model"])
        own_path = CELL_SPEC_DIR / cell["slug"] / "record.json"
        matches = [m for m in matches if cell["slug"] not in m]
        if matches:
            raise SystemExit(
                "this cell may already be described; link it as case 'existing' instead of creating a duplicate:\n  "
                + "\n  ".join(matches)
            )
        org_info = cell.get("organization")
        if org_info:
            org_record = create_organization(**org_info["fields"])
            org_path = ORGANIZATION_DIR / org_info["slug"] / "record.json"
            if not org_path.exists():
                out[org_path] = org_record
            spec_fields["manufacturer_id"] = org_record["organization"]["id"]
        # Identity only: the BPX numbers stay on the parameter set.
        saved = save_cell_spec(spec_fields, source_root=args.out_dir / "_cell-spec", mode="upsert",
                               build_jsonld=False, build_html=False)
        cell_record = json.loads(Path(saved["path"]).read_text(encoding="utf-8"))
        cell_record["provenance"].update({"source_type": "literature", "citation": source["citation"]})
        cell_record["license"] = source["license"]
        out[own_path] = cell_record
        link = {"cell_spec_id": cell_record["cell_spec"]["id"]}
    else:
        raise SystemExit(f"unknown cell case {cell['case']!r}: use existing, new or virtual")

    record = imported.to_parameter_set(
        **link,
        materials=source["materials"],
        distributions=distributions,
        # BattINFO checks that the runnable copy is the layout upgrade of the source.
        **({"runnable_file": runnable_path} if runnable_path is not None else {}),
        **({"supersedes": source["supersedes"]} if source.get("supersedes") else {}),
        citation=source["citation"],
        **({"citation_doi": source["citation_doi"]} if source.get("citation_doi") else {}),
        **({"name": source["name"]} if source.get("name") else {}),
        source_url=source.get("source_url", source.get("url")),
        notes=[source["attribution"], *source["notes"],
               *(export_check_notes(args.exports_dir / source["check"]) if source.get("check") else [])],
        # What the whole file was built from (needs a BattINFO that takes is_based_on).
        **({"is_based_on": [parameter_set_iri(ref) for ref in source["based_on"]]} if source.get("based_on") else {}),
        **({"base": record_base} if record_base else {}),
    )
    record["license"] = source["license"]
    record["provenance"]["source_name"] = source["credit"]
    if source.get("funding"):
        record["funding"] = source["funding"]
    if source.get("ocp_claims"):
        link_ocp_claims(record["parameter_set"], source["ocp_claims"])
    out[record_path] = record

    for path, rec in out.items():
        report = validate_record_report(rec)
        errors = [i for i in getattr(report, "issues", []) if getattr(i, "severity", "") == "error"]
        if not report.ok or errors:
            raise SystemExit(f"{path.parent.name}: invalid record: {report.errors}")

    for warning in imported.warnings:
        print(f"import note: {warning[:300]}")
    for distribution in distributions:
        verdicts = ", ".join(
            f"{c['check']}={'pass' if c['passed'] else 'FAIL'}" for c in distribution.get("checks", [])
        )
        print(f"{distribution['role']:9s} {distribution['name']}  sha256 {distribution['checksum']['value'][:16]}...  {verdicts}")
    body = record["parameter_set"]
    print(f"parameter set: {body['id']}  ({len(body['parts'])} parts, "
          f"{sum(len(p['claims']) for p in body['parts'])} claims)")
    print(f"cell link: {link}")
    if args.dry_run:
        print("dry run: no records written")
        return 0
    for path, rec in out.items():
        write_record(path, rec)
        print(f"wrote {path.relative_to(REPO)}")

    upload = [
        "uv run python scripts/publish_artifact_release.py --resource-type parameter_set",
        f"--resource-id {uid} --version {args.artifact_version}",
    ]
    for distribution, path in zip(distributions, [source_path, runnable_path]):
        if path is not None and distribution["role"] in ("source", "runnable"):
            upload.append(f'--file "{path}" --role {distribution["role"]} --conforms-to "{distribution["conforms_to"]}"')
    print("\nUpload the files from the battinfo-registry checkout:\n  " + " \\\n    ".join(upload))
    print("\nThen publish, in order: the organization (if new), the cell spec (if new), and "
          f"python scripts/publish_parameter_sets.py --match '{args.source}--bpx' ...")
    return 0


if __name__ == "__main__":
    sys.exit(main())
