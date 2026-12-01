# Copyright (c) 2025-2026 Tim Molteno (tim@elec.ac.nz)
import json
import re
from importlib import resources
from pathlib import Path

import pytest
from omegaconf import OmegaConf

EXAMPLE_RECIPE = Path(__file__).resolve().parent.parent / "examples" / "skarabina-demo-pipeline.yml"


@pytest.fixture(scope="module")
def schemas():
    recipe = resources.files("skarabina_cargo").joinpath("skarabina.yml")
    return OmegaConf.load(recipe)


def test_schema_loads(schemas):
    """The stimela cab schema should load and define the skarabina cab."""
    cab = schemas.cabs.get("skarabina")
    assert cab is not None
    inputs = cab.inputs
    for key in ("ms", "summary", "barber", "apply", "clobber"):
        assert key in inputs, f"missing input '{key}' in schema"


def test_selection_inputs_are_exposed(schemas):
    """Row selection must be reachable from a recipe: the white-belt pipeline
    keeps a subset of scans, and per-target MSs are written with `split`."""
    inputs = schemas.cabs["skarabina"].inputs
    for key in ("scan", "split"):
        assert key in inputs, f"missing input '{key}' in schema"
    assert "scan" in str(inputs["scan"].get("info", "")).lower()


def test_fit_rows_input_is_exposed(schemas):
    """The fit block must be settable from a recipe: when the planned row
    chunk is below one fit block, an auto-flagger run is raised above its
    memory plan (skarabina#21), and sizing the block to the compute budget
    (or lowering workers) is the pipeline-side fix."""
    fit = schemas.cabs["skarabina"].inputs["fit-rows"]
    assert str(fit.dtype) == "Union[int, None]"
    info = str(fit.get("info", ""))
    assert "fit block" in info and "memory plan" in info


def test_clearcal_inputs_are_exposed(schemas):
    """clearcal must be reachable from a recipe: the white-belt pipeline's
    stage 1 resets the scratch columns with `casa.clearcal(addmodel=true)`
    before setjy/gaincal, and the skarabina cab replaces that step."""
    inputs = schemas.cabs["skarabina"].inputs
    for key in ("clearcal", "addmodel", "intent"):
        assert key in inputs, f"missing input '{key}' in schema"
    assert "addmodel" in str(inputs["addmodel"].get("info", ""))
    assert "intent" in str(inputs["intent"].get("info", "")).lower()


def test_no_unimplemented_outputs_are_declared(schemas):
    """The cab must only advertise outputs the CLI can actually produce.

    `reference-antenna` and `max-uv` were declared for a long time but nothing
    ever populated them, so a recipe binding to them silently got nothing."""
    outputs = set(schemas.cabs["skarabina"].outputs or {})
    assert outputs == {"msout"}, f"unexpected skarabina cab outputs: {outputs}"


def test_no_input_output_name_collisions(schemas):
    """Stimela forbids a name appearing in both inputs and outputs."""
    for cab_name, cab in schemas.cabs.items():
        inputs = set(cab.get("inputs") or {})
        outputs = set(cab.get("outputs") or {})
        assert not inputs & outputs, (
            f"cab '{cab_name}': {inputs & outputs} appears in both inputs and outputs"
        )


def _is_file_type(schema) -> bool:
    return str(schema.get("dtype", "")).startswith(("File", "Directory", "MS"))


def _value_outputs(cab):
    """Named file outputs are fed on the command line; value outputs are
    populated by a wrangler."""
    return {name: out for name, out in cab.outputs.items() if not _is_file_type(out)}


def test_analyze_value_outputs_are_valid_identifiers(schemas):
    """PARSE_JSON_OUTPUT_DICT assigns JSON keys directly to output names, so
    every value-type output must be a valid Python identifier.  A kebab-case
    name such as 'image-size' would never be populated."""
    value_outputs = _value_outputs(schemas.cabs["skarabina-analyze"])
    assert value_outputs, "expected scalar outputs on the analyze cab"
    for name in value_outputs:
        assert name.isidentifier(), f"value output '{name}' is not a valid Python identifier"


def _wrangler_pattern(schemas):
    """The regex the analyze cab uses to spot the --json-stdout line."""
    wranglers = schemas.cabs["skarabina-analyze"].management.wranglers
    patterns = [p for p, specs in wranglers.items() if "PARSE_JSON_OUTPUT_DICT" in list(specs)]
    assert patterns, "analyze cab must wrangle its JSON via PARSE_JSON_OUTPUT_DICT"
    (pattern,) = patterns
    return pattern


