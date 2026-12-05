"""Every warehouse table a run writes, with its layer and rows (the run's metrics["loaded_tables"],
aria-runner docs/connector-contract.md, "Run metrics"), so Aria knows which tables each
connection writes instead of guessing from their names.

- bronze: the tables the extract loaded, rows as loaded this run (``StreamRows`` counts a Meltano
  tap's record_count metrics per stream; Python loaders pass their load job's output rows);
- silver and gold: the models a dbt step built, read from dbt's own ``run_results.json``
  (``adapter_response.rows_affected``: a created table's row count, a MERGE/INSERT's affected
  rows; null for views and scripts). Nothing here queries BigQuery.

A table's kind is its dataset's layer (``bronze_``, ``silver_``, ``gold_`` + org id). Entries are
added as each step lands, so a run that fails later still lists what it wrote.

This file is the same in every hotel connector package (aria-str-tap is the source); it moves into
aria-connector-sdk once the release train takes SDK changes again. It writes ctx.metrics directly,
which is what ``RunContext.loaded_table`` (aria-connector-sdk 0.1.1) does, so it runs on 0.1.0 too.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

# aria_connector_sdk.LOADED_TABLE_KINDS (0.1.1).
KINDS = ("raw", "reports", "bronze", "silver", "gold")
LAYERS = ("bronze", "silver", "gold")
METRIC = "loaded_tables"


def kind_of(dataset: str | None, default: str = "raw") -> str:
    """The layer a dataset holds: bronze_<org> -> bronze, silver_<org> -> silver, gold_<org> -> gold."""
    prefix = (dataset or "").split("_", 1)[0].lower()
    return prefix if prefix in LAYERS else default


def record(
    ctx: Any,
    table: str,
    *,
    project: str | None,
    dataset: str | None,
    rows: int | None = None,
    kind: str | None = None,
) -> dict[str, Any]:
    """Add one table to ctx.metrics["loaded_tables"]. kind defaults to the dataset's layer."""
    kind = kind or kind_of(dataset)
    if kind not in KINDS:
        raise ValueError(f"kind must be one of {', '.join(KINDS)}")
    entry = {
        "project": project,
        "dataset": dataset,
        "table": table,
        "rows": int(rows) if isinstance(rows, int) and not isinstance(rows, bool) else None,
        "kind": kind,
    }
    ctx.metrics.setdefault(METRIC, []).append(entry)
    return entry


def tables(ctx: Any) -> list[dict[str, Any]]:
    """What this run has reported so far."""
    return list(ctx.metrics.get(METRIC) or [])


class StreamRows:
    """``on_line`` for ``ctx.run_command`` on a Meltano tap -> target run: the rows each stream
    loaded, summed from the tap's ``record_count`` metrics (aria_connector_sdk.progress.Reader
    puts Meltano's untagged counts on the stream that is syncing). ``rows`` is {stream: rows}."""

    def __init__(self, chain: Callable[[str], None] | None = None) -> None:
        from aria_connector_sdk import progress

        self._reader = progress.Reader()
        self._chain = chain
        self.rows: dict[str, int] = {}
        self.seen: list[str] = []

    def __call__(self, text: str) -> None:
        for evt in self._reader.read(text):
            stream = evt.get("stream")
            if not stream:
                continue
            if stream not in self.seen:
                self.seen.append(stream)
            if evt.get("kind") == "stream.records" and isinstance(evt.get("records"), int):
                self.rows[stream] = self.rows.get(stream, 0) + evt["records"]
        if self._chain is not None:
            self._chain(text)

    def rows_for(self, stream: str) -> int | None:
        """Rows the stream loaded; 0 when it synced with no records; None when it never synced."""
        if stream in self.rows:
            return self.rows[stream]
        return 0 if stream in self.seen else None


# --- dbt ------------------------------------------------------------------------------------------


def clear_dbt_results(target_dir: Path | str) -> None:
    """Remove the last dbt command's run_results.json, so a run that fails before writing one is
    never read as this one."""
    (Path(target_dir) / "run_results.json").unlink(missing_ok=True)


def _unquote(part: str) -> str:
    return part.strip().strip("`\"")


def _relation(result: dict[str, Any], nodes: dict[str, Any]) -> tuple[str | None, str, str] | None:
    """(project, dataset, table) a dbt result built: its relation_name, else the manifest node."""
    name = result.get("relation_name")
    if isinstance(name, str) and name:
        parts = [_unquote(p) for p in name.split(".")]
        if len(parts) == 3:
            return parts[0], parts[1], parts[2]
        if len(parts) == 2:
            return None, parts[0], parts[1]
    node = nodes.get(result.get("unique_id") or "") or {}
    if node.get("schema") and (node.get("alias") or node.get("name")):
        return node.get("database"), str(node["schema"]), str(node.get("alias") or node["name"])
    return None


def dbt_results(
    target_dir: Path | str,
    *,
    default_kind: str = "silver",
    project: str | None = None,
) -> list[dict[str, Any]]:
    """The models (and seeds and snapshots) the last dbt command in target_dir built, as
    loaded_tables entries: successful ones only, rows from adapter_response.rows_affected.

    kind: the dataset's layer, else the model's ``bronze``/``silver``/``gold`` tag, else
    default_kind. project: used when dbt doesn't name one."""
    target = Path(target_dir)
    try:
        results = json.loads((target / "run_results.json").read_text())
    except (OSError, ValueError):
        return []
    try:
        nodes = json.loads((target / "manifest.json").read_text()).get("nodes") or {}
    except (OSError, ValueError):
        nodes = {}
    out: list[dict[str, Any]] = []
    for result in results.get("results") or []:
        uid = str(result.get("unique_id") or "")
        if uid.split(".", 1)[0] not in ("model", "seed", "snapshot"):
            continue
        if result.get("status") not in ("success", "pass"):
            continue
        relation = _relation(result, nodes)
        if relation is None:
            continue
        rel_project, dataset, table = relation
        response = result.get("adapter_response") or {}
        rows = response.get("rows_affected")
        tags = [str(t).lower() for t in ((nodes.get(uid) or {}).get("tags") or [])]
        kind = kind_of(dataset, "")
        if not kind:
            kind = next((t for t in tags if t in LAYERS), default_kind)
        out.append(
            {
                "project": rel_project or project,
                "dataset": dataset,
                "table": table,
                "rows": rows if isinstance(rows, int) and not isinstance(rows, bool) else None,
                "kind": kind,
            }
        )
    return out


def record_dbt(
    ctx: Any,
    target_dir: Path | str,
    *,
    default_kind: str = "silver",
    project: str | None = None,
) -> list[dict[str, Any]]:
    """Add the tables the last dbt command built (``dbt_results``) to the run's loaded_tables."""
    entries = dbt_results(target_dir, default_kind=default_kind, project=project)
    for entry in entries:
        record(
            ctx,
            entry["table"],
            project=entry["project"],
            dataset=entry["dataset"],
            rows=entry["rows"],
            kind=entry["kind"],
        )
    return entries


def run_dbt(
    ctx: Any,
    argv: Iterable[str],
    *,
    target_dir: Path | str,
    default_kind: str = "silver",
    project: str | None = None,
    **run_command: Any,
) -> list[dict[str, Any]]:
    """``ctx.run_command(argv, ...)`` for a ``dbt run``/``build``, then report what it built. A
    failed dbt run still reports the models it finished before the error is raised."""
    clear_dbt_results(target_dir)
    try:
        ctx.run_command(list(argv), **run_command)
    finally:
        built = record_dbt(ctx, target_dir, default_kind=default_kind, project=project)
    return built
