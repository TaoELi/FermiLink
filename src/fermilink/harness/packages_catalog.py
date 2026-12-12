"""Built-in scientific package official-link catalog, auto-discovery, and reasoning context loader."""

from __future__ import annotations

from dataclasses import dataclass, field
from functools import lru_cache
import importlib.metadata
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from typing import Any
from urllib.parse import quote_plus, urlparse
from xml.sax.saxutils import escape as xml_escape

import httpx

from fermilink.config import resolve_fermilink_home, resolve_scipkg_root
from fermilink.packages.package_registry import load_registry

CUSTOM_PACKAGES_FILENAME = "harness_packages.json"
_USER_AGENT = "FermiLink-Scientific-Harness/0.4 (+https://fermilink.org)"

# Additional popular scientific packages complementing `skilled-scipkg.json`
_EXTRA_POPULAR_PACKAGES: tuple[dict[str, Any], ...] = (
    {
        "package_id": "cp2k",
        "title": "CP2K Quantum Chemistry & Solid State Physics",
        "description": "Atomistic simulations of solid state, liquid, molecular, and biological systems (GPW/GAPW DFT, AIMD).",
        "official_repo_url": "https://github.com/cp2k/cp2k",
        "official_docs_url": "https://manual.cp2k.org",
        "tags": ["dft", "aimd", "quantum-chemistry", "materials"],
    },
    {
        "package_id": "nwchem",
        "title": "NWChem Computational Chemistry Suite",
        "description": "High-performance scalable computational chemistry software for molecules and periodic solids.",
        "official_repo_url": "https://github.com/nwchemgit/nwchem",
        "official_docs_url": "https://nwchemgit.github.io",
        "tags": ["quantum-chemistry", "dft", "coupled-cluster", "hpc"],
    },
    {
        "package_id": "octopus",
        "title": "Octopus Real-Space TDDFT",
        "description": "Real-space, real-time time-dependent density-functional theory (RT-TDDFT) and electron-ion dynamics.",
        "official_repo_url": "https://gitlab.com/octopus-code/octopus",
        "official_docs_url": "https://octopus-code.org",
        "tags": ["tddft", "real-space", "ultrafast", "light-matter"],
    },
    {
        "package_id": "wannier90",
        "title": "Wannier90 Maximally-Localized Wannier Functions",
        "description": "Computes maximally-localized Wannier functions and Wannier-interpolated electronic properties.",
        "official_repo_url": "https://github.com/wannier-developers/wannier90",
        "official_docs_url": "https://wannier.org",
        "tags": ["electronic-structure", "wannier", "condensed-matter"],
    },
    {
        "package_id": "vasp",
        "title": "VASP Vienna Ab initio Simulation Package",
        "description": "Atomic scale materials modelling, electronic structure calculations, and quantum-mechanical MD.",
        "official_repo_url": "https://www.vasp.at",
        "official_docs_url": "https://www.vasp.at/wiki/index.php/The_VASP_Manual",
        "tags": ["dft", "paw", "materials-science"],
    },
    {
        "package_id": "orca",
        "title": "ORCA Quantum Chemistry Program",
        "description": "Ab initio, DFT, and semiempirical electronic structure package for spectroscopy and catalysis.",
        "official_repo_url": "https://www.faccts.de/orca/",
        "official_docs_url": "https://www.faccts.de/docs/orca/6.0/manual/",
        "tags": ["quantum-chemistry", "spectroscopy", "dft"],
    },
    {
        "package_id": "fenicsx",
        "title": "FEniCSx Finite Element Computing Platform (`dolfinx`)",
        "description": "Open-source PDE solver platform using variational finite element formulations in Python and C++.",
        "official_repo_url": "https://github.com/FEniCS/dolfinx",
        "official_docs_url": "https://docs.fenicsproject.org",
        "tags": ["pde", "fem", "continuum-mechanics"],
    },
    {
        "package_id": "petsc",
        "title": "PETSc Portable, Extensible Toolkit for Scientific Computation",
        "description": "Scalable parallel linear/nonlinear PDE solvers, time integrators, and preconditioners.",
        "official_repo_url": "https://gitlab.com/petsc/petsc",
        "official_docs_url": "https://petsc.org/release/",
        "tags": ["hpc", "linear-algebra", "pde", "mpi"],
    },
    {
        "package_id": "dealii",
        "title": "deal.II C++ Finite Element Library",
        "description": "Adaptive finite element library supporting parallel scientific computing and PDE simulations.",
        "official_repo_url": "https://github.com/dealii/dealii",
        "official_docs_url": "https://www.dealii.org",
        "tags": ["fem", "cpp", "pde", "hpc"],
    },
    {
        "package_id": "jax",
        "title": "JAX Autograd & XLA Scientific Computing",
        "description": "Composable transformations of Python+NumPy programs: differentiate, vectorize, JIT to GPU/TPU.",
        "official_repo_url": "https://github.com/jax-ml/jax",
        "official_docs_url": "https://docs.jax.dev",
        "tags": ["autodiff", "gpu", "scientific-ml"],
    },
    {
        "package_id": "pytorch",
        "title": "PyTorch Tensor & Deep Learning Framework",
        "description": "GPU-accelerated tensor computation and neural network framework widely used in scientific ML.",
        "official_repo_url": "https://github.com/pytorch/pytorch",
        "official_docs_url": "https://pytorch.org/docs/stable/",
        "tags": ["gpu", "tensors", "scientific-ml"],
    },
    {
        "package_id": "scipy",
        "title": "SciPy Fundamental Algorithms for Scientific Computing",
        "description": "Optimization, integration, interpolation, eigenvalue problems, ODE/PDE helpers, and sparse linear algebra.",
        "official_repo_url": "https://github.com/scipy/scipy",
        "official_docs_url": "https://docs.scipy.org/doc/scipy/",
        "tags": ["python", "numerical-methods", "optimization"],
    },
    {
        "package_id": "sympy",
        "title": "SymPy Symbolic Mathematics in Python",
        "description": "Computer algebra system for symbolic derivations, tensor calculus, quantum operators, and codegen.",
        "official_repo_url": "https://github.com/sympy/sympy",
        "official_docs_url": "https://docs.sympy.org",
        "tags": ["symbolic", "derivation", "algebra"],
    },
    {
        "package_id": "ase",
        "title": "ASE Atomic Simulation Environment",
        "description": "Python toolkit for setting up, steering, and analyzing atomistic simulations across DFT/MD calculators.",
        "official_repo_url": "https://gitlab.com/ase/ase",
        "official_docs_url": "https://wiki.fysik.dtu.dk/ase/",
        "tags": ["atomistic", "dft", "md", "materials"],
    },
    {
        "package_id": "pymatgen",
        "title": "Pymatgen Python Materials Genomics",
        "description": "Materials analysis library for crystal structures, phase diagrams, electronic structure, and I/O.",
        "official_repo_url": "https://github.com/materialsproject/pymatgen",
        "official_docs_url": "https://pymatgen.org",
        "tags": ["materials-science", "crystallography", "dft"],
    },
    {
        "package_id": "phonopy",
        "title": "Phonopy Phonon Calculations at Harmonic/Quasi-Harmonic Level",
        "description": "First-principles phonon band structures, thermal properties, and force-constant workflows.",
        "official_repo_url": "https://github.com/phonopy/phonopy",
        "official_docs_url": "https://phonopy.github.io/phonopy/",
        "tags": ["phonons", "lattice-dynamics", "materials"],
    },
    {
        "package_id": "xtb",
        "title": "xtb Semiempirical Extended Tight-Binding Program",
        "description": "Fast GFNn-xTB quantum chemical calculations for geometry, frequencies, and non-covalent interactions.",
        "official_repo_url": "https://github.com/grimme-lab/xtb",
        "official_docs_url": "https://xtb-docs.readthedocs.io",
        "tags": ["tight-binding", "quantum-chemistry", "molecules"],
    },
    {
        "package_id": "plumed",
        "title": "PLUMED Enhanced Sampling & Free-Energy Library",
        "description": "Metadynamics, umbrella sampling, and collective-variable analysis plugin for molecular dynamics engines.",
        "official_repo_url": "https://github.com/plumed/plumed2",
        "official_docs_url": "https://www.plumed.org/doc",
        "tags": ["free-energy", "metadynamics", "molecular-dynamics"],
    },
    {
        "package_id": "openmm",
        "title": "OpenMM High-Performance Molecular Dynamics",
        "description": "GPU-accelerated molecular simulation toolkit with custom force expressions and Python API.",
        "official_repo_url": "https://github.com/openmm/openmm",
        "official_docs_url": "https://openmm.org/documentation",
        "tags": ["molecular-dynamics", "biophysics", "gpu"],
    },
    {
        "package_id": "mdanalysis",
        "title": "MDAnalysis Molecular Dynamics Trajectory Analysis",
        "description": "Python library to read, write, and analyze MD trajectories across GROMACS, LAMMPS, AMBER, and NAMD.",
        "official_repo_url": "https://github.com/MDAnalysis/mdanalysis",
        "official_docs_url": "https://docs.mdanalysis.org",
        "tags": ["trajectory-analysis", "molecular-dynamics", "python"],
    },
    {
        "package_id": "kwant",
        "title": "Kwant Quantum Transport Simulation Package",
        "description": "Tight-binding mesoscopic quantum transport calculations (conductance, scattering matrices, LDOS).",
        "official_repo_url": "https://gitlab.kwant-project.org/kwant/kwant",
        "official_docs_url": "https://kwant-project.org",
        "tags": ["quantum-transport", "tight-binding", "condensed-matter"],
    },
    {
        "package_id": "netket",
        "title": "NetKet Machine Learning for Many-Body Quantum Systems",
        "description": "Variational Monte Carlo and neural quantum states built on JAX.",
        "official_repo_url": "https://github.com/netket/netket",
        "official_docs_url": "https://www.netket.org",
        "tags": ["many-body", "quantum", "vmc", "jax"],
    },
    {
        "package_id": "tenpy",
        "title": "TeNPy Tensor Network Python",
        "description": "DMRG, TEBD, and MPS/MPO tensor-network algorithms for strongly correlated quantum systems.",
        "official_repo_url": "https://github.com/tenpy/tenpy",
        "official_docs_url": "https://tenpy.readthedocs.io",
        "tags": ["tensor-networks", "dmrg", "many-body"],
    },
    {
        "package_id": "pennylane",
        "title": "PennyLane Differentiable Quantum Programming",
        "description": "Quantum machine learning, quantum chemistry VQE, and hybrid quantum-classical optimization.",
        "official_repo_url": "https://github.com/PennyLaneAI/pennylane",
        "official_docs_url": "https://docs.pennylane.ai",
        "tags": ["quantum-computing", "vqe", "autodiff"],
    },
    {
        "package_id": "qiskit",
        "title": "Qiskit Quantum Computing SDK",
        "description": "Circuit construction, transpilation, noise simulation, and quantum hardware execution.",
        "official_repo_url": "https://github.com/Qiskit/qiskit",
        "official_docs_url": "https://docs.quantum.ibm.com",
        "tags": ["quantum-computing", "circuits"],
    },
)

