"""Synthetic thin-film lab used to test the pyrecap agent skill's scripts.

The schema is deliberately unrelated to any beamline: the skill must read
whatever a database declares. ``populate`` returns the IDs tests refer to.
"""

from recap import ResourceCopyOptions

TEMPLATES = {
    "resource_templates": [
        {
            "name": "Precursor",
            "version": "1.0",
            "type_names": ["precursor"],
            "property_groups": {
                "chemistry": [
                    {"name": "formula", "type": "str"},
                    {"name": "purity", "type": "float", "unit": "%"},
                    {
                        "name": "supplier",
                        "type": "enum",
                        "metadata": {"choices": ["acme", "globex", "initech"]},
                    },
                ]
            },
        },
        {
            "name": "Wafer",
            "version": "1.0",
            "type_names": ["substrate", "wafer"],
            "property_groups": {
                "geometry": [{"name": "diameter", "type": "float", "unit": "mm"}]
            },
            "children": [
                {
                    "generate": "grid",
                    "args": {
                        "rows": 2,
                        "columns": 2,
                        "child": {
                            "type_names": ["die"],
                            "property_groups": {
                                "state": [
                                    {
                                        "name": "cleaved",
                                        "type": "bool",
                                        "default": False,
                                    }
                                ]
                            },
                        },
                    },
                }
            ],
        },
        {
            "name": "Film",
            "version": "1.0",
            "type_names": ["film"],
            "property_groups": {
                "shape": [
                    {"name": "thickness", "type": "float", "unit": "nm"},
                    {"name": "roughness", "type": "float", "unit": "nm"},
                ],
                "notes": [{"name": "colour", "type": "str"}],
            },
        },
        {
            "name": "Spectrum",
            "version": "1.0",
            "type_names": ["file", "spectrum"],
            "property_groups": {
                "file": [
                    {"name": "path", "type": "str"},
                    {"name": "points", "type": "int"},
                ]
            },
        },
        {
            "name": "FitResult",
            "version": "1.0",
            "type_names": ["result", "fit"],
            "property_groups": {
                "metrics": [
                    {"name": "band_gap", "type": "float", "unit": "eV"},
                    {"name": "r_factor", "type": "float"},
                ]
            },
        },
    ],
    "process_templates": [
        {
            "name": "Deposition",
            "version": "1.0",
            "labels": ["synthesis"],
            "resource_slots": [
                {
                    "name": "precursors",
                    "resource_type": "precursor",
                    "direction": "input",
                    "multiple": True,
                },
                {"name": "wafer", "resource_type": "wafer", "direction": "input"},
                {"name": "film", "resource_type": "film", "direction": "output"},
            ],
            "steps": [
                {
                    "name": "Deposit",
                    "parameter_groups": {
                        "conditions": [
                            {"name": "temperature", "type": "float", "unit": "K"},
                            {"name": "duration", "type": "float", "unit": "s"},
                            {"name": "pressure", "type": "float", "unit": "Pa"},
                        ]
                    },
                    "role_bindings": {"sources": "precursors", "target": "wafer"},
                },
                {
                    "name": "Anneal",
                    "parameter_groups": {
                        "conditions": [
                            {"name": "temperature", "type": "float", "unit": "K"},
                            {"name": "atmosphere", "type": "str", "default": "N2"},
                        ]
                    },
                    "role_bindings": {"sample": "film"},
                },
            ],
        },
        {
            "name": "Measurement",
            "version": "1.0",
            "labels": ["characterization"],
            "resource_slots": [
                {"name": "film", "resource_type": "film", "direction": "input"},
                {
                    "name": "spectrum",
                    "resource_type": "spectrum",
                    "direction": "output",
                },
            ],
            "steps": [
                {
                    "name": "Acquire",
                    "parameter_groups": {
                        "optics": [
                            {"name": "exposure", "type": "float", "unit": "s"},
                            {"name": "wavelength", "type": "float", "unit": "nm"},
                        ]
                    },
                    "role_bindings": {"sample": "film", "output": "spectrum"},
                }
            ],
        },
        {
            "name": "Analysis",
            "version": "1.0",
            "labels": ["analysis"],
            "resource_slots": [
                {
                    "name": "spectra",
                    "resource_type": "spectrum",
                    "direction": "input",
                    "multiple": True,
                },
                {"name": "result", "resource_type": "fit", "direction": "output"},
            ],
            "steps": [
                {
                    "name": "Fit",
                    "parameter_groups": {
                        "model": [
                            {"name": "kind", "type": "str", "default": "tauc"},
                            {"name": "iterations", "type": "int", "default": 100},
                        ]
                    },
                    "role_bindings": {
                        "inputs": "spectra",
                        "evidence": "input_runs",
                        "output": "result",
                    },
                }
            ],
        },
    ],
}

