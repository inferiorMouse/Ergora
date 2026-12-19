import json
import subprocess
import sys
from copy import deepcopy

import pytest
from jsonschema import Draft7Validator, Draft202012Validator, validators
from jsonschema.exceptions import SchemaError
from referencing import Registry, Resource

import ergora.configuration.bindings as bindings
import ergora.configuration.projects as projects
import ergora.improvement.evaluation as evaluation
from ergora.configuration import catalog as components
from ergora.configuration import validation as contracts
from ergora.definitions import agents as agent_definitions
from ergora.storage.state import State

_DRAFT_2020_12 = "https://json-schema.org/draft/2020-12/schema"


def test_shipped_schemas_are_valid_and_validation_does_not_supply_defaults():
    for component in components.COMPONENTS.values():
        contracts.StrictValidator.check_schema(component["configuration"])
    for schema in (contracts.EVALUATION_MANIFEST, contracts.EVALUATION_RESULT, agent_definitions.result_schema(["review"], True)):
        contracts.StrictValidator.check_schema(schema)
    binding = {"tool": "mini-swe-agent", "model": "provider/model"}
    before = deepcopy(binding)
    bindings.validate_binding("implementer", binding)
    assert binding == before and "step_limit" not in binding


@pytest.mark.parametrize(
    "pattern,matching,nonmatching",
    [
        (r"^[a-zA-Z0-9._-]+$", "run-1", "run-1\n"),
        (r"^(a|b)$", "b", "b\n"),
        (r"a$|^b", "b\n", "a\n"),
        (r"cost\$", "a cost$ remains\n", "cost\n"),
        (r"^\\$", "\\", "\\\n"),
        (r"^\\\$$", "\\$", "\\$\n"),
        (r"^[$]$", "$", "$\n"),
        (r"^[\]$]+$", "]$", "]$\n"),
        (r"^[^]$]+$", "abc", "a$b"),
        (r"^[]$]+$", "]$", "]$\n"),
        (r"^[\\$]+$", "\\$", "\\$\n"),
        (r"(?m)^float32$", "header\nfloat32\n", "float32x\n"),
        (r"(?m:^a$)\nb$", "a\nb", "a\nb\n"),
        (r"(?m)^(?-m:a$)|^b$", "b\n", "a\n"),
        ("(?x)^float32 # [ $\n$ # ]", "float32", "float32\n"),
        ("(?x:^float32 # [ $\n)$", "float32", "float32\n"),
        (r"(?x)^(?-x:#)[$#]\#$", "#$#", "#$#\n"),
        (r"^(?# [ $)float32$", "float32", "float32\n"),
    ],
)
def test_pattern_uses_ecma_end_anchor(pattern: str, matching: str, nonmatching: str):
    schema = {"pattern": pattern}
    validator = contracts.StrictValidator(schema)
    assert validator.is_valid(matching)
    assert validator.is_valid(42)
    error, = validator.iter_errors(nonmatching)
    assert error.message == f"{nonmatching!r} does not match {pattern!r}"
    assert error.schema == schema == {"pattern": pattern}
    assert error.validator_value == pattern


def test_schema_rejects_non_string_pattern():
    with pytest.raises(SchemaError):
        contracts.StrictValidator.check_schema({"pattern": 42})


@pytest.mark.parametrize("dialect", [_DRAFT_2020_12, _DRAFT_2020_12.replace("https:", "http:")])
def test_nested_2020_12_schema_keeps_strict_validation(dialect: str):
    schema = {"properties": {"config": {"$schema": dialect, "properties": {
        "precision": {"pattern": "^float32$"}, "size": {"type": "number"},
    }}}}
    validator = contracts.StrictValidator(schema)
    assert validator.is_valid({"config": {"precision": "float32", "size": 32}})
    for key, value, expected_keyword in [("precision", "float32\n", "pattern"), ("size", float("inf"), "type")]:
        error, = validator.iter_errors({"config": {key: value}})
        assert list(error.path) == ["config", key]
        assert error.validator == expected_keyword