# Known solver CLI binary names & Python import aliases for fast local runtime probing
_PACKAGE_BINARY_HINTS: dict[str, tuple[str, ...]] = {
    "lammps": ("lmp", "lmp_mpi", "lmp_serial"),
    "gromacs": ("gmx", "gmx_mpi"),
    "quantum-espresso": ("pw.x", "ph.x"),
    "abinit": ("abinit",),
    "cp2k": ("cp2k.psmp", "cp2k.popt", "cp2k.ssmp"),
    "octopus": ("octopus",),
    "openfoam": ("simpleFoam", "icoFoam", "foamRun"),
    "xtb": ("xtb",),
    "orca": ("orca",),
    "vasp": ("vasp_std", "vasp_gam", "vasp_ncl"),
    "nwchem": ("nwchem",),
    "wannier90": ("wannier90.x",),
    "plumed": ("plumed",),
    "meep": ("meep",),
}

_PACKAGE_PYTHON_IMPORT_HINTS: dict[str, str] = {
    "pytorch": "torch",
    "fenicsx": "dolfinx",
    "biopython": "Bio",
    "scikit-learn": "sklearn",
    "scikit-image": "skimage",
    "hoomd-blue": "hoomd",
    "mdanalysis": "MDAnalysis",
    "qutip": "qutip",
    "pyscf": "pyscf",
    "psi4": "psi4",
    "meep": "meep",
    "maxwelllink": "maxwelllink",
}


