"""Run tap-str into BigQuery, then dbt, from a console connection."""

from __future__ import annotations

import json
import logging
import os
import re
from pathlib import Path
from typing import Any

from aria_connector_sdk.sdk import LoginHandoff, ReauthRequired, RunContext, RunResult

from str_connector import loaded_tables
from str_connector.manifest import ENVIRONMENTS, KEY, STREAMS, manifest

DEV_PROJECT = "hospitalityops-dev"
PROD_PROJECT = "hospitalityops"


def project_root() -> Path:
    configured = os.environ.get("STR_PROJECT_ROOT")
    if configured:
        return Path(configured)
    for candidate in Path(__file__).resolve().parents:
        if (candidate / "packages" / "tap-str").is_dir() and (candidate / "meltano.yml").is_file():
            return candidate
    raise FileNotFoundError("aria-str-tap not found; set STR_PROJECT_ROOT")


def _bigquery_auth(env: dict[str, str]) -> None:
    """Use a key file when one is configured. Otherwise use application default credentials."""
    keyfile = env.get("DBT_BIGQUERY_KEYFILE") or env.get("TARGET_BIGQUERY_CREDENTIALS_PATH") or ""
    if keyfile and Path(keyfile).is_file():
        env["DBT_BIGQUERY_KEYFILE"] = keyfile
        env["TARGET_BIGQUERY_CREDENTIALS_PATH"] = keyfile
        env["DBT_BIGQUERY_AUTH_METHOD"] = "service-account"
        return
    env.pop("DBT_BIGQUERY_KEYFILE", None)
    env.pop("TARGET_BIGQUERY_CREDENTIALS_PATH", None)
    env["DBT_BIGQUERY_AUTH_METHOD"] = "oauth"


PORTAL_SECRETS = ("TAP_STR_PORTAL_USERNAME", "TAP_STR_PORTAL_PASSWORD", "TAP_STR_PORTAL_TOTP_SECRET")
WYNDHAM_SETTINGS = ("TAP_STR_OKTA_USERNAME", "TAP_STR_CODE_ADDRESS")
# Ways in whose sessions a login chain hands from run to run (tap_str.tap.CHAINED_PATHS).
CHAINED_PATHS = ("direct", "wyndham_community")


def selected_streams(config: dict[str, Any]) -> list[str]:
    """The connection's streams; all of them when none apply (e.g. a retired ``daily``)."""
    chosen = [s for s in config.get("streams") or [] if s in STREAMS]
    return chosen or list(STREAMS)


DBT_SELECTOR = "tag:str"
# copy_bronze_tables' line for each table it copied into production (rows from the copy's metadata).
COPIED_RE = re.compile(r"copied bronze [\w-]+\.(?P<dataset>\w+)\.(?P<table>\w+) -> (?P<project>[\w-]+) rows=(?P<rows>\d+)")


def dbt_target(root: Path) -> Path:
    """Where dbt writes run_results.json: Meltano's dbt-bigquery target_path (its default, set
    explicitly on each dbt command as DBT_TARGET_PATH)."""
    return root / ".meltano" / "transformers" / "dbt" / "target"


class CopiedTables:
    """on_line for the bronze copy: {table: (project, dataset, rows)} for each table copied."""

    def __init__(self) -> None:
        self.copied: dict[str, tuple[str, str, int]] = {}

    def __call__(self, text: str) -> None:
        match = COPIED_RE.search(text)
        if match:
            self.copied[match["table"]] = (match["project"], match["dataset"], int(match["rows"]))


def table_name(stream: str, costar_property_id: str) -> str:
    return f"mlt_str__{stream}_{costar_property_id}"