@pytest.mark.parametrize("keyword", ["$ref", "$dynamicRef"])
def test_external_2020_12_reference_keeps_strict_validation(keyword: str):
    uri = "https://example.com/config"
    target = {"$schema": _DRAFT_2020_12, "$id": uri, "$dynamicAnchor": "config", "properties": {
        "precision": {"pattern": "^float32$"}, "size": {"type": "number"},
    }}
    registry = Registry().with_resource(uri, Resource.from_contents(target))
    ref = uri if keyword == "$ref" else f"{uri}#config"
    validator = contracts.StrictValidator({keyword: ref}, registry=registry)
    assert validator.is_valid({"precision": "float32", "size": 32})
    errors = list(validator.iter_errors({"precision": "float32\n", "size": float("inf")}))
    assert {tuple(error.path): error.validator for error in errors} == {
        ("precision",): "pattern", ("size",): "type",
    }


def test_strict_validator_preserves_other_dialects_and_stock_lookup():
    schema = {"properties": {"value": {"$schema": Draft7Validator.META_SCHEMA["$id"], "type": "integer"}}}
    assert contracts.StrictValidator(schema).is_valid({"value": 1.0})
    assert validators.validator_for({"$schema": _DRAFT_2020_12}) is Draft202012Validator


def test_pattern_properties_uses_ecma_end_anchor():
    pattern = "^key$"
    validator = contracts.StrictValidator({"patternProperties": {pattern: {"type": "integer"}}})
    assert validator.is_valid({"key": 1, "key\n": "unmatched"})
    error, = validator.iter_errors({"key": "wrong type"})
    assert list(error.path) == ["key"]
    assert list(error.schema_path) == ["patternProperties", pattern, "type"]


@pytest.mark.parametrize("keyword", ["additionalProperties", "unevaluatedProperties"])
def test_closed_properties_use_ecma_end_anchor(keyword: str):
    pattern = "^key$"
    schema = {"properties": {"fixed": True}, "patternProperties": {pattern: True}, keyword: False}
    validator = contracts.StrictValidator(schema)
    assert validator.is_valid({"key": 1, "fixed": None})
    error, = validator.iter_errors({"key\n": 1})
    assert error.validator == keyword
    assert repr("key\n") in error.message
    assert error.schema == schema
    if keyword == "additionalProperties":
        assert repr(pattern) in error.message


@pytest.mark.parametrize("keyword", ["additionalProperties", "unevaluatedProperties"])
def test_unmatched_properties_use_the_applicable_value_schema(keyword: str):
    schema = {"patternProperties": {"^key$": {"type": "integer"}}, keyword: {"type": "boolean"}}
    validator = contracts.StrictValidator(schema)
    assert validator.is_valid({"key": 1, "key\n": True})
    assert not validator.is_valid({"key": 1, "key\n": 2})
    assert not validator.is_valid({"key": True})


def test_unevaluated_properties_reports_each_invalid_key_once():
    schema = {"unevaluatedProperties": {"required": ["first", "second"]}}
    error, = contracts.StrictValidator(schema).iter_errors({"extra": {}})
    assert error.validator == "unevaluatedProperties"
    assert error.message == (
        "Unevaluated properties are not valid under the given schema ('extra' was unevaluated and invalid)"
    )


def test_additional_properties_skips_explicit_and_pattern_matches():
    schema = {
        "properties": {"fixed": True},
        "patternProperties": {"^key$": True},
        "additionalProperties": {"$ref": "#/$defs/unused"},
        "unevaluatedProperties": False,
    }
    assert contracts.StrictValidator(schema).is_valid({"fixed": 1, "key": 2})


def test_ambiguous_one_of_leaves_properties_unevaluated():
    schema = {"oneOf": [{"properties": {"first": True}}, {"properties": {"second": True}}],
              "unevaluatedProperties": False}
    errors = list(contracts.StrictValidator(schema).iter_errors({"first": 1, "second": 2}))
    assert [error.validator for error in errors] == ["oneOf", "unevaluatedProperties"]
    assert errors[1].message == "Unevaluated properties are not allowed ('first', 'second' were unexpected)"


