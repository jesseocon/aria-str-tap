"""The run's loaded_tables: bronze loads with rows, then the silver and gold models dbt built."""

from __future__ import annotations

import json
import logging
from pathlib import Path

import pytest
from aria_connector_sdk.sdk import CommandFailed, RunContext

from str_connector import loaded_tables

# Real lines from an STR run (2026-12-04): Meltano drops the metric's stream tag.
EXTRACT_LINES = [
    "2026-12-04T04:18:38.242954Z [info     ] tap-str      Beginning sync of 'comp_set_members' in full_table mode",
    "2026-12-04T04:19:27.472346Z [info     ] tap-str      METRIC                         metric_name=record_count metric_value=6",
    "2026-12-04T04:19:27.472563Z [info     ] tap-str      Beginning sync of 'comp_set_response' in full_table mode",
    "2026-12-04T04:19:38.585571Z [info     ] tap-str      METRIC                         metric_name=record_count metric_value=900",
    "2026-12-04T04:19:38.585820Z [info     ] tap-str      Beginning sync of 'str_series' in full_table mode",
    "2026-12-04T04:20:38.792828Z [info     ] tap-str      METRIC                         metric_name=record_count metric_value=57364",
    "2026-12-04T04:20:38.793430Z [info     ] target-bigquery METRIC                         metric_name=record_count metric_value=57364",
    "2026-12-04T04:21:45.495068Z [info     ] tap-str      METRIC                         metric_name=record_count metric_value=105800",
]


def _ctx(tmp_path: Path, **config: object) -> RunContext:
    return RunContext(
        run_id="r1",
        org_id="org",
        connection_id="c1",
        connector_key="str",
        config={"org_id": "42", "property_id": "1514908", "development_property_id": "p1", **config},
        params={},
        state={},
        work_dir=tmp_path,
        session_path=None,
        logger=logging.getLogger("test"),
        secret_env={"TAP_STR_USERNAME": "u", "TAP_STR_PASSWORD": "p"},
        auth_option="direct",
    )


def run_results(target: Path, *models: tuple[str, str, int | None, str], manifest: bool = True) -> None:
    """dbt's run_results.json (and manifest.json) for models (relation, status, rows, tag)."""
    target.mkdir(parents=True, exist_ok=True)
    results, nodes = [], {}
    for relation, status, rows, tag in models:
        project, dataset, table = relation.split(".")
        uid = f"model.str.{table}"
        response = {"_message": "CREATE TABLE", "code": "CREATE TABLE"}
        if rows is not None:
            response["rows_affected"] = rows
        results.append(
            {
                "unique_id": uid,
                "status": status,
                "adapter_response": response,
                "relation_name": f"`{project}`.`{dataset}`.`{table}`",
            }
        )
        nodes[uid] = {"database": project, "schema": dataset, "alias": table, "name": table, "tags": [tag]}
    results.append({"unique_id": "test.str.not_null", "status": "pass", "adapter_response": {}})
    (target / "run_results.json").write_text(json.dumps({"results": results}))
    if manifest:
        (target / "manifest.json").write_text(json.dumps({"nodes": nodes}))


def test_kind_is_the_dataset_layer() -> None:
    assert loaded_tables.kind_of("bronze_42") == "bronze"
    assert loaded_tables.kind_of("silver_42") == "silver"
    assert loaded_tables.kind_of("gold_42") == "gold"
    assert loaded_tables.kind_of("reports_42") == "raw"
    assert loaded_tables.kind_of(None, "silver") == "silver"


def test_record_refuses_an_unknown_kind(tmp_path) -> None:
    ctx = _ctx(tmp_path)
    with pytest.raises(ValueError, match="kind must be one of"):
        loaded_tables.record(ctx, "t", project="p", dataset="d", kind="platinum")


def test_stream_rows_sum_the_taps_counts_per_stream() -> None:
    rows = loaded_tables.StreamRows()
    for line in EXTRACT_LINES:
        rows(line)
    assert rows.rows == {"comp_set_members": 6, "comp_set_response": 900, "str_series": 163164}
    assert rows.rows_for("str_series") == 163164
    assert rows.rows_for("never_synced") is None