def _parse_json_output_dict(pattern, line):
    """Reimplement stimela's PARSE_JSON_OUTPUT_DICT semantics: search the line
    for the pattern and json.loads() the first ()-group."""
    match = re.search(pattern, line)
    assert match, f"wrangler pattern {pattern!r} did not match line {line!r}"
    return json.loads(match.group(1))


def _sample_analyze_stdout(schemas):
    """Stand in for `skarabina-analyze --json-stdout`: a realistic multi-line
    transcript, where the JSON carries both wrangled keys and extra ones that
    the cab does not expose."""
    declared = set(_value_outputs(schemas.cabs["skarabina-analyze"]))
    payload = {
        "max_baseline_m": 7697.0,
        "min_frequency_hz": 856000000.0,
        "max_frequency_hz": 1800000000.0,
        "max_frequency_mhz": 1800.0,
        "bandwidth_hz": 944000000.0,
        "span_hz": 944000000.0,
        "channel_width_hz": 230468.75,
        "band_has_gaps": False,
        "num_channels": 4096,
        "resolution_arcsec": 4.4689,
        "field_of_view": "2.5 deg",
        "oversampling_factor": 5.0,
        "recommended_image_size_pixels": 10066,
        "max_channel_width_hz": 3590900.0,
        "min_channels": 263,
        "max_integration_time_s": 2.9,
        "bandwidth_smearing_factor": 0.9999,
        "ms": "observation.ms",
    }
    assert declared <= set(payload), f"sample output lacks declared keys: {declared - set(payload)}"
    return "\n".join(
        [
            "Measurement set:  observation.ms",
            "  Max baseline:   7697 m",
            "Recommended image size: 10066 x 10066 pixels",
            "SKARABINA_ANALYZE_JSON " + json.dumps(payload),
        ]
    )


def test_wrangler_extracts_analyze_outputs(schemas):
    """The wrangler must pull every declared scalar output out of a realistic
    console transcript, and tolerate the extra JSON keys."""
    cab = schemas.cabs["skarabina-analyze"]
    parsed = _parse_json_output_dict(_wrangler_pattern(schemas), _sample_analyze_stdout(schemas))
    for name in _value_outputs(cab):
        assert name in parsed, f"declared output '{name}' is not produced by the wrangler"
    assert parsed["recommended_image_size_pixels"] == 10066
    assert parsed["resolution_arcsec"] == pytest.approx(4.4689)


def test_wrangler_ignores_unrelated_lines(schemas):
    """Ordinary console output must not be mistaken for the JSON payload."""
    pattern = _wrangler_pattern(schemas)
    for line in (
        "Measurement set:  observation.ms",
        "  Max baseline:   7697 m",
        "Recommended image size: 10066 x 10066 pixels",
    ):
        assert re.search(pattern, line) is None, f"wrangler matched unrelated line {line!r}"


def test_demo_pipeline_wires_analyze_outputs(schemas):
    """The shipped demo must show the analyze cab feeding a downstream step."""
    assert EXAMPLE_RECIPE.exists(), f"demo pipeline example missing at {EXAMPLE_RECIPE}"
    demo = OmegaConf.load(EXAMPLE_RECIPE)
    recipe = demo.get("demo-imaging-pipeline")
    assert recipe, "demo pipeline should define a 'demo-imaging-pipeline' recipe"
    steps = recipe.steps

    analyze = steps.get("analyze")
    assert analyze is not None, "demo must contain an 'analyze' step"
    assert analyze.get("cab") == "skarabina-analyze"
    assert analyze["params"].get("json-stdout") is True, (
        "the analyze step must set json-stdout so the scalar outputs are produced"
    )

    # A downstream step must bind one of the scalars the wrangler produces.
    flat = json.dumps(OmegaConf.to_container(steps, resolve=False))
    assert "recommended_image_size_pixels" in flat, (
        "demo must consume recommended_image_size_pixels downstream"
    )
    assert "resolution_arcsec" in flat, "demo must consume resolution_arcsec downstream"