def test_referenced_unevaluated_properties_annotates_valid_keys():
    schema = {"$defs": {"child": {"unevaluatedProperties": {"type": "integer"}}},
              "$ref": "#/$defs/child", "unevaluatedProperties": False}
    assert contracts.StrictValidator(schema).is_valid({"extra": 1})


@pytest.mark.parametrize("applicator", ["allOf", "if"])
def test_unevaluated_properties_resolve_refs_in_nested_id_scope(applicator: str):
    branch = {"$id": "profiles/branch", "$ref": "fields"}
    schema = {
        "$id": "https://example.com/root",
        "$defs": {"fields": {"$id": "profiles/fields", "patternProperties": {"^key$": True}}},
        applicator: [branch] if applicator == "allOf" else branch,
        "unevaluatedProperties": False,
    }
    validator = contracts.StrictValidator(schema)
    assert validator.is_valid({"key": 1})
    error, = validator.iter_errors({"key\n": 1})
    assert error.validator == "unevaluatedProperties"


@pytest.mark.parametrize(("keyword", "ref"), [("$ref", "#"), ("$dynamicRef", "#node")])
def test_unevaluated_properties_stops_at_reference_cycles(keyword: str, ref: str):
    schema = {"unevaluatedProperties": False, "$dynamicAnchor": "node", keyword: ref}
    # Read the unevaluatedProperties result before jsonschema applies the reference itself.
    error = next(contracts.StrictValidator(schema).iter_errors({"extra": 1}))
    assert error.validator == "unevaluatedProperties"
    assert error.message == "Unevaluated properties are not allowed ('extra' was unexpected)"


def test_empty_pattern_counts_as_a_match_in_a_closed_object():
    schema = {"patternProperties": {"": True}, "additionalProperties": False}
    assert contracts.StrictValidator(schema).is_valid({"key\n": 1})


@pytest.mark.parametrize("applicator", ["allOf", "anyOf", "oneOf", "dependentSchemas", "then", "else", "$ref", "$dynamicRef"])
def test_unevaluated_properties_uses_ecma_end_anchor_in_applicators(applicator: str):
    matching = {"patternProperties": {"^key$": True}}
    applications = {
        "allOf": {"allOf": [matching]},
        "anyOf": {"anyOf": [matching, {"required": ["other"]}]},
        "oneOf": {"oneOf": [matching, {"required": ["other"]}]},
        "dependentSchemas": {"dependentSchemas": {"tag": matching}},
        "then": {"if": {"required": ["tag"]}, "then": matching},
        "else": {"if": {"required": ["other"]}, "else": matching},
        "$ref": {"$defs": {"match": matching}, "$ref": "#/$defs/match"},
        "$dynamicRef": {"$defs": {"match": {"$dynamicAnchor": "match", **matching}}, "$dynamicRef": "#match"},
    }
    schema = {"properties": {"tag": True}, "unevaluatedProperties": False, **applications[applicator]}
    validator = contracts.StrictValidator(schema)
    assert validator.is_valid({"tag": True, "key": 1})
    error, = validator.iter_errors({"tag": True, "key\n": 1})
    assert error.validator == "unevaluatedProperties"


@pytest.mark.parametrize("value,accepted", [(1, True), (1000, True), (1.0, False), (True, False), (0, False),
                                          (1001, False), (10 ** 1000, False), (-10 ** 1000, False)])
def test_binding_keeps_python_strict_integer_limits(value, accepted):
    binding = {"tool": "mini-swe-agent", "model": "p/m", "step_limit": value}
    if accepted:
        bindings.validate_binding("implementer", binding)
    else:
        with pytest.raises(ValueError, match=r"/step_limit:"):
            bindings.validate_binding("implementer", binding)


@pytest.mark.parametrize("value", [True, "3", 0, -1, 100.01, float("nan"), float("inf"), -float("inf")])
def test_binding_rejects_non_numeric_nonfinite_and_out_of_budget_values(value):
    with pytest.raises(ValueError, match=r"/cost_limit:"):
        bindings.validate_binding("implementer", {"tool": "mini-swe-agent", "model": "p/m", "cost_limit": value})