@dataclass(frozen=True)
class ScientificPackageEntry:
    """Authoritative metadata for a scientific package in FermiLink's catalog."""

    package_id: str
    title: str
    description: str
    official_repo_url: str = ""
    official_docs_url: str = ""
    tags: tuple[str, ...] = field(default_factory=tuple)
    source: str = "builtin"  # "builtin" | "custom" | "local"

    def to_dict(self) -> dict[str, Any]:
        return {
            "package_id": self.package_id,
            "title": self.title,
            "description": self.description,
            "official_repo_url": self.official_repo_url,
            "official_docs_url": self.official_docs_url,
            "tags": list(self.tags),
            "source": self.source,
        }

    @classmethod
    def from_dict(
        cls, data: dict[str, Any], *, default_source: str = "custom"
    ) -> ScientificPackageEntry:
        pid = normalize_pkg_slug(str(data.get("package_id") or ""))
        raw_tags = data.get("tags")
        tags = (
            tuple(str(t).strip() for t in raw_tags if str(t).strip())
            if isinstance(raw_tags, list)
            else ()
        )
        return cls(
            package_id=pid,
            title=str(data.get("title") or pid).strip(),
            description=str(data.get("description") or "").strip(),
            official_repo_url=str(
                data.get("official_repo_url") or data.get("upstream_repo_url") or ""
            ).strip(),
            official_docs_url=str(
                data.get("official_docs_url") or data.get("homepage_url") or ""
            ).strip(),
            tags=tags,
            source=str(data.get("source") or default_source),
        )