def test_demo_recipe_aliases_are_not_also_declared_as_outputs(schemas):
    """Stimela rejects an alias whose name also appears under inputs/outputs
    ('alias also appears under inputs or outputs').  The `aliases:` section is
    itself the declaration, so there must be no separate `outputs:` entry."""
    recipe = OmegaConf.load(EXAMPLE_RECIPE)["demo-imaging-pipeline"]
    declared = set(recipe.get("inputs") or {}) | set(recipe.get("outputs") or {})
    for name in recipe.get("aliases") or {}:
        assert name not in declared, (
            f"alias '{name}' must not also be declared under inputs/outputs"
        )


def test_demo_uses_no_undefined_cabs(schemas):
    """`echo` is not a stimela built-in (checked against 2.1.4), so the demo
    must define any such cab inline rather than referencing it by bare name."""
    recipe = OmegaConf.load(EXAMPLE_RECIPE)["demo-imaging-pipeline"]
    known = set(schemas.cabs) | {"skarabina", "skarabina-analyze"}
    for step_name, step in recipe.steps.items():
        cab = step.get("cab")
        assert cab is not None, f"step '{step_name}' has no cab"
        if isinstance(cab, str):
            assert cab in known, (
                f"step '{step_name}' references cab '{cab}', which is not defined "
                "by this cargo package and is not a stimela built-in"
            )


def test_demo_steps_are_container_portable(schemas):
    """A cab with no `image` is rejected by container backends ("container
    image not specified by cab"), so every demo step must either use a packaged
    cab (which defines an image) or be a python-flavour cab, which picks up
    stimela's default image."""
    recipe = OmegaConf.load(EXAMPLE_RECIPE)["demo-imaging-pipeline"]
    for step_name, step in recipe.steps.items():
        cab = step.get("cab")
        if not isinstance(cab, dict):
            continue  # packaged cab: the cargo schema supplies the image
        flavour = (cab.get("flavour") or {})
        kind = flavour.get("kind") if isinstance(flavour, dict) else flavour
        assert kind in ("python", "python-code"), (
            f"step '{step_name}' defines an inline cab of flavour {kind!r} with no "
            "image; container backends reject that. Use the python flavour or set image:"
        )


def test_release_versions_are_consistent():
    """AGENTS.md requires the three version files to agree: the root package,
    the cargo package, and the container image tag.  The image tag drops the
    'v' prefix (CI's docker/metadata-action uses type=semver)."""
    root = Path(__file__).resolve().parent.parent.parent
    cargo_dir = root / "cargo"

    def project_version(toml_path):
        m = re.search(r'^version\s*=\s*"([^"]+)"', toml_path.read_text(), re.M)
        assert m, f"no project version found in {toml_path}"
        return m.group(1)

    pyproject_version = project_version(root / "pyproject.toml")
    cargo_version = project_version(cargo_dir / "pyproject.toml")
    base = (cargo_dir / "skarabina_cargo" / "genesis" / "skarabina-cargo-base.yml").read_text()
    image_version = re.search(r"^\s+version:\s*(\S+)", base, re.M).group(1)

    assert pyproject_version == cargo_version == image_version, (
        "version mismatch: pyproject.toml="
        f"{pyproject_version}, cargo/pyproject.toml={cargo_version}, "
        f"image={image_version}"
    )
    assert not image_version.startswith("v"), "image tag must not carry a 'v' prefix"


def test_list_inputs_declare_a_repeat_policy(schemas):
    """Every list-typed input needs a repeat policy, or the cab is unusable.

    scabha's CLI builder raises "list-type parameter '<name>' does not have a
    repeat policy set" when it meets a ``List[...]`` input without one, and that
    error only fires when a recipe actually passes the parameter -- so a schema
    with the omission loads, renders its docs, and passes every other test here
    while being impossible to run.  That is exactly how the ordered ``flag``
    list shipped broken, hence this check.

    ``repeat: repeat`` is the policy matching these cabs: the CLI takes the
    option once per list element.
    """
    checked = 0
    for cab_name, cab in schemas.cabs.items():
        for name, schema in (cab.get("inputs") or {}).items():
            # A Union that merely *admits* a list needs the policy just as
            # much as a bare List[...] does: stimela's emitter keys off the
            # value being a list, and an input like `field`'s
            # Union[str, List[str], None] (skarabina#19) would otherwise
            # render a YAML list as str(list).
            if "List[" not in str(schema.get("dtype", "")):
                continue
            checked += 1
            policies = schema.get("policies") or {}
            assert policies.get("repeat"), (
                f"cab '{cab_name}' input '{name}' is a list type with no repeat"
                " policy; scabha will refuse it at run time"
            )
    assert checked, "no list-typed inputs found -- this test would pass vacuously"