def test_structured_results_keep_strict_fields_and_show_json_pointer():
    schema = agent_definitions.result_schema(["review/report~v1"], True)
    valid = {"summary": "审查结果", "artifacts": {"review/report~v1": "证据"}, "decision": "approve"}
    before = deepcopy(valid)
    assert agent_definitions.validate_result(valid, schema) is valid and valid == before
    invalid = [
        ({**valid, "unexpected": "field"}, "/"),
        ({**valid, "summary": " \n\t"}, "/summary"),
        ({**valid, "artifacts": {"review/report~v1": " "}}, "/artifacts/review~1report~0v1"),
        ({**valid, "decision": "pass"}, "/decision"),
    ]
    for result, path in invalid:
        with pytest.raises(ValueError) as error:
            agent_definitions.validate_result(result, schema)
        assert f"at {path}:" in str(error.value)
    result = {"score": 0.5, "cost": 0, "passed": True, "feedback": "", "upstream_metadata": {"kept": True}}
    contracts.validate(result, contracts.EVALUATION_RESULT, "Evaluator result")
    for field, value in [("score", True), ("score", float("nan")), ("score", 1.1), ("cost", float("inf")),
                         ("cost", -1), ("cost", 10 ** 1000), ("passed", 1), ("feedback", None)]:
        with pytest.raises(ValueError, match=f"/{field}:"):
            contracts.validate({**result, field: value}, contracts.EVALUATION_RESULT, "Evaluator result")


def test_unevaluable_result_requires_explicit_cost_and_excludes_scoring():
    result = {"outcome": "unevaluable", "cost": None, "feedback": "No usable result"}
    for cost in (None, 0, .25):
        contracts.validate({**result, "cost": cost}, contracts.EVALUATION_RESULT, "Evaluator result")
    for invalid in (
        {"outcome": "unevaluable", "feedback": "No cost field"},
        {**result, "outcome": "failed"},
        {**result, "score": 0},
        {**result, "passed": False},
        {**result, "upstream_metadata": {}},
        {**result, "cost": True},
        {**result, "cost": -1},
        {**result, "cost": float("nan")},
        {**result, "cost": float("inf")},
        {**result, "cost": 10 ** 1000},
        {"score": 0, "passed": False, "cost": None, "feedback": "Wrong answer"},
    ):
        with pytest.raises(ValueError, match="Evaluator result"):
            contracts.validate(invalid, contracts.EVALUATION_RESULT, "Evaluator result")


@pytest.fixture
def contract_project(tmp_path):
    repo = tmp_path / "repo"
    subprocess.run(["git", "init", str(repo)], capture_output=True, check=True)
    state = State(tmp_path / "data")
    projects.create(state, "schema-demo", repo)
    scorer = repo / "evaluate.py"
    scorer.write_text('print(\'{"score": 0.5, "cost": 0, "passed": true, "feedback": "fixture"}\')\n', encoding="utf-8")
    manifest = {"schema_version": 1, "evaluator_argv": [sys.executable, str(scorer)], "evaluator_files": [str(scorer)],
                "timeout_seconds": 5, "minimum_gain": 0, "max_reported_cost": 1,
                "cases": [{"id": split, "split": split, "input": {"request": f"比较 {split} 结果"}} for split in ("train", "validation", "holdout")]}
    return state, manifest