def tap_env(ctx: RunContext, root: Path, streams: list[str]) -> dict[str, str]:
    """Environment for ``meltano run tap-str target-bigquery`` on this connection."""
    access_path = ctx.auth_option or "direct"
    if access_path == "direct":
        if not ctx.secret_env.get("TAP_STR_USERNAME") or not ctx.secret_env.get("TAP_STR_PASSWORD"):
            raise ReauthRequired("CoStar username and password are not saved on this connection")
    elif access_path == "wyndham_community":
        if not all(ctx.secret_env.get(name) for name in WYNDHAM_SETTINGS):
            raise ReauthRequired("Wyndham Okta username and code inbox are not saved on this connection")
    elif not all(ctx.secret_env.get(name) for name in PORTAL_SECRETS):
        raise ReauthRequired("Portal user ID, password and authenticator secret are not all saved on this connection")
    costar_property_id = str(ctx.config["property_id"])
    env = {
        "MELTANO_PROJECT_ROOT": str(root),
        "STR_PROJECT_ROOT": str(root),
        "TAP_STR_ACCESS_PATH": access_path,
        "TAP_STR_PROPERTY_ID": costar_property_id,
        "TAP_STR_BEGIN_DATE": str(ctx.config.get("begin_date") or "2025-08-01"),
        "TAP_STR_MONTHLY_BEGIN_DATE": str(ctx.config.get("monthly_begin_date") or "2024-01-01"),
        "TAP_STR_HEADLESS": "false",
        "TAP_STR_STEALTH": "true" if ctx.config.get("stealth") else "false",
        "TAP_STR__SELECT": json.dumps([f"{stream}.*" for stream in streams]),
        "TARGET_BIGQUERY_DATASET": f"bronze_{ctx.config['org_id']}",
        "TARGET_BIGQUERY_STREAM_MAPS": json.dumps(
            {stream: {"__alias__": table_name(stream, costar_property_id)} for stream in streams},
            separators=(",", ":"),
        ),
    }
    if ctx.login_handoff is not None and access_path in CHAINED_PATHS:
        env["TAP_STR_HANDOFF_PATH"] = str(ctx.login_handoff.path)
    if ctx.config.get("community_views"):
        env["TAP_STR_COMMUNITY_VIEWS"] = json.dumps(list(ctx.config["community_views"]))
    if ctx.config.get("comp_set_id"):
        env["TAP_STR_COMP_SET_ID"] = str(ctx.config["comp_set_id"])
    return env


