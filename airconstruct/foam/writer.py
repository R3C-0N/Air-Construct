"""Write a complete chtMultiRegionSimpleFoam case (everything except the mesh).

Owned by: workstream "solver setup".

Layout produced in case_dir (OpenFOAM.com, steady conjugate heat transfer):
  constant/regionProperties
  constant/air/{thermophysicalProperties, g, turbulenceProperties, radiationProperties,
               fvOptions (porous layers of the grilles)}
  constant/<solid>/{thermophysicalProperties, radiationProperties, fvOptions (if power>0)}
  system/{controlDict, fvSchemes, fvSolution, decomposeParDict}
  system/<region>/{fvSchemes, fvSolution, decomposeParDict}
  0/air/{U, p, p_rgh, T, k, omega, nut, alphat}
  0/<solid>/{T, p}
Boundary names follow mesh.py: openings by name, "walls", interfaces "<a>_to_<b>"
(matched with regex keys).
"""

from __future__ import annotations

import math
from pathlib import Path

from ..case import Case, Component, Opening, OpeningKind, WallMode
from ..fans import air_density, estimate_flow, opening_velocity
from ..materials import GASES, SOLIDS
from ..mesh import FACE_AXES, grille_depth, grille_zone, plan_mesh
from .dictionary import Raw, write_foam_dict

SOLVER_APP = "chtMultiRegionSimpleFoam"
K0 = 273.15


def _tk(c: float) -> float:
    return round(c + K0, 6)


# --------------------------------------------------------------------------- constant
def _fluid_thermo(case: Case) -> dict:
    g = GASES[case.fluid]
    return {
        "thermoType": {
            "type": "heRhoThermo", "mixture": "pureMixture", "transport": "const",
            "thermo": "hConst", "equationOfState": "perfectGas", "specie": "specie",
            "energy": "sensibleEnthalpy",
        },
        "mixture": {
            "specie": {"molWeight": g.mol_weight},
            "thermodynamics": {"Cp": g.cp, "Hf": 0},
            "transport": {"mu": g.mu, "Pr": g.pr},
        },
    }


def _solid_thermo(case: Case, c: Component) -> dict:
    m = case.solid(c.material)
    return {
        "thermoType": {
            "type": "heSolidThermo", "mixture": "pureMixture", "transport": "constIso",
            "thermo": "hConst", "equationOfState": "rhoConst", "specie": "specie",
            "energy": "sensibleEnthalpy",
        },
        "mixture": {
            "specie": {"molWeight": 50},
            "transport": {"kappa": m.kappa},
            "thermodynamics": {"Hf": 0, "Cp": m.cp},
            "equationOfState": {"rho": m.rho},
        },
    }


def _heat_source(c: Component) -> dict:
    return {
        "heatSource": {
            "type": "scalarSemiImplicitSource",
            "active": True,
            "selectionMode": "all",
            "volumeMode": "absolute",
            "injectionRateSuSp": {"h": f"({c.power:g} 0)"},
            "scalarSemiImplicitSourceCoeffs": {
                "selectionMode": "all",
                "volumeMode": "absolute",
                "injectionRateSuSp": {"h": f"({c.power:g} 0)"},
            },
        }
    }