def test_manifest_versions_and_domain_rules_survive_structural_validation(contract_project):
    state, manifest = contract_project
    saved = evaluation.register(state, "schema-demo", {**manifest, "schema_version": 1})
    assert type(saved["manifest"]["schema_version"]) is int and saved["manifest"]["schema_version"] == 1
    for changes, expected_path in [({"schema_version": 1.0}, "/schema_version"),
                                    ({"schema_version": True}, "/schema_version"),
                                    ({"schema_version": 2}, "/schema_version"), ({"unexpected": True}, "/"),
                                    ({"timeout_seconds": True}, "/timeout_seconds"),
                                    ({"timeout_seconds": 5.0}, "/timeout_seconds"),
                                    ({"timeout_seconds": 10 ** 1000}, "/timeout_seconds"),
                                    ({"timeout_seconds": -10 ** 1000}, "/timeout_seconds"),
                                    ({"minimum_gain": float("nan")}, "/minimum_gain")]:
        with pytest.raises(ValueError) as error:
            evaluation.register(state, "schema-demo", {**manifest, **changes})
        assert f"at {expected_path}:" in str(error.value)
    for cases in [
        [{**case, "id": "duplicate"} for case in manifest["cases"]],
        [{**case, "split": "train"} for case in manifest["cases"]],
        [{**case, "id": "unsafe\n"} for case in manifest["cases"]],
    ]:
        with pytest.raises(ValueError):
            evaluation.register(state, "schema-demo", {**manifest, "cases": cases})


def test_cli_and_web_share_binding_and_evaluation_decisions_with_utf8_bom(contract_project, tmp_path):
    pytest.importorskip("fastapi")
    pytest.importorskip("httpx")
    from fastapi.testclient import TestClient

    from ergora.interfaces.http.web import create_app

    state, manifest = contract_project
    headers = {"Origin": "http://127.0.0.1:8977", "X-Ergora-Request": "1"}

    def cli(arguments):
        return subprocess.run([sys.executable, "-m", "ergora", "--home", str(state.root), *arguments],
                              capture_output=True, text=True, encoding="utf-8", timeout=10)

    with TestClient(create_app(state.root), base_url="http://127.0.0.1:8977", headers=headers) as client:
        binding_path = tmp_path / "binding.json"
        bindings = [
            ({"tool": "codex", "model": "模型/版本"}, True),
            ({"tool": "codex", "model": " "}, False),
            ({"tool": "codex", "unknown": "field"}, False),
            ({"tool": "command", "argv": ["bad\0argument"]}, False),
            ({"tool": "mini-swe-agent", "model": "p/m", "step_limit": 5.0}, False),
            ({"tool": "mini-swe-agent", "model": "p/m", "step_limit": 5}, True),
        ]
        for binding, accepted in bindings:
            binding_path.write_text(json.dumps(binding, ensure_ascii=False), encoding="utf-8-sig")
            result = cli(["project", "bind", "schema-demo", "implementer", "--binding", str(binding_path),
                          "--revision", str(state.project("schema-demo")["revision"])])
            response = client.put("/api/projects/schema-demo/bindings/implementer", json={
                "binding": binding, "revision": state.project("schema-demo")["revision"]})
            assert (result.returncode == 0) == accepted
            assert (response.status_code == 200) == accepted
            if accepted:
                assert json.loads(result.stdout)["bindings"]["implementer"] == response.json()["bindings"]["implementer"] == binding
            else:
                assert response.json()["error"] in result.stderr
        manifest_path = tmp_path / "evaluation.json"
        for changes, accepted in [({}, True), ({"schema_version": True}, False), ({"schema_version": 1.0}, False),
                                   ({"schema_version": 2}, False),
                                   ({"extra": "field"}, False), ({"timeout_seconds": 5.0}, False)]:
            value = {**manifest, **changes}
            manifest_path.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8-sig")
            result = cli(["workflow", "plumbing", "evaluation", "register", "schema-demo", str(manifest_path)])
            response = client.post("/api/projects/schema-demo/evaluations/suites", json=value)
            assert (result.returncode == 0) == accepted
            assert (response.status_code == 200) == accepted
            if accepted:
                assert json.loads(result.stdout)["digest"] == response.json()["digest"]
            else:
                assert response.json()["error"] in result.stderr
        before = state.project("schema-demo")
        binding_path.write_bytes(b'{"tool":"codex","model":"\xff"}')
        rejected = cli(["project", "bind", "schema-demo", "implementer", "--binding", str(binding_path),
                        "--revision", str(before["revision"])])
        assert rejected.returncode == 2 and "utf-8" in rejected.stderr.lower()
        assert state.project("schema-demo") == before
