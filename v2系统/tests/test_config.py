from copy import deepcopy
from dataclasses import replace
from pathlib import Path

import pytest
import yaml

from metricpilot_v2.config import load_config, validate_config
from metricpilot_v2.errors import ContractError, ErrorCode
from tools.check_demo import read_fixture


ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def raw():
    return yaml.safe_load((ROOT / "configs/demo.yml").read_text())


def test_demo_config_separates_monitor_and_business_directions(raw):
    config = validate_config(raw)
    assert config.dataset.dataset_id == "demo"
    assert config.metrics[0].monitor_direction == "both"
    assert config.metrics[0].business_impact == "higher_is_better"
    assert config.metrics[1].business_impact == "neutral"
    assert config.baseline.window_days == 56 and config.baseline.min_history == 8
    assert config.input_path == ROOT / "tests/fixtures/minimal_observations.csv"


@pytest.mark.parametrize("edit,code", [
    (lambda x: x["dataset"].pop("timezone"), ErrorCode.INVALID_CONFIG),
    (lambda x: x["dataset"].update(timezone="Not/A_Zone"), ErrorCode.INVALID_TIME),
    (lambda x: x["dataset"].update(frequency="1h"), ErrorCode.UNSUPPORTED_FREQUENCY),
    (lambda x: x["dataset"]["field_mapping"].pop("order_count"), ErrorCode.INVALID_CONFIG),
    (lambda x: x["metrics"][1].pop("denominator"), ErrorCode.INVALID_CONFIG),
    (lambda x: x["metrics"][1].update(aggregation="sum"), ErrorCode.INVALID_CONFIG),
    (lambda x: x["metrics"][0].update(kind="snapshot"), ErrorCode.UNSUPPORTED_METRIC),
    (lambda x: x["metrics"][0].update(aggregation="ratio_of_sums"), ErrorCode.INVALID_CONFIG),
    (lambda x: x["metrics"][1].update(metric_id="sales"), ErrorCode.INVALID_CONFIG),
    (lambda x: x["baseline"].update(window_days=49), ErrorCode.INVALID_CONFIG),
    (lambda x: x["baseline"].update(min_history=True), ErrorCode.INVALID_CONFIG),
    (lambda x: x["baseline"].update(absolute_scale_floor=0, relative_scale_floor=0), ErrorCode.INVALID_CONFIG),
    (lambda x: x["dataset"].update(trading_weekdays=[0, 0]), ErrorCode.INVALID_CONFIG),
    (lambda x: x.update(output_directroy="reports/misspelled"), ErrorCode.INVALID_CONFIG),
    (lambda x: x.update(schema_version=True), ErrorCode.INVALID_CONFIG),
])
def test_rejects_missing_conflicting_unsupported_and_misspelled_config(raw, edit, code):
    edit(raw)
    with pytest.raises(ContractError) as error:
        validate_config(raw)
    assert error.value.code is code
    assert error.value.key and error.value.reason


@pytest.mark.parametrize("target", ["../reports", "/tmp/reports"])
def test_rejects_output_traversal_and_absolute_paths(raw, target):
    raw["output_directory"] = target
    with pytest.raises(ContractError) as error:
        validate_config(raw)
    assert error.value.code is ErrorCode.PATH_OUTSIDE_PROJECT


def test_rejects_symlink_escapes_in_both_input_and_output(raw, tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (project / "escape").symlink_to(outside, target_is_directory=True)
    for slot in ("input", "output"):
        value = deepcopy(raw)
        if slot == "input":
            value["dataset"]["source"] = "escape/data.csv"
        else:
            value["output_directory"] = "escape/results"
        with pytest.raises(ContractError, match="PATH_OUTSIDE_PROJECT"):
            validate_config(value, root=project)


def test_paths_and_config_identity_are_independent_of_current_working_directory(raw, tmp_path, monkeypatch):
    before = load_config(ROOT / "configs/demo.yml")
    monkeypatch.chdir(tmp_path)
    after = load_config(ROOT / "configs/demo.yml")
    assert before.input_path == after.input_path
    assert before.output_path == after.output_path
    assert before.config_version == after.config_version
    assert replace(after, root=tmp_path).config_version == before.config_version


def test_output_path_is_rechecked_after_symlink_replacement(raw, tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    config = validate_config(raw, root=project)
    outside = tmp_path / "outside"
    outside.mkdir()
    (project / "reports").symlink_to(outside, target_is_directory=True)
    with pytest.raises(ContractError, match="PATH_OUTSIDE_PROJECT"):
        _ = config.output_path


def test_config_cannot_be_loaded_outside_project(tmp_path):
    path = tmp_path / "outside.yml"
    path.write_text("{}")
    with pytest.raises(ContractError, match="PATH_OUTSIDE_PROJECT"):
        load_config(path, root=tmp_path / "different_project")


@pytest.mark.parametrize("content", [
    "schema_version: 1\nschema_version: 2\n",
    "dataset:\n  timezone: UTC\n  timezone: Europe/London\n",
    "!!python/object/apply:builtins.eval ['1+1']",
    "dataset: [unclosed",
    "- not\n- a\n- mapping\n",
])
def test_yaml_loader_rejects_duplicates_unsafe_tags_and_bad_schema(tmp_path, content):
    path = tmp_path / "bad.yml"
    path.write_text(content)
    with pytest.raises(ContractError) as error:
        load_config(path, root=tmp_path)
    assert error.value.code is ErrorCode.INVALID_CONFIG


def test_renaming_entities_metrics_and_physical_columns_needs_no_code_change(raw, tmp_path):
    original = read_fixture(validate_config(raw))
    changed = deepcopy(raw)
    changed["dataset"]["entities"] = ["store_east", "store_west"]
    changed["metrics"][0]["metric_id"] = "turnover"
    changed["metrics"][1]["metric_id"] = "basket_value"
    changed["dataset"]["field_mapping"]["entity_id"] = "store"
    changed["dataset"]["source"] = "renamed.csv"
    csv = (ROOT / raw["dataset"]["source"]).read_text()
    for before, after in [("entity_id", "store"), ("market_a", "store_east"),
                          ("market_b", "store_west"), ("avg_ticket", "basket_value"), (",sales,", ",turnover,")]:
        csv = csv.replace(before, after)
    (tmp_path / "renamed.csv").write_text(csv)
    renamed = read_fixture(validate_config(changed, root=tmp_path))
    assert [row.value for row in renamed] == [row.value for row in original]
    assert {row.metric_id for row in renamed} == {"turnover", "basket_value"}
    assert {row.entity_id for row in renamed} == {"store_east", "store_west"}


def test_config_copies_nested_input_mappings_instead_of_retaining_mutable_aliases(raw):
    config = validate_config(raw)
    version = config.config_version
    raw["dataset"]["field_mapping"]["value"] = "tampered"
    raw["dataset"]["entities"].append("extra_entity")
    assert config.dataset.field_mapping["value"] == "value"
    assert config.dataset.entities == ("market_a", "market_b")
    assert config.config_version == version
    with pytest.raises(TypeError):
        config.dataset.field_mapping["value"] = "mutated"
