"""`organizer` command line (spec §15). Same service functions as the API and the MCP server."""

from __future__ import annotations

import base64
import json
import os
import sys
from collections.abc import Callable
from functools import wraps
from getpass import getpass
from pathlib import Path
from typing import Any

import typer
from rich.console import Console
from rich.table import Table

from . import services
from .config import Settings, load_settings
from .storage.db import Database, open_db

app = typer.Typer(no_args_is_help=True, add_completion=False, rich_markup_mode=None,
                  help="Self-hosted ChatGPT history organizer.")
console = Console()
err = Console(stderr=True)
ACTOR = "cli"


class CLIState:
    """Lazily loaded settings and database for the current command."""

    def __init__(self, config: Path | None, data_dir: Path | None):
        self.config = config
        self.data_dir = data_dir
        self._base: Settings | None = None
        self._db: Database | None = None

    @property
    def base(self) -> Settings:
        if self._base is None:
            s = load_settings(self.config)
            if self.data_dir is not None:
                s.data_dir = self.data_dir
            self._base = s
        return self._base

    @property
    def db(self) -> Database:
        if self._db is None:
            self.base.data_dir.mkdir(parents=True, exist_ok=True)
            self._db = open_db(self.base.db_path)
        return self._db

    @property
    def settings(self) -> Settings:
        return services.effective_settings(self.db, self.base)


def _state(ctx: typer.Context) -> CLIState:
    return ctx.ensure_object(CLIState)


def handle_errors[F: Callable[..., Any]](fn: F) -> F:
    """Service errors become a message and an exit code (2 for refusals)."""

    @wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        try:
            return fn(*args, **kwargs)
        except services.Refused as e:
            err.print(f"[red]Refused:[/red] {e.detail}")
            for r in e.reasons:
                err.print(f"  - {r}")
            raise typer.Exit(2) from e
        except services.ServiceError as e:
            err.print(f"[red]Error:[/red] {e.detail}")
            raise typer.Exit(1) from e

    return wrapper  # type: ignore[return-value]


def _print_json(data: Any) -> None:
    typer.echo(json.dumps(data, ensure_ascii=False, indent=2, default=str))


def _progress_printer() -> Callable[[float, str], None]:
    last = {"pct": -10}

    def cb(f: float, msg: str) -> None:
        pct = int(f * 100)
        if pct >= last["pct"] + 5 or pct == 100:
            last["pct"] = pct
            err.print(f"[dim]{pct:3d}% {msg}[/dim]")

    return cb


def _kv_table(title: str, rows: list[tuple[str, Any]]) -> Table:
    t = Table(title=title, show_header=False)
    t.add_column("key", style="bold")
    t.add_column("value")
    for k, v in rows:
        t.add_row(k, "" if v is None else str(v))
    return t


@app.callback()
def main_options(
    ctx: typer.Context,
    config: Path | None = typer.Option(None, "--config", help="config.yaml (default: $ORGANIZER_CONFIG)"),
    data_dir: Path | None = typer.Option(None, "--data-dir", help="data directory (default: $ORGANIZER_DATA_DIR)"),
) -> None:
    from .logging_config import configure_logging

    configure_logging(os.environ.get("ORGANIZER_LOG_LEVEL", "WARNING"))
    ctx.obj = CLIState(config, data_dir)


# --------------------------------------------------------------------------- import / pipeline