def test_a_stream_with_no_records_loaded_zero_rows() -> None:
    rows = loaded_tables.StreamRows()
    rows("2026-12-04T04:18:38Z [info     ] tap-str      Beginning sync of 'comp_set_members' in full_table mode")
    assert rows.rows_for("comp_set_members") == 0


def test_dbt_results_are_the_built_models_with_rows(tmp_path) -> None:
    run_results(
        tmp_path,
        ("hospitalityops-dev.silver_42.mlt_str__series_p1", "success", 248800, "silver"),
        ("hospitalityops-dev.gold_42.mlt_mart__benchmark__daily_p1", "success", 698, "gold"),
        ("hospitalityops-dev.silver_42.a_view", "success", None, "silver"),
        ("hospitalityops-dev.gold_42.mlt_mart__benchmark__week_p1", "error", None, "gold"),
    )
    assert loaded_tables.dbt_results(tmp_path) == [
        {"project": "hospitalityops-dev", "dataset": "silver_42", "table": "mlt_str__series_p1", "rows": 248800, "kind": "silver"},
        {"project": "hospitalityops-dev", "dataset": "gold_42", "table": "mlt_mart__benchmark__daily_p1", "rows": 698, "kind": "gold"},
        {"project": "hospitalityops-dev", "dataset": "silver_42", "table": "a_view", "rows": None, "kind": "silver"},
    ]


def test_dbt_results_fall_back_to_the_manifest_and_tags(tmp_path) -> None:
    run_results(tmp_path, ("proj.reports_42.t1", "success", 5, "gold"))
    data = json.loads((tmp_path / "run_results.json").read_text())
    for result in data["results"]:
        result.pop("relation_name", None)
    (tmp_path / "run_results.json").write_text(json.dumps(data))
    assert loaded_tables.dbt_results(tmp_path) == [
        {"project": "proj", "dataset": "reports_42", "table": "t1", "rows": 5, "kind": "gold"}
    ]


def test_no_run_results_reports_nothing(tmp_path) -> None:
    assert loaded_tables.dbt_results(tmp_path) == []


def test_a_failed_dbt_run_still_reports_what_it_built(tmp_path) -> None:
    ctx = _ctx(tmp_path)
    target = tmp_path / "target"
    run_results(target, ("old.silver_1.stale", "success", 1, "silver"))

    def failing(_argv, **_kw):
        # dbt wrote one model, then failed on the next.
        run_results(
            target,
            ("p.silver_42.built", "success", 3, "silver"),
            ("p.gold_42.broken", "error", None, "gold"),
        )
        raise CommandFailed(["dbt"], 1, [])

    ctx.run_command = failing  # type: ignore[method-assign]
    with pytest.raises(CommandFailed):
        loaded_tables.run_dbt(ctx, ["dbt", "run"], target_dir=target)
    assert loaded_tables.tables(ctx) == [
        {"project": "p", "dataset": "silver_42", "table": "built", "rows": 3, "kind": "silver"}
    ]


def test_a_dbt_run_that_writes_no_results_never_reports_the_last_ones(tmp_path) -> None:
    ctx = _ctx(tmp_path)
    run_results(tmp_path, ("old.silver_1.stale", "success", 1, "silver"))
    ctx.run_command = lambda _argv, **_kw: 0  # type: ignore[method-assign]
    assert loaded_tables.run_dbt(ctx, ["dbt", "run"], target_dir=tmp_path) == []
    assert loaded_tables.tables(ctx) == []