# name: (thickness nm, roughness nm, colour, anneal K, deposit K, precursors)
FILMS = {
    "film-01": (45.0, 1.2, "amber", 500.0, 420.0, ["TiCl4", "H2O"]),
    "film-02": (80.0, 1.5, "amber", 550.0, 420.0, ["TiCl4", "H2O"]),
    "film-03": (120.0, 2.1, "violet", 600.0, 450.0, ["TiCl4", "H2O", "NH3"]),
    "film-04": (150.0, 2.4, "violet", 650.0, 450.0, ["TiCl4", "NH3"]),
    "film-05": (210.0, 3.3, "blue", 700.0, 480.0, ["ZnEt2", "H2O"]),
    "film-06": (95.0, 1.9, "blue", 700.0, 480.0, ["ZnEt2", "H2O"]),
}
PRECURSORS = {
    "TiCl4": ("TiCl4", 99.9, "acme"),
    "H2O": ("H2O", 99.99, "globex"),
    "NH3": ("NH3", 99.5, "initech"),
    "ZnEt2": ("Zn(C2H5)2", 98.0, "acme"),
}
# Films deposited on one die of their wafer; the others used the whole wafer.
DIES = {"film-01": "A01", "film-02": "A02"}
# This film's child step copies its parent's parameters and selects every
# precursor of the run again; neither adds information.
RESTATES_ITS_SOURCES = "film-02"
# film: list of (exposure s, wavelength nm)
MEASUREMENTS = {
    "film-01": [(0.5, 400.0)],
    "film-02": [(0.5, 400.0)],
    "film-03": [(0.5, 400.0), (2.0, 400.0), (2.0, 650.0)],
    "film-04": [(1.0, 400.0)],
    "film-05": [(1.0, 650.0), (4.0, 650.0)],
    "film-06": [(1.0, 650.0)],
}


# (namespace, run name, spectra, band gap eV, R factor, iterations, state)
ANALYSES = [
    (
        "campaign-1",
        "fit film-03",
        ["film-03-spectrum-1", "film-03-spectrum-2", "film-03-spectrum-3"],
        3.21,
        0.04,
        250,
        "active",
    ),
    (
        "campaign-1",
        "fit film-01+02",
        ["film-01-spectrum-1", "film-02-spectrum-1"],
        3.35,
        0.09,
        100,
        "active",
    ),
    (
        "campaign-1",
        "fit film-04 (superseded)",
        ["film-04-spectrum-1"],
        2.80,
        0.31,
        20,
        "archived",
    ),
    ("campaign-1", "fit film-04", ["film-04-spectrum-1"], 2.95, 0.06, 400, "active"),
    (
        "campaign-2",
        "fit film-05",
        ["film-05-spectrum-1", "film-05-spectrum-2"],
        3.30,
        0.05,
        150,
        "active",
    ),
    (
        "campaign-2",
        "fit film-06 (draft)",
        ["film-06-spectrum-1"],
        3.28,
        0.07,
        100,
        "draft",
    ),
]
LAB_NOTE = (
    "Thin-film lab records. A Deposition run makes one Film from precursors on a "
    "Wafer; a Measurement run records one Spectrum of a Film; an Analysis run fits "
    "one or more Spectra into a FitResult. All values are synthetic."
)


def set_props(ns, resource, values, finalize=True, depth=0):
    with ns.build_resource(resource_id=resource.id) as builder:
        model = builder.get_model()
        for group, attrs in values.items():
            for name, value in attrs.items():
                setattr(getattr(model.properties, group), name, value)
        builder.set_model(model)
        if finalize:
            builder.finalize(recursive_depth=depth)