class StrConnector:
    key = KEY

    def manifest(self) -> dict[str, Any]:
        return manifest()

    def catalog(self) -> dict[str, Any]:
        """The benchmark marts people query (the org portfolio views gold_{org}.{mart}), with
        their columns, keys and descriptions (catalog_tables.json, from
        scripts/capture_catalog.py). STR signs in to a vendor's website, so its manifest is never
        public: this catalog is shown only behind sign-in in Aria."""
        tables = json.loads(Path(__file__).with_name("catalog_tables.json").read_text())["tables"]
        return {
            "connector": KEY,
            "version": manifest()["version"],
            "tables": [
                {
                    "stream": "str_series",
                    "table": mart,
                    "kind": "mart",
                    "load": "replace",
                    "description": t["description"],
                    "primary_key": t["primary_key"],
                    "columns": t["columns"],
                }
                for mart, t in sorted(tables.items())
            ],
            "relationships": [],
        }

    def probe(self, ctx: RunContext) -> None:
        return None

    def release_login(self, handoff: LoginHandoff, logger: logging.Logger) -> str:
        """End of a login chain: sign out of CoStar with the handed-over session, headed."""
        from singer_playwright.browser import context_options, launch_chromium, start_playwright
        from singer_playwright.network import NetworkProfile
        from tap_str import portals, signout

        profile = None
        # The login's browser (ARIA_BROWSER), proxy and time zone, like every run of the chain it closes.
        playwright = start_playwright()
        try:
            browser = launch_chromium(playwright, headless=False, logger=logger)
            try:
                context = browser.new_context(storage_state=str(handoff.path), **context_options())
                profile = NetworkProfile.watch(context, "sign-out", logger)
                page = context.new_page()
                page.goto(signout.DASHBOARD, wait_until="load", timeout=60_000)
                okta = any("wyndham.com" in c.get("domain", "") for c in context.cookies())
                how = signout.sign_out(page)
                if okta:
                    # A Wyndham chain also ends its Okta session; CoStar's result is kept either way.
                    try:
                        how += f"; {portals.okta_sign_out(page)}"
                    except Exception as exc:  # noqa: BLE001
                        how += f"; Okta sign-out failed: {exc}"
            finally:
                browser.close()
                if profile is not None:
                    profile.report()
        finally:
            playwright.stop()
        logger.info("Signed out of CoStar at the end of the login chain (%s)", how)
        return f"Signed out of CoStar at the end of the login chain ({how})"

    def run(self, ctx: RunContext) -> RunResult:
        root = project_root()
        meltano = str(root / ".venv" / "bin" / "meltano")
        org_id = str(ctx.config["org_id"])
        costar_property_id = str(ctx.config["property_id"])
        environments = list(ctx.config.get("environments") or ["development"])
        streams = selected_streams(ctx.config)
        env = os.environ.copy()
        env.update(ctx.secret_env)
        env.update(tap_env(ctx, root, streams))
        ctx.logger.info(
            "str %s costar %s via %s streams=%s %s..last Sunday environments=%s",
            ctx.connection_id,
            costar_property_id,
            env["TAP_STR_ACCESS_PATH"],
            ",".join(streams),
            env["TAP_STR_BEGIN_DATE"],
            ",".join(environments),
        )

        scrape_env = "development" if "development" in environments else environments[0]
        scrape_project = DEV_PROJECT if scrape_env == "development" else PROD_PROJECT
        env["TARGET_BIGQUERY_PROJECT"] = scrape_project
        loaded = loaded_tables.StreamRows()
        ctx.run_command(
            [meltano, f"--environment={scrape_env}", "run", "tap-str", "target-bigquery"],
            env=env,
            cwd=root,
            step="extract",
            on_line=loaded,
        )
        for stream in streams:
            loaded_tables.record(
                ctx,
                table_name(stream, costar_property_id),
                project=scrape_project,
                dataset=f"bronze_{org_id}",
                rows=loaded.rows_for(stream),
            )

        bronze_tables = [f"bronze_{org_id}.{table_name(stream, costar_property_id)}" for stream in streams]
        targets = [e for e in ENVIRONMENTS if e in environments]
        if targets == list(ENVIRONMENTS):
            # One scrape serves both warehouses: copy its bronze into production.
            copy_env = dict(env)
            copy_env["DBT_BIGQUERY_PROJECT"] = DEV_PROJECT
            copy_env["DBT_BIGQUERY_DATASET"] = f"silver_{org_id}"
            _bigquery_auth(copy_env)
            spec = {
                "source_project": DEV_PROJECT,
                "dest_project": PROD_PROJECT,
                "dataset": f"bronze_{org_id}",
                "tables": [table.split(".", 1)[1] for table in bronze_tables],
            }
            copied = CopiedTables()
            try:
                ctx.run_command(
                    [
                        meltano,
                        "--environment=development",
                        "invoke",
                        "dbt-bigquery:run-operation",
                        "copy_bronze_tables",
                        "--args",
                        json.dumps(spec, separators=(",", ":")),
                    ],
                    env=copy_env,
                    cwd=root,
                    step="copy",
                    on_line=copied,
                )
            finally:
                for table, (project, dataset, rows) in copied.copied.items():
                    loaded_tables.record(ctx, table, project=project, dataset=dataset, rows=rows)
        for environment in targets:
            aria_property_id = (
                ctx.config.get("production_property_id")
                if environment == "production"
                else ctx.config.get("development_property_id")
            )
            if not aria_property_id:
                msg = f"{environment}_property_id is required to build dbt models"
                raise ValueError(msg)
            project = PROD_PROJECT if environment == "production" else DEV_PROJECT
            dbt_env = dict(env)
            dbt_env["DBT_BIGQUERY_PROJECT"] = project
            dbt_env["DBT_BIGQUERY_DATASET"] = f"silver_{org_id}"
            dbt_env["DBT_TARGET_PATH"] = str(dbt_target(root))
            _bigquery_auth(dbt_env)
            dbt_vars = json.dumps(
                {
                    "bq_project": project,
                    "org_id": org_id,
                    "source": "mlt_str",
                    "property_id": aria_property_id,
                    "costar_property_id": costar_property_id,
                    "fiscal_year_start_month": int(ctx.config.get("fiscal_year_start_month") or 1),
                },
                separators=(",", ":"),
            )
            loaded_tables.run_dbt(
                ctx,
                [
                    meltano,
                    f"--environment={environment}",
                    "invoke",
                    "dbt-bigquery:run",
                    "--select",
                    DBT_SELECTOR,
                    "--vars",
                    dbt_vars,
                ],
                target_dir=dbt_target(root),
                project=project,
                env=dbt_env,
                cwd=root,
                step="transform",
            )
        return RunResult(
            metrics={
                "bronze_table": bronze_tables[0],
                "bronze_tables": bronze_tables,
                "environments": environments,
            },
        )