def normalize_pkg_slug(raw: str) -> str:
    cleaned = re.sub(r"[^a-z0-9._-]+", "-", (raw or "").strip().lower()).strip("-")
    return cleaned


@lru_cache(maxsize=1)
def load_builtin_package_table() -> dict[str, ScientificPackageEntry]:
    """Load the 190+ built-in scientific packages (`skilled-scipkg.json` + extra popular table)."""
    catalog: dict[str, ScientificPackageEntry] = {}

    channel_json = (
        Path(__file__).resolve().parents[1]
        / "data"
        / "curated_channels"
        / "skilled-scipkg.json"
    )
    if channel_json.is_file():
        try:
            payload = json.loads(channel_json.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            payload = {}
        for item in payload.get("packages") or []:
            if not isinstance(item, dict):
                continue
            entry = ScientificPackageEntry.from_dict(item, default_source="builtin")
            if entry.package_id:
                catalog[entry.package_id] = entry

    for item in _EXTRA_POPULAR_PACKAGES:
        entry = ScientificPackageEntry.from_dict(item, default_source="builtin")
        if entry.package_id and entry.package_id not in catalog:
            catalog[entry.package_id] = entry

    return catalog


def resolve_custom_packages_path() -> Path:
    return resolve_fermilink_home() / CUSTOM_PACKAGES_FILENAME


def load_custom_packages(
    *, custom_path: Path | None = None
) -> dict[str, ScientificPackageEntry]:
    path = custom_path or resolve_custom_packages_path()
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(raw, dict):
        return {}
    out: dict[str, ScientificPackageEntry] = {}
    for k, val in raw.items():
        if isinstance(val, dict):
            entry = ScientificPackageEntry.from_dict(
                {"package_id": k, **val}, default_source="custom"
            )
            if entry.package_id:
                out[entry.package_id] = entry
    return out


def save_custom_package(
    entry: ScientificPackageEntry,
    *,
    custom_path: Path | None = None,
) -> Path:
    path = custom_path or resolve_custom_packages_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    current = load_custom_packages(custom_path=path)
    current[entry.package_id] = entry
    serializable = {pid: e.to_dict() for pid, e in sorted(current.items())}
    path.write_text(
        json.dumps(serializable, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    return path


def load_unified_package_catalog(
    *,
    scipkg_root: Path | None = None,
    custom_path: Path | None = None,
) -> dict[str, ScientificPackageEntry]:
    """Merge built-in (~195 pkgs), locally installed `scipkg` bundles, and user-added packages."""
    merged = dict(load_builtin_package_table())

    pkg_root = scipkg_root or resolve_scipkg_root()
    reg = load_registry(pkg_root)
    installed = reg.get("packages") if isinstance(reg.get("packages"), dict) else {}
    for pid, meta in installed.items():
        norm = normalize_pkg_slug(pid)
        if not norm or norm in merged:
            continue
        desc = ""
        if isinstance(meta, dict):
            desc = str(meta.get("description") or "Locally installed FermiLink package")
        merged[norm] = ScientificPackageEntry(
            package_id=norm,
            title=pid,
            description=desc,
            source="local",
        )

    for pid, custom_entry in load_custom_packages(custom_path=custom_path).items():
        merged[pid] = custom_entry

    return merged


_EXTERNAL_PY_PROBE_SNIPPET = (
    "import importlib.metadata as m, importlib.util as u, json, pathlib, sys\n"
    "mod, pkg = sys.argv[1], sys.argv[2]\n"
    "try:\n"
    "    sp = u.find_spec(mod)\n"
    "except Exception:\n"
    "    sp = None\n"
    "loc = ''\n"
    "if sp is not None:\n"
    "    if sp.origin:\n"
    "        loc = str(pathlib.Path(sp.origin).parent) if sp.origin.endswith('__init__.py') else sp.origin\n"
    "    elif sp.submodule_search_locations:\n"
    "        locs = list(sp.submodule_search_locations)\n"
    "        loc = str(locs[0]) if locs else ''\n"
    "ver = ''\n"
    "if loc:\n"
    "    for cand in (pkg, mod):\n"
    "        try:\n"
    "            ver = m.version(cand); break\n"
    "        except Exception:\n"
    "            pass\n"
    "print(json.dumps({'loc': loc, 'ver': ver}))\n"
)


def _resolve_active_python_executable() -> str:
    """Resolve the user's active Conda/venv/PATH `python` rather than FermiLink's UI env."""
    bin_dir = "Scripts" if os.name == "nt" else "bin"
    exe_name = "python.exe" if os.name == "nt" else "python"
    for env_var in ("VIRTUAL_ENV", "CONDA_PREFIX"):
        prefix = (os.getenv(env_var) or "").strip()
        if prefix:
            cand = Path(prefix) / bin_dir / exe_name
            if cand.is_file() and os.access(cand, os.X_OK):
                return str(cand)
    for name in ("python", "python3"):
        found = shutil.which(name)
        if found:
            return found
    return sys.executable


def _probe_inprocess_python_module(mod_name: str, package_id: str) -> str | None:
    try:
        spec = importlib.util.find_spec(mod_name)
    except (ImportError, ValueError, AttributeError):
        spec = None
    if spec is None:
        return None
    mod_loc = ""
    if spec.origin:
        mod_loc = (
            str(Path(spec.origin).parent)
            if spec.origin.endswith("__init__.py")
            else spec.origin
        )
    elif spec.submodule_search_locations:
        locs = list(spec.submodule_search_locations)
        if locs:
            mod_loc = str(locs[0])
    if not mod_loc:
        return None
    ver = ""
    for dist_candidate in (package_id, mod_name):
        try:
            ver = importlib.metadata.version(dist_candidate)
            break
        except importlib.metadata.PackageNotFoundError:
            continue
    ver_tag = f" v{ver}" if ver else ""
    return f"Python `{mod_name}`{ver_tag} installed at {mod_loc}"


@lru_cache(maxsize=256)
def _probe_external_python_module(
    py_exe: str, mod_name: str, package_id: str
) -> str | None:
    try:
        res = subprocess.run(
            [py_exe, "-c", _EXTERNAL_PY_PROBE_SNIPPET, mod_name, package_id],
            check=False,
            capture_output=True,
            text=True,
            timeout=1.5,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if res.returncode != 0 or not res.stdout.strip():
        return None
    try:
        data = json.loads(res.stdout.strip().splitlines()[-1])
    except json.JSONDecodeError:
        return None
    if not isinstance(data, dict) or not data.get("loc"):
        return None
    ver = str(data.get("ver") or "").strip()
    ver_tag = f" v{ver}" if ver else ""
    return f"Python `{mod_name}`{ver_tag} installed at {data['loc']} (python: {py_exe})"


def probe_local_package_runtime(package_id: str) -> str:
    """Fast check of whether `package_id` is installed in active workspace Python or on PATH."""
    notes: list[str] = []

    # 1. Check active shell/Conda/venv Python first, falling back to FermiLink's interpreter
    mod_name = _PACKAGE_PYTHON_IMPORT_HINTS.get(
        package_id, package_id.replace("-", "_")
    )
    active_py = _resolve_active_python_executable()
    same_interp = True
    try:
        same_interp = Path(active_py).resolve() == Path(sys.executable).resolve()
    except OSError:
        same_interp = active_py == sys.executable

    py_note: str | None = None
    if not same_interp:
        py_note = _probe_external_python_module(active_py, mod_name, package_id)
    if py_note is None:
        py_note = _probe_inprocess_python_module(mod_name, package_id)
    if py_note:
        notes.append(py_note)

    # 2. Check solver CLI executable on PATH
    bin_candidates = _PACKAGE_BINARY_HINTS.get(package_id, (package_id,))
    for bname in bin_candidates:
        found = shutil.which(bname)
        if found:
            notes.append(f"CLI binary `{bname}` at {found}")
            break

    return "; ".join(notes) if notes else "not detected in local Python/PATH"


def _is_repo_host(url: str) -> bool:
    low = url.lower()
    return any(
        h in low
        for h in (
            "github.com/",
            "gitlab.com/",
            "gitlab.",
            "bitbucket.org/",
            "codeberg.org/",
        )
    )


async def auto_discover_scientific_package(
    package_name: str,
    *,
    explicit_url: str | None = None,
    http_client: httpx.AsyncClient | None = None,
) -> ScientificPackageEntry:
    """Automatically search PyPI, GitHub, and GitLab for a package's official repo & docs links."""
    slug = normalize_pkg_slug(package_name)
    if not slug:
        raise ValueError("Package name cannot be empty.")

    builtin = load_builtin_package_table()
    if slug in builtin and not explicit_url:
        return builtin[slug]

    if explicit_url:
        url = explicit_url.strip()
        is_repo = _is_repo_host(url)
        return ScientificPackageEntry(
            package_id=slug,
            title=package_name.strip(),
            description=f"User-registered scientific package ({package_name.strip()}).",
            official_repo_url=url if is_repo else "",
            official_docs_url="" if is_repo else url,
            source="custom",
        )

    owns_client = http_client is None
    client = http_client or httpx.AsyncClient(
        timeout=httpx.Timeout(6.0, connect=3.0),
        follow_redirects=True,
    )

    repo_url = ""
    docs_url = ""
    title = package_name.strip()
    description = ""

    try:
        # 1. PyPI official metadata (`project_urls` is maintained directly by package authors)
        try:
            pypi_resp = await client.get(
                f"https://pypi.org/pypi/{quote_plus(slug)}/json",
                headers={"User-Agent": _USER_AGENT},
            )
            if pypi_resp.status_code == 200:
                info = pypi_resp.json().get("info") or {}
                if isinstance(info, dict):
                    title = str(info.get("name") or title).strip()
                    description = str(info.get("summary") or "").strip()
                    proj_urls = info.get("project_urls") or {}
                    if isinstance(proj_urls, dict):
                        for label, u in proj_urls.items():
                            if not isinstance(u, str) or not u.startswith("http"):
                                continue
                            ll = label.lower()
                            if not repo_url and (
                                _is_repo_host(u)
                                or any(
                                    k in ll for k in ("repo", "source", "code", "git")
                                )
                            ):
                                if _is_repo_host(u):
                                    repo_url = u.strip()
                            if not docs_url and any(
                                k in ll for k in ("doc", "home", "manual", "web")
                            ):
                                if not _is_repo_host(u):
                                    docs_url = u.strip()
                    home_page = str(info.get("home_page") or "").strip()
                    if home_page.startswith("http"):
                        if _is_repo_host(home_page) and not repo_url:
                            repo_url = home_page
                        elif not _is_repo_host(home_page) and not docs_url:
                            docs_url = home_page
        except Exception:
            pass

        # 2. GitHub Search Repositories API (rank official org/name matches + star count)
        gh_best_stars = -1
        if not repo_url or not docs_url or not description:
            try:
                gh_resp = await client.get(
                    f"https://api.github.com/search/repositories?q={quote_plus(package_name)}&per_page=6",
                    headers={
                        "User-Agent": _USER_AGENT,
                        "Accept": "application/vnd.github+json",
                    },
                )
                if gh_resp.status_code == 200:
                    items = gh_resp.json().get("items") or []
                    best_item: dict[str, Any] | None = None
                    best_score = -1.0
                    q_clean = slug.replace("-", "")
                    for item in items:
                        if not isinstance(item, dict) or item.get("fork"):
                            continue
                        rname = str(item.get("name") or "").lower().replace("-", "")
                        owner = (
                            str((item.get("owner") or {}).get("login") or "")
                            .lower()
                            .replace("-", "")
                        )
                        stars = int(item.get("stargazers_count") or 0)
                        score = float(stars)
                        if rname == q_clean:
                            score += 50_000.0
                        if owner == q_clean:
                            score += 100_000.0
                        elif q_clean in rname:
                            score += 5_000.0
                        if score > best_score:
                            best_score = score
                            best_item = item
                    if best_item is not None:
                        gh_best_stars = int(best_item.get("stargazers_count") or 0)
                        if not repo_url:
                            repo_url = str(best_item.get("html_url") or "").strip()
                        gh_home = str(best_item.get("homepage") or "").strip()
                        if gh_home.startswith("http") and not docs_url:
                            docs_url = gh_home
                        if not description:
                            description = str(
                                best_item.get("description") or ""
                            ).strip()
            except Exception:
                pass

        # 3. GitLab Public Projects API (many flagship physics/chemistry codes live on GitLab!)
        try:
            gl_resp = await client.get(
                f"https://gitlab.com/api/v4/projects?search={quote_plus(package_name)}&order_by=star_count&per_page=5",
                headers={"User-Agent": _USER_AGENT},
            )
            if gl_resp.status_code == 200:
                gl_items = gl_resp.json()
                if isinstance(gl_items, list):
                    q_clean = slug.replace("-", "")
                    for item in gl_items:
                        if not isinstance(item, dict):
                            continue
                        p_name = str(item.get("path") or "").lower().replace("-", "")
                        ns_path = (
                            str((item.get("namespace") or {}).get("path") or "")
                            .lower()
                            .replace("-", "")
                        )
                        stars = int(item.get("star_count") or 0)
                        # Prefer GitLab when org+project match officially (e.g. gromacs/gromacs, octopus-code/octopus)
                        is_official_gl = p_name == q_clean and (
                            ns_path == q_clean or q_clean in ns_path
                        )
                        if (not repo_url and p_name == q_clean) or (
                            is_official_gl and stars >= max(20, gh_best_stars // 2)
                        ):
                            repo_url = str(item.get("web_url") or repo_url).strip()
                            if not description:
                                description = str(item.get("description") or "").strip()
                            break
        except Exception:
            pass
    finally:
        if owns_client:
            await client.aclose()

    if not description:
        description = f"Scientific computing package `{title}`."

    return ScientificPackageEntry(
        package_id=slug,
        title=title,
        description=description[:400],
        official_repo_url=repo_url,
        official_docs_url=docs_url,
        source="custom",
    )


def build_active_packages_prompt_section(
    active_package_ids: list[str],
    *,
    catalog: dict[str, ScientificPackageEntry],
    skills_by_pkg: dict[str, list[Path]] | None = None,
) -> str:
    """Format active `/pkg` entries into a grounded XML reasoning section for the LLM."""
    if not active_package_ids:
        return ""

    skill_map = skills_by_pkg or {}
    lines: list[str] = [
        "Use the authoritative package metadata below when writing inputs, scripts, or queries:",
        "- Grounding order: (1) `read` `<local_skills>` if listed; "
        "(2) inspect `<local_runtime>` module/binary on disk to match installed version; "
        "(3) consult `<official_docs>` or `<official_repo>` via `web_search(fetch_url=...)` "
        "or `web_search(query='site:<docs_domain> ...')` instead of guessing unfamiliar flags.",
        "<active_packages>",
    ]

    for pid in active_package_ids:
        norm = normalize_pkg_slug(pid)
        entry = catalog.get(norm)
        if entry is None:
            continue
        runtime_info = probe_local_package_runtime(norm)
        pkg_skills = skill_map.get(norm) or []

        lines.append(
            f'  <package id="{xml_escape(entry.package_id)}" '
            f'title="{xml_escape(entry.title)}">'
        )
        if entry.official_repo_url:
            lines.append(
                f"    <official_repo>{xml_escape(entry.official_repo_url)}</official_repo>"
            )
        if entry.official_docs_url:
            docs_host = urlparse(entry.official_docs_url).netloc
            lines.append(
                f'    <official_docs host="{xml_escape(docs_host)}">'
                f"{xml_escape(entry.official_docs_url)}</official_docs>"
            )
        if entry.description:
            lines.append(f"    <summary>{xml_escape(entry.description)}</summary>")
        lines.append(f"    <local_runtime>{xml_escape(runtime_info)}</local_runtime>")
        if pkg_skills:
            locs = ", ".join(str(p) for p in pkg_skills[:6])
            lines.append(f"    <local_skills>{xml_escape(locs)}</local_skills>")
        lines.append("  </package>")

    lines.append("</active_packages>")
    return "\n".join(lines)