# --------------------------------------------------------------------------- system
def _control_dict(case: Case) -> dict:
    return {
        "application": SOLVER_APP,
        "startFrom": "latestTime",
        "startTime": 0,
        "stopAt": "endTime",
        "endTime": case.solver.iterations,
        "deltaT": 1,
        "writeControl": "timeStep",
        "writeInterval": max(50, case.solver.iterations // 4),
        "purgeWrite": 2,
        "writeFormat": "ascii",
        "writePrecision": 8,
        "writeCompression": "off",
        "timeFormat": "general",
        "timePrecision": 6,
        "runTimeModifiable": True,
        # SIGUSR1 = write now and stop: used by the runner to end a phase cleanly
        "OptimisationSwitches": {"stopAtWriteNowSignal": 10},
        # live monitors (function objects) written by the runner, see foam/monitors.py,
        # then the probes of the case
        "functions": {"monitors": Raw('#includeIfPresent "monitors"'),
                      # the runner's stop request in parallel runs (runner.write_stop_request)
                      "stopRequest": Raw('#includeIfPresent "stopRequest"'),
                      **(probe_functions(case) if case.probes else {})},
    }


def probe_function_name(region: str) -> str:
    return f"probes_{region}"


def probe_functions(case: Case) -> dict:
    """One `probes` function object per region holding probes (T everywhere, U and
    p_rgh in the air), sampled every solver.probe_interval iterations. Output:
    postProcessing/[<region>/]probes_<region>/<start time>/<field>."""
    by_region: dict[str, list] = {}
    for pr in case.probes:
        by_region.setdefault(case.probe_region(pr), []).append(pr)
    out = {}
    for region, probes in by_region.items():
        fluid = region == case.fluid_region
        out[probe_function_name(region)] = {
            "type": "probes",
            "libs": "(sampling)",
            "region": region,
            "writeControl": "timeStep",
            "writeInterval": case.solver.probe_interval,
            "fields": "(T U p_rgh)" if fluid else "(T)",
            "probeLocations": "(" + " ".join(
                f"({p.point.x:.9g} {p.point.y:.9g} {p.point.z:.9g})" for p in probes) + ")",
        }
    return out


def _fluid_schemes() -> dict:
    up = "bounded Gauss upwind"
    return {
        "ddtSchemes": {"default": "steadyState"},
        "gradSchemes": {"default": "Gauss linear"},
        "divSchemes": {
            "default": "none",
            "div(phi,U)": "bounded Gauss linearUpwind grad(U)",
            "div(phi,K)": up,
            "div(phi,h)": up,
            "div(phi,k)": up,
            "div(phi,omega)": up,
            "div(phi,Ekp)": up,
            "div(((rho*nuEff)*dev2(T(grad(U)))))": "Gauss linear",
        },
        "laplacianSchemes": {"default": "Gauss linear corrected"},
        "interpolationSchemes": {"default": "linear"},
        "snGradSchemes": {"default": "corrected"},
        "wallDist": {"method": "meshWave"},
    }


def _fluid_solution(case: Case) -> dict:
    # convergence is decided by runner.ResidualParser (fluid residuals + stable temperatures)
    return {
        "solvers": {
            "rho.*": {"solver": "PCG", "preconditioner": "DIC", "tolerance": 0, "relTol": 0},
            "p_rgh": {"solver": "GAMG", "smoother": "GaussSeidel", "tolerance": 1e-7, "relTol": 0.01},
            "(U|k|omega)": {
                "solver": "PBiCGStab", "preconditioner": "DILU", "tolerance": 1e-7, "relTol": 0.1,
            },
            "h": {"solver": "PBiCGStab", "preconditioner": "DILU", "tolerance": 1e-9, "relTol": 0},
        },
        "SIMPLE": {
            "momentumPredictor": True,
            "nNonOrthogonalCorrectors": 0,
            "pRefCell": 0,
            "pRefValue": case.ambient_pressure,
            "rhoMin": 0.2,
            "rhoMax": 2.0,
            "frozenFlow": False,  # toggled by the runner for energy-only phases
        },
        "relaxationFactors": {
            "fields": {"rho": 1.0, "p_rgh": 0.7},
            "equations": {"U": 0.3, "h": 1.0, "(k|omega)": 0.7},
        },
    }


def _solid_schemes() -> dict:
    return {
        "ddtSchemes": {"default": "steadyState"},
        "gradSchemes": {"default": "Gauss linear"},
        "divSchemes": {"default": "none"},
        "laplacianSchemes": {"default": "Gauss linear corrected"},
        "interpolationSchemes": {"default": "linear"},
        "snGradSchemes": {"default": "corrected"},
    }


def _solid_solution(case: Case) -> dict:
    return {
        # solids are solved to tolerance every outer iteration: with partial solves the
        # conjugate interface converges extremely slowly (several K drift per 100 iterations)
        "solvers": {"h": {"solver": "PCG", "preconditioner": "DIC", "tolerance": 1e-10, "relTol": 0}},
        "SIMPLE": {"nNonOrthogonalCorrectors": 0},
        "relaxationFactors": {"equations": {"h": 1.0}},
    }


def split_counts(n: int, divisions: tuple[int, int, int]) -> tuple[int, int, int]:
    """Processors along x, y, z (product n) that cut the structured grid of
    ``divisions`` cells with the fewest faces between processors."""
    dx, dy, dz = (max(1, int(v)) for v in divisions)
    best: tuple[float, tuple[int, int, int]] | None = None
    for px in range(1, n + 1):
        if n % px:
            continue
        for py in range(1, n // px + 1):
            if (n // px) % py:
                continue
            pz = n // px // py
            cut = (px - 1) * dy * dz + (py - 1) * dx * dz + (pz - 1) * dx * dy
            # splitting an axis into more slabs than it has cells leaves processors empty
            over = sum(max(0, p - d) for p, d in ((px, dx), (py, dy), (pz, dz)))
            key = (over, cut)
            if best is None or key < best[0]:
                best = (key, (px, py, pz))
    assert best is not None
    return best[1]


def _decompose(n: int, divisions: tuple[int, int, int] | None = None) -> dict:
    """decomposeParDict for n processors. The mesh is a structured grid, so a
    geometric split along the axes ("hierarchical") cuts as few faces as a graph
    partitioner, and unlike scotch it needs no optional library (the Debian/Ubuntu
    OpenFOAM packages ship without it)."""
    if n <= 1:
        return {"numberOfSubdomains": 1, "method": "simple",
                "simpleCoeffs": {"n": "(1 1 1)"}}
    px, py, pz = split_counts(n, divisions or (n, 1, 1))
    coeffs = {"n": f"({px} {py} {pz})", "order": "xyz"}
    # "coeffs" for v2006+, "hierarchicalCoeffs" for older versions
    return {"numberOfSubdomains": n, "method": "hierarchical",
            "coeffs": coeffs, "hierarchicalCoeffs": coeffs}


def write_case_setup(case: Case, case_dir: Path, cores: int | None = None) -> None:
    """Write constant/ and system/ files (not the mesh dicts). ``cores``: number of
    solver processes the decomposeParDicts are written for (default case.solver.cores,
    0 meaning one)."""
    d = Path(case_dir)
    n_proc = max(1, case.solver.cores if cores is None else cores)
    decompose = _decompose(n_proc, plan_mesh(case).divisions)
    air = case.fluid_region
    solids = case.solid_regions
    write_foam_dict(
        d / "constant/regionProperties",
        {"regions": f"(fluid ({air}) solid ({' '.join(solids)}))"},
    )
    c = d / "constant" / air
    write_foam_dict(c / "thermophysicalProperties", _fluid_thermo(case))
    g = (0, 0, -9.81) if case.solver.gravity else (0, 0, 0)
    for gdir in (c, d / "constant"):  # some versions read the top-level g
        write_foam_dict(gdir / "g", {"dimensions": "[0 1 -2 0 0 0 0]",
                                     "value": f"({g[0]} {g[1]} {g[2]})"},
                        cls="uniformDimensionedVectorField")
    if case.solver.turbulence == "laminar":
        turb = {"simulationType": "laminar"}
    else:
        turb = {"simulationType": "RAS",
                "RAS": {"RASModel": case.solver.turbulence, "turbulence": "on", "printCoeffs": "on"}}
    write_foam_dict(c / "turbulenceProperties", turb)
    write_foam_dict(c / "radiationProperties", {"radiation": "off", "radiationModel": "none"})

    sysd = d / "system"
    write_foam_dict(sysd / "controlDict", _control_dict(case))
    # top-level fvSchemes/fvSolution are needed by mesh utilities
    write_foam_dict(sysd / "fvSchemes", _solid_schemes())
    write_foam_dict(sysd / "fvSolution", {})
    write_foam_dict(sysd / "decomposeParDict", decompose)
    write_foam_dict(sysd / air / "fvSchemes", _fluid_schemes())
    write_foam_dict(sysd / air / "fvSolution", _fluid_solution(case))
    write_foam_dict(sysd / air / "decomposeParDict", decompose)
    for comp in case.components:
        cs = d / "constant" / comp.name
        write_foam_dict(cs / "thermophysicalProperties", _solid_thermo(case, comp))
        write_foam_dict(cs / "radiationProperties", {"radiation": "off", "radiationModel": "none"})
        if comp.power > 0:
            write_foam_dict(cs / "fvOptions", _heat_source(comp))
        write_foam_dict(sysd / comp.name / "fvSchemes", _solid_schemes())
        write_foam_dict(sysd / comp.name / "fvSolution", _solid_solution(case))
        write_foam_dict(sysd / comp.name / "decomposeParDict", decompose)
    grilles = _grille_sources(case, grille_depth(case, plan_mesh(case).cell_size))
    if grilles:
        write_foam_dict(c / "fvOptions", grilles)


# --------------------------------------------------------------------------- 0/
def _vol(cls: str, dims: str, internal: str, bf: dict) -> tuple[dict, str]:
    return {"dimensions": dims, "internalField": internal, "boundaryField": bf}, cls


def _fixed_vector(case: Case, o: Opening) -> str:
    """Imposed velocity vector of a fixed-flow opening (inwards for inlets)."""
    normal, at_max, _ = FACE_AXES[o.face]
    inward = 1.0 if o.kind == OpeningKind.inlet else -1.0
    v = [0.0, 0.0, 0.0]
    v[normal] = inward * o.normal_velocity() * (-1.0 if at_max else 1.0)
    return f"uniform ({v[0]:g} {v[1]:g} {v[2]:g})"


def _turbulence_inlet(case: Case) -> tuple[float, float]:
    """k and omega at inlets from 5 % intensity and a length scale of 7 % of the opening."""
    k, om = 1e-6, 1.0
    est = estimate_flow(case)
    for o in case.openings:
        if o.kind == OpeningKind.inlet:
            u = opening_velocity(case, o, est)
            dh = 2 * o.size[0] * o.size[1] / (o.size[0] + o.size[1])
            k = max(k, 1.5 * (0.05 * u) ** 2)
            om = max(om, math.sqrt(k) / (0.09**0.25 * 0.07 * dh))
    return k, om


def opening_p0(case: Case, o: Opening) -> float:
    """Ambient pressure expressed as p_rgh at the opening's centre.

    p_rgh = p - rho g.h with h measured from z = 0 (hRef = 0), so outside air at the
    ambient pressure has p_rgh = p_amb + rho_amb |g| z. prghPressure and
    prghTotalPressure do this themselves; fanPressure does not, so it gets p0 shifted."""
    if not case.solver.gravity:
        return case.ambient_pressure
    normal, at_max, _ = FACE_AXES[o.face]
    if normal == 2:
        z = case.enclosure.z if at_max else 0.0
    else:
        z = o.center[1]  # vertical faces: the second in-plane axis is z
    return case.ambient_pressure + air_density(case) * 9.81 * z


def _fan_curve(o: Opening) -> str:
    assert o.fan is not None and o.fan.curve is not None
    return "table (" + " ".join(f"({q:g} {dp:g})" for q, dp in o.fan.curve) + ")"


def _opening_bcs(case: Case, o: Opening, k0: float, om0: float) -> dict[str, dict]:
    """Boundary condition of every air field on one opening."""
    t_in = _tk(o.temperature if o.temperature is not None else case.ambient_temperature)
    p0 = case.ambient_pressure
    calc = {"type": "calculated", "value": "$internalField"}
    out = {
        "p": calc,
        "T": {"type": "inletOutlet", "inletValue": f"uniform {t_in}", "value": "$internalField"},
        "k": {"type": "inletOutlet", "inletValue": f"uniform {k0:.6g}", "value": "$internalField"},
        "omega": {"type": "inletOutlet", "inletValue": f"uniform {om0:.6g}",
                  "value": "$internalField"},
        "nut": {"type": "calculated", "value": "uniform 0"},
        "alphat": {"type": "calculated", "value": "uniform 0"},
        "U": {"type": "pressureInletOutletVelocity", "value": "uniform (0 0 0)"},
    }
    if o.fixed_flow:
        out["U"] = {"type": "fixedValue", "value": _fixed_vector(case, o)}
        out["p_rgh"] = {"type": "fixedFluxPressure", "value": "$internalField"}
        if o.kind == OpeningKind.inlet:
            out["T"] = {"type": "fixedValue", "value": f"uniform {t_in}"}
            out["k"] = {"type": "fixedValue", "value": f"uniform {k0:.6g}"}
            out["omega"] = {"type": "fixedValue", "value": f"uniform {om0:.6g}"}
    elif o.fan_curve:
        out["p_rgh"] = {
            "type": "fanPressure",
            "direction": "in" if o.kind == OpeningKind.inlet else "out",
            "fanCurve": _fan_curve(o),
            "p0": f"uniform {opening_p0(case, o):.8g}",
            "value": "$internalField",
        }
    elif o.kind == OpeningKind.inlet:  # free vent: ambient total pressure
        out["p_rgh"] = {"type": "prghTotalPressure", "p0": f"uniform {p0}",
                        "value": "$internalField"}
    else:  # plain outlet: ambient static pressure
        out["p_rgh"] = {"type": "prghPressure", "p": f"uniform {p0}", "value": "$internalField"}
    return out


def _grille_sources(case: Case, depth: float) -> dict:
    """explicitPorositySource per grille: Forchheimer f = K / depth, so that the layer
    drops K rho u^2 / 2 (DarcyForchheimer: dp/L = f rho |u| u / 2)."""
    out = {}
    for o in case.openings:
        if o.grille is None or o.grille.k() <= 0:
            continue
        f = o.grille.k() / depth
        out[grille_zone(o)] = {
            "type": "explicitPorositySource",
            "explicitPorositySourceCoeffs": {
                "selectionMode": "cellZone",
                "cellZone": grille_zone(o),
                "type": "DarcyForchheimer",
                "d": "(0 0 0)",
                "f": f"({f:.6g} {f:.6g} {f:.6g})",
                "coordinateSystem": {"origin": "(0 0 0)", "e1": "(1 0 0)", "e2": "(0 1 0)"},
            },
        }
    return out


def wall_bcs(case: Case, kappa_method: str) -> dict[str, dict]:
    """T boundary condition of every enclosure wall patch that exchanges heat
    (adiabatic walls are left to the zeroGradient default)."""
    out = {}
    for name, faces in case.wall_patches().items():
        w = case.walls.for_face(faces[0])
        if w.mode != WallMode.exchange:
            continue
        t_ext = w.t_external if w.t_external is not None else case.ambient_temperature
        bc = {
            "type": "externalWallHeatFluxTemperature",
            "mode": "coefficient",
            "Ta": f"constant {_tk(t_ext)}",
            "h": f"uniform {w.h_external:g}",
            "thicknessLayers": f"({w.thickness:g})",
            "kappaLayers": f"({SOLIDS[w.material].kappa:g})",
            "kappaMethod": kappa_method,
        }
        if w.emissivity > 0:
            bc["emissivity"] = w.emissivity
        bc["value"] = "$internalField"
        out[name] = bc
    return out


def write_initial_fields(case: Case, case_dir: Path) -> None:
    """Write 0/<region>/ fields. Must be called AFTER splitMeshRegions."""
    d = Path(case_dir) / "0"
    air = case.fluid_region
    tamb = _tk(case.ambient_temperature)
    p0 = case.ambient_pressure
    iface = f"{air}_to_.*"
    k0, om0 = _turbulence_inlet(case)
    per_opening = {o.name: _opening_bcs(case, o, k0, om0) for o in case.openings}

    def bf(name: str, default: dict, interface: dict | None = None) -> dict:
        out: dict = {".*": default}
        if interface is not None:
            out[iface] = interface
        if name == "T":
            out.update(wall_bcs(case, "fluidThermo"))
        for o in case.openings:
            out[o.name] = per_opening[o.name][name]
        return out

    wall_T = {"type": "zeroGradient"}
    coupled_fluid = {
        "type": "compressible::turbulentTemperatureCoupledBaffleMixed",
        "value": "$internalField", "Tnbr": "T", "kappaMethod": "fluidThermo",
    }
    fields = {
        "U": _vol("volVectorField", "[0 1 -1 0 0 0 0]", "uniform (0 0 0)",
                  bf("U", {"type": "noSlip"})),
        "p": _vol("volScalarField", "[1 -1 -2 0 0 0 0]", f"uniform {p0}",
                  bf("p", {"type": "calculated", "value": "$internalField"})),
        "p_rgh": _vol("volScalarField", "[1 -1 -2 0 0 0 0]", f"uniform {p0}",
                      bf("p_rgh", {"type": "fixedFluxPressure", "value": "$internalField"})),
        "T": _vol("volScalarField", "[0 0 0 1 0 0 0]", f"uniform {tamb}",
                  bf("T", wall_T, coupled_fluid)),
        "k": _vol("volScalarField", "[0 2 -2 0 0 0 0]", f"uniform {k0:.6g}",
                  bf("k", {"type": "kqRWallFunction", "value": "$internalField"})),
        "omega": _vol("volScalarField", "[0 0 -1 0 0 0 0]", f"uniform {om0:.6g}",
                      bf("omega", {"type": "omegaWallFunction", "value": "$internalField"})),
        "nut": _vol("volScalarField", "[0 2 -1 0 0 0 0]", "uniform 0",
                    bf("nut", {"type": "nutkWallFunction", "value": "uniform 0"})),
        "alphat": _vol("volScalarField", "[1 -1 -1 0 0 0 0]", "uniform 0", bf(
            "alphat", {"type": "compressible::alphatWallFunction", "Prt": 0.85,
                       "value": "uniform 0"})),
    }
    if case.solver.turbulence == "laminar":
        for f in ("k", "omega", "nut", "alphat"):
            fields.pop(f)
    for name, (body, cls) in fields.items():
        write_foam_dict(d / air / name, body, cls=cls, obj=name)

    coupled_solid = {
        "type": "compressible::turbulentTemperatureCoupledBaffleMixed",
        "value": "$internalField", "Tnbr": "T", "kappaMethod": "solidThermo",
    }
    from ..thermal_estimate import estimate_temperatures

    t_guess = estimate_temperatures(case)
    for comp in case.components:
        t0 = _tk(t_guess.get(comp.name, case.ambient_temperature))
        body, cls = _vol("volScalarField", "[0 0 0 1 0 0 0]", f"uniform {t0}", {
            ".*": {"type": "zeroGradient"},
            **wall_bcs(case, "solidThermo"),
            f"{comp.name}_to_.*": coupled_solid,
        })
        write_foam_dict(d / comp.name / "T", body, cls=cls, obj="T")
        body, cls = _vol("volScalarField", "[1 -1 -2 0 0 0 0]", f"uniform {p0}", {
            ".*": {"type": "calculated", "value": "$internalField"},
        })
        write_foam_dict(d / comp.name / "p", body, cls=cls, obj="p")