def _fake_meltano(tmp_path: Path, environments_built: dict[str, str]):
    """run_command that prints what each step would and writes dbt's run_results."""

    def run_command(argv, **kw):
        step, on_line = kw.get("step"), kw.get("on_line")
        if step == "extract":
            for line in EXTRACT_LINES:
                on_line(line)
        elif step == "copy":
            spec = json.loads(argv[-1])
            for i, table in enumerate(spec["tables"]):
                on_line(
                    f"2026-12-04T04:29:00Z [info     ] meltano      04:29:00  copied bronze "
                    f"{spec['source_project']}.{spec['dataset']}.{table} -> {spec['dest_project']} rows={10 + i}"
                )
        elif step == "transform":
            env = kw["env"]
            project = env["DBT_BIGQUERY_PROJECT"]
            prop = json.loads(argv[-1])["property_id"]
            environments_built[project] = prop
            run_results(
                Path(env["DBT_TARGET_PATH"]),
                (f"{project}.silver_42.mlt_str__series_{prop}", "success", 248800, "silver"),
                (f"{project}.gold_42.mlt_mart__benchmark__daily_{prop}", "success", 698, "gold"),
            )
        return 0

    return run_command


def test_str_run_reports_bronze_then_silver_and_gold(tmp_path, monkeypatch) -> None:
    from str_connector.runtime import StrConnector

    monkeypatch.setenv("STR_PROJECT_ROOT", str(tmp_path))
    ctx = _ctx(tmp_path)
    ctx.run_command = _fake_meltano(tmp_path, {})  # type: ignore[method-assign]
    StrConnector().run(ctx)

    assert loaded_tables.tables(ctx) == [
        {"project": "hospitalityops-dev", "dataset": "bronze_42", "table": "mlt_str__str_series_1514908", "rows": 163164, "kind": "bronze"},
        {"project": "hospitalityops-dev", "dataset": "bronze_42", "table": "mlt_str__comp_set_members_1514908", "rows": 6, "kind": "bronze"},
        {"project": "hospitalityops-dev", "dataset": "bronze_42", "table": "mlt_str__comp_set_response_1514908", "rows": 900, "kind": "bronze"},
        {"project": "hospitalityops-dev", "dataset": "silver_42", "table": "mlt_str__series_p1", "rows": 248800, "kind": "silver"},
        {"project": "hospitalityops-dev", "dataset": "gold_42", "table": "mlt_mart__benchmark__daily_p1", "rows": 698, "kind": "gold"},
    ]


def test_str_run_into_both_warehouses_reports_each_projects_tables(tmp_path, monkeypatch) -> None:
    from str_connector.runtime import StrConnector

    monkeypatch.setenv("STR_PROJECT_ROOT", str(tmp_path))
    ctx = _ctx(tmp_path, environments=["production", "development"], production_property_id="p2")
    ctx.run_command = _fake_meltano(tmp_path, {})  # type: ignore[method-assign]
    StrConnector().run(ctx)

    got = {(t["project"], t["dataset"], t["table"]): (t["rows"], t["kind"]) for t in loaded_tables.tables(ctx)}
    assert got == {
        ("hospitalityops-dev", "bronze_42", "mlt_str__str_series_1514908"): (163164, "bronze"),
        ("hospitalityops-dev", "bronze_42", "mlt_str__comp_set_members_1514908"): (6, "bronze"),
        ("hospitalityops-dev", "bronze_42", "mlt_str__comp_set_response_1514908"): (900, "bronze"),
        ("hospitalityops", "bronze_42", "mlt_str__str_series_1514908"): (10, "bronze"),
        ("hospitalityops", "bronze_42", "mlt_str__comp_set_members_1514908"): (11, "bronze"),
        ("hospitalityops", "bronze_42", "mlt_str__comp_set_response_1514908"): (12, "bronze"),
        ("hospitalityops-dev", "silver_42", "mlt_str__series_p1"): (248800, "silver"),
        ("hospitalityops-dev", "gold_42", "mlt_mart__benchmark__daily_p1"): (698, "gold"),
        ("hospitalityops", "silver_42", "mlt_str__series_p2"): (248800, "silver"),
        ("hospitalityops", "gold_42", "mlt_mart__benchmark__daily_p2"): (698, "gold"),
    }
    assert len(loaded_tables.tables(ctx)) == len(got)