@app.command("import")
@handle_errors
def import_cmd(
    ctx: typer.Context,
    export: Path = typer.Option(..., "--export", exists=True, dir_okay=False, help="export .zip or conversations JSON"),
    names: Path | None = typer.Option(None, "--names", exists=True, dir_okay=False,
                                      help="sidecar JSON: [{id|url, name?, instructions?, sharing_status?}]"),
    no_pipeline: bool = typer.Option(False, "--no-pipeline", help="import only"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """Import an official ChatGPT export, then analyze, profile and classify."""
    from .integrations.export_importer import ExportError, ImportBusy

    st = _state(ctx)
    try:
        # import_export takes the import lock: a server job or another CLI importing the same database makes
        # this fail at once instead of running two imports side by side.
        res = services.import_and_process(st.db, st.settings, export, actor=ACTOR, source_name=export.name,
                                          pipeline=False, progress=None if as_json else _progress_printer())
    except ImportBusy as e:
        raise services.Conflict(str(e)) from e
    except ExportError as e:
        raise services.Invalid(str(e)) from e
    if names is not None:
        entries = json.loads(names.read_text(encoding="utf-8"))
        if not isinstance(entries, list):
            raise services.Invalid("--names must be a JSON list")
        res["metadata"] = services.apply_project_metadata(st.db, entries, actor=ACTOR)
    if not no_pipeline:
        from .pipeline import run_pipeline

        res["pipeline"] = run_pipeline(st.db, st.settings, only_changed=True, actor=ACTOR,
                                       progress=None if as_json else _progress_printer())
    if as_json:
        _print_json(res)
        return
    imp = res["import"]
    console.print(_kv_table("Import", [("import id", imp.get("import_id")), ("snapshot", imp.get("snapshot_id")),
                                       *[(k, v) for k, v in (imp.get("stats") or {}).items()]]))
    for w in imp.get("warnings") or []:
        err.print(f"[yellow]warning:[/yellow] {w}")
    if "pipeline" in res:
        _print_pipeline(res["pipeline"])


def _print_pipeline(p: dict[str, Any]) -> None:
    t = Table(title=f"Pipeline ({p.get('llm_mode')}, {p.get('embedder')})")
    for c in ("stage", "count", "seconds", "details"):
        t.add_column(c)
    for stage, r in (p.get("stages") or {}).items():
        details = {k: v for k, v in r.items() if k not in ("count", "seconds")}
        t.add_row(stage, str(r.get("count")), str(r.get("seconds")), json.dumps(details) if details else "")
    console.print(t)


@app.command()
@handle_errors
def discover(ctx: typer.Context, as_json: bool = typer.Option(False, "--json")) -> None:
    """Inventory summary: projects, conversations, membership, languages."""
    st = _state(ctx)
    try:
        inv = services.lazy("discovery.inventory")
        data = services.as_dict(inv.inventory_stats(st.db))
    except services.Unavailable:
        s = services.get_stats(st.db, st.settings)
        data = {k: s[k] for k in ("projects_total", "projects_named", "projects_unnamed", "projects_empty",
                                  "conversations_total", "assigned", "unassigned", "membership_unknown",
                                  "languages")}
    if as_json:
        _print_json(data)
        return
    console.print(_kv_table("Inventory", [(k, json.dumps(v) if isinstance(v, dict | list) else v)
                                          for k, v in data.items()]))


@app.command("profile-projects")
@handle_errors
def profile_projects(ctx: typer.Context, as_json: bool = typer.Option(False, "--json")) -> None:
    """Analyze changed conversations, then rebuild project profiles, name proposals and overlaps."""
    from .pipeline import run_pipeline

    st = _state(ctx)
    res = run_pipeline(st.db, st.settings, stages=["analyze", "embed", "profile", "name", "overlap"],
                       only_changed=True, actor=ACTOR, progress=None if as_json else _progress_printer())
    _print_json(res) if as_json else _print_pipeline(res)


@app.command()
@handle_errors
def classify(ctx: typer.Context, all_: bool = typer.Option(False, "--all", help="reclassify every conversation"),
             as_json: bool = typer.Option(False, "--json")) -> None:
    """Classify new/changed conversations (--all: every conversation). Read-only: plans nothing, moves nothing."""
    from .pipeline import run_pipeline

    st = _state(ctx)
    stages = ["analyze", "embed", "classify"]
    if not st.db.scalar("SELECT COUNT(*) FROM project_profiles"):
        stages.insert(2, "profile")  # profiles come first (built from the frozen snapshot)
    res = run_pipeline(st.db, st.settings, stages=stages, only_changed=not all_, actor=ACTOR,
                       progress=None if as_json else _progress_printer())
    _print_json(res) if as_json else _print_pipeline(res)


@app.command()
@handle_errors
def evaluate(ctx: typer.Context,
             dataset: Path = typer.Option(..., "--dataset", exists=True, dir_okay=False,
                                          help="labels JSONL: {conversation_id, project_id|null, group?}"),
             name: str = typer.Option("default", "--name", help="dataset name"),
             as_json: bool = typer.Option(False, "--json")) -> None:
    """Import labels, then run the held-out evaluation and the release gate."""
    st = _state(ctx)
    imported = services.import_labels(st.db, dataset, dataset=name)
    res = services.run_evaluation(st.db, st.settings, dataset=name, progress=None if as_json else _progress_printer())
    res["labels"] = imported
    if as_json:
        _print_json(res)
        return
    run = res.get("run") or {}
    m = run.get("metrics") or {}
    console.print(_kv_table(f"Evaluation {res['evaluation_run_id']}", [
        ("labels imported", imported["imported"]), ("labels skipped", imported["skipped"]),
        *[(k, v) for k, v in m.items() if not isinstance(v, dict)],
        ("gate passed", run.get("gate_passed")),
    ]))
    for r in run.get("gate_reasons") or []:
        err.print(f"  - {r}")


# --------------------------------------------------------------------------- plans & execution


@app.command()
@handle_errors
def plan(ctx: typer.Context,
         dry_run: bool = typer.Option(True, "--dry-run/--no-dry-run",
                                      help="plans are always dry-run manifests; applying is `organizer apply`"),
         output: Path | None = typer.Option(None, "--output", "-o", help="write the manifest to this file"),
         fmt: str | None = typer.Option(None, "--format", help="json | md | csv (default: from --output suffix)")) -> None:
    """Generate a dry-run organization plan (manifest with deep links for manual application)."""
    st = _state(ctx)
    if not dry_run:
        err.print("[yellow]note:[/yellow] plans are manifests; use `organizer apply --plan ID` to execute one")
    plan_id = services.create_plan(st.db, st.settings, actor=ACTOR)
    detail = services.plan_detail(st.db, plan_id)
    if output is not None:
        f = fmt or {".md": "md", ".csv": "csv"}.get(output.suffix.lower(), "json")
        content, _media, _name = services.export_plan(st.db, plan_id, f)
        output.write_text(content, encoding="utf-8")
        err.print(f"wrote {output} ({f})")
    items = detail["items"]
    t = Table(title=f"Plan {plan_id} ({detail['plan']['mode']}), {len(items)} items")
    for c in ("#", "kind", "item", "from", "to", "confidence", "status"):
        t.add_column(c)
    for it in items[:50]:
        conf = it.get("confidence")
        t.add_row(str(it["seq"]), it["kind"], (it.get("entity_title") or it["entity_id"])[:60],
                  it.get("from_name") or "", it.get("to_name") or "", f"{conf:.2f}" if conf is not None else "",
                  it["status"])
    console.print(t)
    if len(items) > 50:
        err.print(f"... {len(items) - 50} more (see --output)")


@app.command()
@handle_errors
def apply(ctx: typer.Context, plan_ref: str = typer.Option(..., "--plan", help="plan id or an exported plan.json")) -> None:
    """Apply a plan. Refuses (exit code 2, every reason printed) in dry-run or without an authorized adapter."""
    st = _state(ctx)
    plan_id = plan_ref
    p = Path(plan_ref)
    if p.is_file():
        data = json.loads(p.read_text(encoding="utf-8"))
        plan_id = (data.get("plan") or {}).get("id") or data.get("id") or data.get("plan_id")
        if not plan_id:
            raise services.Invalid(f"{p} does not contain a plan id")
    res = services.apply_plan(st.db, st.settings, str(plan_id), actor=ACTOR)
    _print_json(res)


@app.command()
@handle_errors
def audit(ctx: typer.Context, limit: int = typer.Option(20, "--limit", min=1, max=500),
          action: str | None = typer.Option(None, "--action", help="exact action, or a prefix ending in *"),
          as_json: bool = typer.Option(False, "--json")) -> None:
    """Show the audit log, newest first."""
    st = _state(ctx)
    res = services.list_audit(st.db, limit=limit, action=action)
    if as_json:
        _print_json(res)
        return
    t = Table(title=f"Audit log ({res['total']} entries)")
    for c in ("ts", "actor", "action", "entity", "details"):
        t.add_column(c)
    for r in res["items"]:
        ent = f"{r['entity_type'] or ''}:{r['entity_id'] or ''}".strip(":")
        t.add_row(r["ts"], r["actor"], r["action"], ent, json.dumps(r["details"], ensure_ascii=False)[:120])
    console.print(t)


@app.command()
@handle_errors
def rollback(ctx: typer.Context, operation_id: str = typer.Option(..., "--operation-id")) -> None:
    """Roll back one executed operation (when the adapter supports it and nothing changed since)."""
    st = _state(ctx)
    _print_json(services.rollback(st.db, st.settings, operation_id, actor=ACTOR))


@app.command()
@handle_errors
def sync(ctx: typer.Context, as_json: bool = typer.Option(False, "--json")) -> None:
    """Import new exports from the inbox, run the live sync when enabled, verify marked plan items, run the
    incremental pipeline.

    Exit codes: 0 done, 3 the live sync step failed (its issue is printed; the rest of the sync still ran).
    """
    from .discovery.sync import run_sync

    st = _state(ctx)
    res = run_sync(st.db, st.settings, actor=ACTOR, progress=None if as_json else _progress_printer(),
                   min_file_age=0, events=None if as_json else lambda m: err.print(f"[dim]{m}[/dim]"))
    live_failed = (res.get("live_sync") or {}).get("status") == "failed"
    if as_json:
        _print_json(res)
        if live_failed:
            raise typer.Exit(3)
        return
    drift = (res.get("drift") or {}).get("counts") or {}
    console.print(_kv_table("Sync", [("status", res["status"]), ("files", res["files_seen"]),
                                     ("imported", len(res["imported"])), ("duplicates", len(res["duplicates"])),
                                     ("errors", len(res["errors"])), ("pipeline", res["pipeline"] is not None),
                                     *[(f"drift: {k}", v) for k, v in drift.items() if v]]))
    if res.get("message"):
        err.print(f"[yellow]{res['message']}[/yellow]")
    for e in res["errors"]:
        retry = " (left in the inbox; retried next run)" if e.get("retry") else ""
        err.print(f"[red]{e['file']}[/red]: {e['error']}{retry}")
    live = res.get("live_sync")
    if live:
        console.print(_kv_table("Live sync", _live_rows(live)))
    if live_failed:
        raise typer.Exit(3)


def _live_rows(run: dict[str, Any]) -> list[tuple[str, Any]]:
    if run.get("skipped"):
        return [("status", f"skipped ({run['skipped']})")]
    issue = run.get("issue") or {}
    return [("status", run["status"]), ("requests", run["requests"]),
            ("conversations seen", run["conversations_seen"]), ("details fetched", run["details_fetched"]),
            ("conversations imported", run.get("conversations_imported")),
            ("projects seen", run["projects_seen"]), ("inventory complete", run["inventory_complete"]),
            ("import", run.get("import_id")),
            ("issue", f"{issue.get('code')} ({issue.get('operation') or '-'}, HTTP {issue.get('http_status') or '-'})"
             if issue else None)]


@app.command("chatgpt-probe")
@handle_errors
def chatgpt_probe(ctx: typer.Context,
                  auth_mode: str = typer.Option(..., "--auth-mode", help="bearer_only | session_context"),
                  as_json: bool = typer.Option(False, "--json")) -> None:
    """Check the read-only ChatGPT connection (one first page per listing, one detail). Imports nothing.

    Exit codes: 0 every attempted check passed, 1 not configured / busy / cooling down, 3 a check failed.
    """
    from .discovery.chatgpt_sync import run_probe

    if auth_mode not in ("bearer_only", "session_context"):
        err.print("[red]Error:[/red] --auth-mode must be bearer_only or session_context")
        raise typer.Exit(1)
    st = _state(ctx)
    report = run_probe(st.db, st.settings, auth_mode, actor=ACTOR)  # type: ignore[arg-type]
    failed = any(r["ok"] is False for r in report["rows"])
    if as_json:
        _print_json(report)
    else:
        t = Table(title=f"ChatGPT connection check ({auth_mode})")
        for col in ("operation", "ok", "http", "auth", "schema", "reason"):
            t.add_column(col)
        for r in report["rows"]:
            t.add_row(r["operation"], {True: "yes", False: "NO", None: "-"}[r["ok"]], str(r["http_status"] or "-"),
                      r["auth_mode_used"] or "-", {True: "ok", False: "changed", None: "-"}[r["schema_ok"]],
                      r["reason"] or "")
        console.print(t)
        console.print(f"requests: {report['requests']}  (a first page proves neither full coverage nor that "
                      "cookies are required)", markup=False)
    if failed:
        raise typer.Exit(3)


# --------------------------------------------------------------------------- review


@app.command()
@handle_errors
def review(ctx: typer.Context) -> None:
    """Interactive triage: [a]ccept, [1-5] choose candidate, [n]o match, [s]kip, [q]uit."""
    st = _state(ctx)
    skipped: set[str] = set()
    while True:
        queue = services.review_queue(st.db, limit=len(skipped) + 1, preview=True)
        item = next((i for i in queue["items"] if i["conversation"]["id"] not in skipped), None)
        if item is None:
            console.print("Review queue is empty." if not skipped else "No more items this session.")
            return
        conv, res = item["conversation"], item["result"]
        console.rule(f"{conv['title'] or conv['id']}  ({queue['total']} open)")
        console.print(f"current: {conv['current_project_name'] or '(none)'}   "
                      f"suggested: [bold]{res['target_project_name'] or 'NO_MATCH'}[/bold]   "
                      f"confidence: {res['calibrated_confidence'] or res['raw_score'] or 0:.2f} "
                      f"({res['confidence_basis']})" + ("  (provisional)" if res.get("provisional") else ""))
        for m in item["preview"]:
            console.print(f"  [dim]user:[/dim] {m['text']}", markup=False, highlight=False)
        cands = [c for c in res["candidates"] if isinstance(c, dict)][:5]
        for i, c in enumerate(cands, 1):
            console.print(f"  {i}. {c.get('project_name') or c.get('project_id')} "
                          f"({c.get('combined_score', 0):.2f})", markup=False)
        for r in res["decision_reasons"][:3]:
            console.print(f"  [dim]- {r}[/dim]")
        key = typer.prompt("[a]ccept [1-5] choose [n]o match [s]kip [q]uit", default="s").strip().lower()
        action, project_id = None, None
        if key == "q":
            return
        if key == "a":
            action = "accept"
        elif key == "n":
            action = "no_match"
        elif key == "s":
            action = "skip"
            skipped.add(conv["id"])
        elif key.isdigit() and 1 <= int(key) <= len(cands):
            pid = cands[int(key) - 1].get("project_id")
            action, project_id = ("no_match", None) if pid in (None, "NO_MATCH") else ("choose", pid)
        else:
            err.print("unknown key")
            continue
        try:
            services.submit_review(st.db, conv["id"], action, project_id=project_id, reviewer=ACTOR,
                                   result_id=res["id"])
        except services.Conflict:
            skipped.discard(conv["id"])
            err.print("The suggestion changed since it was shown (a newer classification); showing it again.")


# --------------------------------------------------------------------------- status & serving


@app.command()
@handle_errors
def status(ctx: typer.Context, as_json: bool = typer.Option(False, "--json")) -> None:
    """Mode, LLM / embeddings configuration, calibration gate, write adapter, last import."""
    st = _state(ctx)
    s = services.get_status(st.db, st.settings)
    if as_json:
        _print_json(s)
        return
    llm = s["llm"]
    gate = s["calibration_gate"]
    console.print(_kv_table("Status", [
        ("version", s["version"]),
        ("mode", s["mode"]),
        ("llm", f"{llm['provider']} {llm['model'] or ''} configured={llm['configured']} "
                f"off_host={llm['sends_data_off_host']} redaction={llm['redaction']}"),
        ("embeddings", f"{s['embeddings']['model_id']} local={s['embeddings']['local']}"),
        ("calibration gate", "open" if gate["open"] else "closed"),
        ("write adapter", f"{s['write_adapter']['name']} enabled={s['write_adapter']['enabled']}"),
        ("live sync", _live_status_line(s["live_sync"])),
        ("last import", (s["last_import"] or {}).get("imported_at")),
        ("data dir", str(st.base.data_dir)),
    ]))
    for r in gate["reasons"]:
        console.print(f"  - {r}", markup=False)


def _live_status_line(ls: dict[str, Any]) -> str:
    last = ls.get("last_run") or {}
    issue = (last.get("issue") or {}).get("code")
    parts = [f"enabled={ls['enabled']}", f"mode={ls['auth_mode']}", f"configured={ls['configured']}",
             f"last={last.get('status') or '-'}" + (f" ({issue})" if issue else "")]
    if ls.get("retry_at"):
        parts.append(f"retry_at={ls['retry_at']}")
    if ls.get("paused"):
        parts.append("paused (run `organizer sync` after fixing the cause)")
    return " ".join(parts)


@app.command()
def serve(ctx: typer.Context, host: str = typer.Option("127.0.0.1", "--host"),
          port: int = typer.Option(8000, "--port")) -> None:
    """Run the web app and the HTTP MCP endpoint (uvicorn)."""
    import uvicorn

    st = _state(ctx)
    if st.config is not None:
        os.environ["ORGANIZER_CONFIG"] = str(st.config)
    if st.data_dir is not None:
        os.environ["ORGANIZER_DATA_DIR"] = str(st.data_dir)
    uvicorn.run("organizer.api.app:create_app", factory=True, host=host, port=port, proxy_headers=True,
                workers=1, access_log=False)


@app.command("mcp")
def mcp_cmd(ctx: typer.Context, stdio: bool = typer.Option(False, "--stdio", help="serve MCP over stdio")) -> None:
    """MCP server over stdio (the HTTP endpoint is served by `organizer serve` at /mcp)."""
    if not stdio:
        err.print("Use --stdio. Over HTTP, `organizer serve` exposes /mcp (bearer ORGANIZER_MCP_TOKEN).")
        raise typer.Exit(2)
    from .mcp.server import run_stdio

    run_stdio(_state(ctx).base)


@app.command("hash-password")
def hash_password() -> None:
    """Read a password (no echo) and print its argon2 hash and a `b64:` variant for compose env files."""
    from argon2 import PasswordHasher

    if sys.stdin.isatty():
        pw = getpass("Password: ")
        if getpass("Repeat: ") != pw:
            err.print("[red]passwords do not match[/red]")
            raise typer.Exit(1)
    else:
        pw = sys.stdin.readline().rstrip("\r\n")
    if len(pw) < 8:
        err.print("[red]password too short (minimum 8 characters; 16+ recommended)[/red]")
        raise typer.Exit(1)
    h = PasswordHasher().hash(pw)
    typer.echo(h)
    typer.echo("b64:" + base64.b64encode(h.encode()).decode())


def main() -> None:
    app()


if __name__ == "__main__":  # pragma: no cover
    main()