class _Lab:
    def __init__(self, client):
        self.ids = {}
        self.precursors = {}
        self.spectra = {}
        self.measurements = {}
        client.create_namespace(
            "lab", metadata={"about": LAB_NOTE, "owner": "synthetic-lab"}
        )
        self.lab = client.namespace("lab")
        self.lab.load_templates(TEMPLATES)
        client.create_namespace(
            "lab/oxides", metadata={"material_class": "oxide", "pi": "synthetic-pi"}
        )
        self.campaigns, self.wafers = {}, {}
        for name, started, wafer, diameter in (
            ("campaign-1", "2001-02-03", "wafer-A", 100.0),
            ("campaign-2", "2001-06-07", "wafer-B", 150.0),
        ):
            client.create_namespace(f"lab/oxides/{name}", metadata={"started": started})
            ns = self.campaigns[name] = client.namespace(f"lab/oxides/{name}")
            self.wafers[name] = ns.create_resource(wafer, "Wafer")
            set_props(
                ns, self.wafers[name], {"geometry": {"diameter": diameter}}, depth=None
            )
            self.ids[f"wafer:{wafer}"] = str(self.wafers[name].id)
        self.ids["die:wafer-A/A01"] = str(self.wafers["campaign-1"].children["A01"].id)

    def precursor(self, key, formula, purity, supplier):
        resource = self.lab.create_resource(key, "Precursor")
        chemistry = {"formula": formula, "purity": purity, "supplier": supplier}
        set_props(self.lab, resource, {"chemistry": chemistry})
        self.precursors[key] = resource
        self.ids[f"precursor:{key}"] = str(resource.id)

    def deposit(
        self, campaign, name, thickness, roughness, colour, anneal, deposit, used
    ):
        ns, wafer = self.campaigns[campaign], self.wafers[campaign]
        film = ns.create_resource(name, "Film")
        shape = {"thickness": thickness, "roughness": roughness}
        set_props(
            ns, film, {"shape": shape, "notes": {"colour": colour}}, finalize=False
        )
        self.ids[f"film:{name}"] = str(film.id)
        with ns.build_process_run(
            f"deposit {name}", f"Synthetic deposition of {name}", "Deposition", "1.0"
        ) as run:
            for key in used:
                run.assign_resource("precursors", self.precursors[key])
            run.assign_resource("wafer", wafer)
            run.assign_resource("film", film)
            params = run.get_params("Deposit")
            params.conditions.temperature = deposit
            params.conditions.duration = 600.0
            params.conditions.pressure = 12.5
            run.set_params(params)
            params = run.get_params("Anneal")
            params.conditions.temperature = anneal
            run.set_params(params)
            if name in DIES:
                run.save()
                self._deposit_on_die(run, name, wafer, deposit, used)
            run.finalize()
        self.ids[f"run:deposit {name}"] = str(run.process_run.id)
        return film

    def _deposit_on_die(self, run, name, wafer, deposit, used):
        restates = name == RESTATES_ITS_SOURCES
        child = run.process_run.steps["Deposit"].generate_child(
            name=f"die {DIES[name]}", inherit="parent" if restates else "template"
        )
        child.parameters.conditions.temperature = deposit + 5.0
        child.resources["target"] = wafer.children[DIES[name]]
        if restates:
            child.resources["sources"] = [self.precursors[key] for key in used]
        run.add_child_step(child)

    def measure(self, campaign, film, index, exposure, wavelength):
        ns = self.campaigns[campaign]
        name = f"{film.name}-spectrum-{index}"
        spectrum = ns.create_resource(name, "Spectrum")
        file = {"path": f"/synthetic/{name}.csv", "points": 1024}
        set_props(ns, spectrum, {"file": file}, finalize=False)
        run_name = f"measure {film.name} #{index}"
        with ns.build_process_run(run_name, "", "Measurement", "1.0") as run:
            run.assign_resource("film", film)
            run.assign_resource("spectrum", spectrum)
            params = run.get_params("Acquire")
            params.optics.exposure = exposure
            params.optics.wavelength = wavelength
            run.set_params(params)
            run.finalize()
        self.spectra[name] = spectrum
        self.measurements[name] = run.process_run
        self.ids[f"spectrum:{name}"] = str(spectrum.id)
        self.ids[f"run:{run_name}"] = str(run.process_run.id)

    def analyse(self, campaign, name, spectra, band_gap, r_factor, iterations, state):
        ns = self.campaigns[campaign]
        result = ns.create_resource(f"{name} result", "FitResult")
        metrics = {"band_gap": band_gap, "r_factor": r_factor}
        set_props(ns, result, {"metrics": metrics}, finalize=False)
        with ns.build_process_run(name, "", "Analysis", "1.0") as run:
            for spectrum in spectra:
                run.assign_resource("spectra", self.spectra[spectrum])
                run.add_process_run(self.measurements[spectrum])
            run.assign_resource("result", result)
            params = run.get_params("Fit")
            params.model.iterations = iterations
            run.set_params(params)
            if state != "draft":
                run.finalize()
        if state == "archived":
            with ns.build_process_run(process_run_id=run.process_run.id) as again:
                again.archive()
        self.ids[f"result:{name} result"] = str(result.id)
        self.ids[f"run:{name}"] = str(run.process_run.id)

    def reassay(self, key, name, purity):
        ns = self.campaigns["campaign-1"]
        copied = ns.copy_resource(
            source_resource_id=self.precursors[key].id,
            options=ResourceCopyOptions(name=name),
        )
        set_props(ns, copied, {"chemistry": {"purity": purity}})
        self.ids[f"precursor:{name}"] = str(copied.id)


def populate(client):
    """Fill an empty database through ``client`` and return ``{label: id}``."""
    lab = _Lab(client)
    for key, values in PRECURSORS.items():
        lab.precursor(key, *values)
    for name, values in FILMS.items():
        campaign = "campaign-1" if name <= "film-04" else "campaign-2"
        film = lab.deposit(campaign, name, *values)
        for index, (exposure, wavelength) in enumerate(MEASUREMENTS[name], start=1):
            lab.measure(campaign, film, index, exposure, wavelength)
    for analysis in ANALYSES:
        lab.analyse(*analysis)
    lab.reassay("NH3", "NH3 (re-assayed)", 99.1)
    return lab.ids