def test_flag_list_accepts_the_documented_yaml_form(schemas):
    """A recipe must be able to write the flagging sequence as a YAML list.

    This is the ergonomic form from the README and the release notes, so it is
    pinned here rather than left implied by the repeat policy."""
    flag = schemas.cabs["skarabina"].inputs["flag"]
    assert str(flag.dtype) == "List[str]"
    # b10d722 removed required: true -- a run may split/summarise without
    # flagging anything -- so the flag list must stay optional.  (The old
    # `is True` assertion here predates that commit and failed on main.)
    assert flag.get("required") is not True
    assert (flag.get("policies") or {}).get("repeat") == "repeat"
    # the documented verbs must be named in the info text a user reads
    info = str(flag.get("info", ""))
    for verb in ("autos", "nan", "clip", "uv-above", "spectral-window", "save:"):
        assert verb in info, f"flag info does not mention '{verb}'"


def test_plotms_cab_is_exposed(schemas):
    """The casaplotms substitute must be packaged, on the skarabina image.

    The meerkat_imaging pipeline's plot steps pass ms/plotfile/overwrite (and
    may pass xaxis/yaxis), so those inputs are the substitution contract; the
    image must be the already-published multi-arch skarabina image, since the
    whole point is having plots on arm64 without casaplotms.
    """
    cab = schemas.cabs.get("skarabina-plotms")
    assert cab is not None, "skarabina-plotms cab missing from the schema"
    assert cab.command == "skarabina-plotms"
    for key in ("ms", "plotfile", "overwrite", "xaxis", "yaxis"):
        assert key in cab.inputs, f"missing input '{key}' in skarabina-plotms"
    assert cab.inputs["ms"].get("required") is True
    assert cab.inputs["plotfile"].get("required") is True
    assert str(cab.inputs["overwrite"].get("dtype")) == "bool"
    assert OmegaConf.to_container(cab.image) == OmegaConf.to_container(
        schemas.cabs["skarabina"].image
    ), "skarabina-plotms must run in the same image as the other cabs"
    assert "outputs" not in cab or not cab.outputs, (
        "skarabina-plotms declares outputs nothing populates"
    )


def test_field_input_is_repeatable(schemas):
    """``--field`` must accept a YAML list and render as repeated options.

    Stage 0's autoflag wants every calibrator field in one run
    (meerkat_imaging#33), and scabha's formula evaluator has no JOIN, so the
    recipe hands the list over for skarabina to join (skarabina#19).  The
    dtype therefore has to admit both spellings, and the repeat policy is what
    makes stimela emit ``--field A --field B`` instead of ``str(list)``.
    """
    field = schemas.cabs["skarabina"].inputs["field"]
    assert str(field.dtype) == "Union[str, List[str], None]"
    assert (field.get("policies") or {}).get("repeat") == "repeat"
    info = str(field.get("info", ""))
    assert "more than once" in info, "the info must document the repeat"
    assert "comma-separated" in info, "the single-string spelling is the documented one"


def test_field_renders_as_repeated_options(schemas):
    """stimela's own emission: a list value becomes one option per element,
    a string value stays the single option every existing recipe sends."""
    from scabha.validate import validate_parameters
    from stimela.kitchen.cab import Cab

    cfg = OmegaConf.to_container(schemas.cabs["skarabina"], resolve=True)
    # The image block is a `_use:` vars template that the config loader
    # resolves in a real run; the argv under test does not involve it, so
    # hand Cab a plain image name it can parse.
    cfg["image"] = "ghcr.io/tmolteno/skarabina:1"
    cab = Cab(**cfg)
    field_schema = cab.inputs["field"]

    # both spellings are legal against the schema a recipe is validated with
    for value in ("J1939", ["J1939", "J2253"]):
        validated = validate_parameters(
            {"field": value}, {"field": field_schema},
            check_unknowns=False, check_required=False,
            check_inputs_exist=False, check_outputs_exist=False)
        assert validated["field"] == value

    assert cab.build_argument_list({"ms": "x.ms", "field": "J1939"}) == [
        "--ms", "x.ms", "--field", "J1939"]
    assert cab.build_argument_list(
        {"ms": "x.ms", "field": ["J1939", "J2253"]}) == [
        "--ms", "x.ms", "--field", "J1939", "--field", "J2253"]
