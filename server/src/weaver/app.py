"""Typer CLI: the api, worker and scheduler processes and their LaunchAgents.

Imports stay free of configuration, user data and threads; every command
imports what it needs lazily.
"""

import sys
from collections.abc import Sequence
from dataclasses import replace
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Annotated

import typer

from weaver.db.cli import db_cli
from weaver.jobs.cli import jobs_cli
from weaver.mobile.cli import mobile_cli
from weaver.reference.cli import reference_cli
from weaver.shepherd.cli import shepherd_cli
from weaver.sources_cli import sources_cli
from weaver.webex.cli import webex_cli

if TYPE_CHECKING:
    from weaver.config import ServerConfig
    from weaver.db.database import Database
    from weaver.llm.ledger import Ledger

cli = typer.Typer(add_completion=False, pretty_exceptions_enable=False)
cli.add_typer(db_cli, name="db")
cli.add_typer(jobs_cli, name="jobs", help="Operator commands over the job queue.")
cli.add_typer(mobile_cli, name="mobile")
cli.add_typer(reference_cli, name="reference")
cli.add_typer(shepherd_cli, name="shepherd")
cli.add_typer(sources_cli, name="sources")
cli.add_typer(webex_cli, name="webex")

ConfigOption = Annotated[
    str | None, typer.Option("--config", help="TOML file (overrides WEAVER_CONFIG)")
]


class LlmBackend(StrEnum):
    anthropic = "anthropic"
    claude_cli = "claude_cli"
    codex_cli = "codex_cli"


LlmOption = Annotated[
    LlmBackend | None,
    typer.Option("--llm", help="Override llm.backend for this invocation"),
]


EX_CONFIG = 78  # sysexits.h: configuration error


def _server_guards() -> None:
    """Long-running server processes log nested Units of Work (once per line)."""
    from weaver.db.database import warn_nested_units

    warn_nested_units()


def _load(
    config: str | None,
    *,
    init_directories: bool = False,
    llm: LlmBackend | None = None,
    as_json: bool = False,
) -> "ServerConfig":
    """Configuration errors exit 78 (EX_CONFIG) with field names only.

    Under launchd (WEAVER_SUPERVISED=1) the process first waits, because
    KeepAlive cannot exclude an exit code and would otherwise restart a
    broken configuration every ThrottleInterval.
    """

    from weaver.config import ConfigError, load_config

    try:
        settings = load_config(config, init_directories=init_directories)
        if llm is not None:
            settings = replace(settings, llm=replace(settings.llm, backend=llm.value))
        return settings
    except ConfigError as error:
        if as_json:
            _echo_json(_config_error_report(str(error)))
        else:
            typer.echo(f"Error: invalid configuration: {error}", err=True)
        _hold_when_supervised()
        raise typer.Exit(code=EX_CONFIG) from None


def _config_error_report(message: str) -> dict[str, object]:
    """Split "field: reason" for setup tools; messages never carry values."""
    field, separator, reason = message.partition(": ")
    if not separator:
        field, reason = "", message
    return {"ok": False, "error": message, "field": field, "reason": reason}


def _echo_json(report: dict[str, object]) -> None:
    import json

    typer.echo(json.dumps(report, ensure_ascii=False, sort_keys=True))


def _hold_when_supervised() -> None:
    import os

    from weaver.runtime import launchd

    if os.environ.get(launchd.SUPERVISED_ENV) == "1":
        import time

        time.sleep(launchd.CONFIG_ERROR_HOLD_SECONDS)


@cli.command("policy-backlog")
def policy_backlog(
    config: ConfigOption = None,
    source_ids: Annotated[
        list[str] | None, typer.Option("--source-id", help="Exact Source IDs to review")
    ] = None,
    resume: Annotated[bool, typer.Option("--resume")] = False,
    yes: Annotated[bool, typer.Option("--yes")] = False,
) -> None:
    """Show held scope/count/dates; resume only explicitly selected Sources."""
    from weaver.db.cli import open_database
    from weaver.llm.ledger import Ledger

    settings = _load(config)
    with open_database(settings) as database:
        _policy_backlog(settings, database, Ledger(database), source_ids, resume, yes)


def _policy_backlog(
    settings: "ServerConfig",
    database: "Database",
    ledger: "Ledger",
    source_ids: list[str] | None,
    resume: bool,
    yes: bool,
) -> None:
    import json

    from weaver.llm.policy import PolicyBlocked, Provenance
    from weaver.llm.policy_archive import configured_policy

    rows = ledger.policy_backlog()
    selected = set(source_ids or [])
    reviewed = [(sid, at) for sid, at in rows if not selected or sid in selected]
    if selected - {sid for sid, _ in rows}:
        typer.echo("Error: unknown backlog Source ID", err=True)
        raise typer.Exit(2)
    typer.echo(
        json.dumps(
            {
                "count": len(reviewed),
                "first_blocked_at": min((at for _, at in reviewed), default=None),
                "last_blocked_at": max((at for _, at in reviewed), default=None),
                "sources": [
                    {"source_id": sid, "blocked_at": at} for sid, at in reviewed
                ],
            }
        )
    )
    if not resume:
        return
    if not selected or not reviewed:
        typer.echo("Error: --resume requires explicit --source-id selection", err=True)
        raise typer.Exit(2)
    if not yes and (
        not sys.stdin.isatty()
        or not typer.confirm("표시한 출처·기간·건수의 LLM 대기 작업을 재개합니까?")
    ):
        raise typer.Exit(2)
    try:
        # Approval does not override a closed/unknown channel or excluded Space.
        configured_policy(settings, database).check(Provenance(frozenset(selected)))
        ledger.policy_resume(reviewed)
    except (PolicyBlocked, ValueError) as error:
        typer.echo(f"Error: {error}", err=True)
        raise typer.Exit(2) from None
    # Their jobs run again and check the policy again: resuming is not allowing.
    with database.uow() as uow:
        jobs = uow.jobs.resume_held("policy", source_ids=[sid for sid, _ in reviewed])
    typer.echo(json.dumps({"resumed": len(reviewed), "jobs": jobs}))


@cli.command("wiki-measure")
def wiki_measure(
    config: ConfigOption = None,
    after_seq: Annotated[
        int | None,
        typer.Option(
            "--after-seq",
            min=0,
            help="Replay from a sequence instead of the saved bookmark",
        ),
    ] = None,
) -> None:
    """Report full/partial prompt estimates without models or state changes."""
    import json

    from weaver.context import ContextDictionary
    from weaver.db.cli import open_database
    from weaver.fabric import FabricStore, ThreadQuery
    from weaver.schema import EventSummary
    from weaver.wiki.measurement import bookmark, measure
    from weaver.wiki.store import WikiStore

    settings = _load(config)
    summaries: dict[str, EventSummary] = {}
    for path in sorted((settings.archive_root / "summaries").glob("*/*.json")):
        summary = EventSummary.model_validate_json(path.read_bytes())
        previous = summaries.get(summary.source_id)
        if previous is None or summary.created_at > previous.created_at:
            summaries[summary.source_id] = summary
    with open_database(settings) as database:
        store = WikiStore.open_readonly(
            database,
            settings.wiki.vault_root or settings.vault_root,
            settings.state_root,
            wiki_root=settings.wiki.folder,
        )
        result = measure(
            store,
            FabricStore(database).entries(ThreadQuery()),
            ContextDictionary(database, archive=None).snapshot(),
            after_seq=after_seq if after_seq is not None else bookmark(database),
            sources={key: value.body for key, value in summaries.items()},
        )
    typer.echo(json.dumps(result, ensure_ascii=False, indent=2))


def _check_wiki_home(settings: "ServerConfig") -> None:
    from weaver.wiki.home import VaultNotIgnored, check_vault_ignored

    try:
        check_vault_ignored(
            settings.wiki.vault_root or settings.vault_root, settings.wiki.folder
        )
    except VaultNotIgnored as error:
        typer.echo(f"Error: {error}", err=True)
        raise typer.Exit(code=EX_CONFIG) from None


@cli.command("wiki-rebind")
def wiki_rebind(
    config: ConfigOption = None,
    backup: Annotated[
        Path, typer.Option("--backup", help="New directory outside vault and state")
    ] = Path(),
    yes: Annotated[bool, typer.Option("--yes", help="Confirm the rebind")] = False,
) -> None:
    """Move Wiki state to a backup so the next compile starts at the new location.

    If it stops after emptying the Wiki tables but before moving wiki.git, run
    it again with a new --backup directory.
    """
    from weaver.config import ConfigError
    from weaver.db.cli import open_database
    from weaver.instance_lock import AlreadyRunning, server_stopped
    from weaver.wiki.home import rebind

    if backup == Path():
        raise typer.BadParameter("--backup is required")
    settings = _load(config)
    vault = settings.wiki.vault_root or settings.vault_root
    if not yes:
        if not sys.stdin.isatty():
            typer.echo("Error: non-interactive rebind requires --yes", err=True)
            raise typer.Exit(2)
        if not typer.confirm(
            "Wiki 상태를 백업으로 옮기고 새 위치에서 다시 컴파일합니까?"
        ):
            raise typer.Exit(2)
    try:
        with (
            server_stopped(settings.state_root, settings.database.url),
            open_database(settings) as database,
        ):
            moved = rebind(database, settings.state_root, backup, vault)
    except AlreadyRunning:
        typer.echo("Error: a weaver worker (or old server) is running", err=True)
        raise typer.Exit(code=1) from None
    except ConfigError as error:
        raise typer.BadParameter(str(error)) from None
    typer.echo(f"Moved {len(moved)} items to {backup}: {', '.join(moved)}")
    typer.echo(f"Restore steps: {backup / 'postgres' / 'README.txt'}")


@cli.command("wiki-migrate")
def wiki_migrate(
    config: ConfigOption = None,
    preview: Annotated[
        Path | None, typer.Option("--preview", help="Write a reviewable JSON preview")
    ] = None,
    apply: Annotated[
        Path | None, typer.Option("--apply", help="Apply this reviewed preview")
    ] = None,
    backup: Annotated[
        Path | None,
        typer.Option("--backup", help="New directory outside vault and state"),
    ] = None,
    yes: Annotated[
        bool, typer.Option("--yes", help="Confirm the reviewed migration")
    ] = False,
) -> None:
    """Separate Wiki metadata; applying requires a preview, backup and confirmation."""
    from weaver.db.cli import open_database

    if (preview is None) == (apply is None):
        raise typer.BadParameter("choose exactly one of --preview or --apply")
    if apply is not None and (backup is None or not yes):
        raise typer.BadParameter(
            "--apply requires --backup and --yes after reviewing the preview"
        )
    from contextlib import nullcontext

    from weaver.instance_lock import AlreadyRunning, server_stopped

    settings = _load(config)
    _check_wiki_home(settings)
    try:
        # Applying writes the Wiki, whose only other writer is the worker.
        with (
            server_stopped(settings.state_root, settings.database.url)
            if apply is not None
            else nullcontext(),
            open_database(settings) as database,
        ):
            _wiki_migrate(settings, database, preview, apply, backup, yes)
    except AlreadyRunning:
        typer.echo("Error: a weaver worker (or old server) is running", err=True)
        raise typer.Exit(code=1) from None


def _wiki_migrate(
    settings: "ServerConfig",
    database: "Database",
    preview: Path | None,
    apply: Path | None,
    backup: Path | None,
    yes: bool,
) -> None:
    import json

    from weaver.context import ContextDictionary
    from weaver.fabric import FabricStore, ThreadQuery
    from weaver.wiki.migration import WikiMigration
    from weaver.wiki.store import WikiStore

    store = WikiStore(
        database,
        settings.wiki.vault_root or settings.vault_root,
        settings.state_root,
        wiki_root=settings.wiki.folder,
        settle_seconds=settings.wiki.settle_seconds,
    )
    threads = FabricStore(database).entries(ThreadQuery())
    dictionary = ContextDictionary(database, archive=None).snapshot()
    migration = WikiMigration(store, threads, dictionary)
    if preview is not None:
        if preview.resolve().is_relative_to(store.vault.resolve()):
            raise typer.BadParameter(
                "preview contains private metadata; save it outside the vault"
            )
        plan = migration.preview()
        preview.write_text(json.dumps(plan, ensure_ascii=False, indent=2) + "\n")
        typer.echo(f"Preview saved: {preview}")
    else:
        assert apply is not None and backup is not None
        count = migration.apply(json.loads(apply.read_text()), backup, confirmed=yes)
        typer.echo(f"Migrated {count} files; backup: {backup}")
        typer.echo(
            json.dumps(migration.last_report.get("skipped", []), ensure_ascii=False)
        )


ConsoleOption = Annotated[
    bool | None,
    typer.Option(
        "--console/--no-console",
        help="Mirror logs to stderr (default: TTY outside supervised mode)",
    ),
]


def _require_database(settings: "ServerConfig") -> None:
    if settings.database.url is None:
        typer.echo(
            "Error: invalid configuration: database.url: not configured "
            "(set [database] url or WEAVER_DATABASE_URL)",
            err=True,
        )
        _hold_when_supervised()
        raise typer.Exit(code=EX_CONFIG)


def _check_config(
    config: str | None,
    init_directories: bool,
    llm: LlmBackend | None,
    check_llm: bool,
    as_json: bool,
) -> None:
    settings = _load(
        config, init_directories=init_directories, llm=llm, as_json=as_json
    )
    report: dict[str, object] = {"ok": True}
    if check_llm:
        import os

        from weaver.work.gate import llm_status

        status = llm_status(settings.llm, os.environ)
        report["llm"] = {
            "backend": settings.llm.backend,
            "available": status.available,
            "reason": status.reason,
        }
    if as_json:
        _echo_json(report)
    else:
        typer.echo("Configuration valid.")
        if check_llm:
            llm_report = report["llm"]
            assert isinstance(llm_report, dict)
            state = "available" if llm_report["available"] else "unavailable"
            typer.echo(f"LLM {state} ({llm_report['reason']}).")


config_cli = typer.Typer(
    add_completion=False,
    pretty_exceptions_enable=False,
    help="Inspect the configuration file.",
)
cli.add_typer(config_cli, name="config")


@config_cli.command("check")
def config_check(
    config: ConfigOption = None,
    llm: LlmOption = None,
    init_directories: Annotated[
        bool,
        typer.Option("--init-directories", help="Also create missing data directories"),
    ] = False,
    check_llm: Annotated[
        bool,
        typer.Option(
            "--check-llm",
            help="Also report whether the LLM backend is usable (key present, "
            "CLI logged in); no API call",
        ),
    ] = False,
    as_json: Annotated[
        bool, typer.Option("--json", help="Print one JSON object on stdout")
    ] = False,
) -> None:
    """Validate settings and exit (78 when invalid)."""
    _check_config(config, init_directories, llm, check_llm, as_json)


@cli.command()
def worker(
    config: ConfigOption = None, llm: LlmOption = None, console: ConsoleOption = None
) -> None:
    """Run queued jobs until SIGTERM; one worker per database (ADR-054).

    The worker processes captured Sources (interpret, summarize), applies
    approvals, compiles the Wiki, derives Actions and alerts, probes the LLM
    gate and repairs the pipeline (``weaver.work.assemble``).
    """
    settings = _load(config, llm=llm)
    _require_database(settings)
    _server_guards()
    import logging

    import psycopg

    from weaver.config import ConfigError
    from weaver.db.cli import open_database
    from weaver.instance_lock import (
        EXIT_ALREADY_RUNNING,
        LegacyRunActive,
        refuse_legacy_run,
    )
    from weaver.jobs import service
    from weaver.jobs.worker import WorkerAlreadyRunning, WorkerLock
    from weaver.runtime.logs import configure_logging

    log_file = configure_logging(settings.log_root, process="worker", console=console)
    logger = logging.getLogger("weaver.worker")
    with open_database(
        settings,
        log=logger,
        max_size=service.worker_pool_size(),
        idle_in_transaction_timeout=service.IDLE_IN_TRANSACTION_SECONDS,
    ) as database:
        lock = WorkerLock(database.url)
        try:
            lock.acquire()
        except WorkerAlreadyRunning:
            logger.error("another worker holds this database's worker lock; exiting")
            typer.echo(
                "Error: another weaver worker is running on this database", err=True
            )
            raise typer.Exit(code=EXIT_ALREADY_RUNNING) from None
        except psycopg.Error as error:
            logger.error("database unavailable (%s)", type(error).__name__)
            typer.echo(
                f"Error: database unavailable ({type(error).__name__})", err=True
            )
            raise typer.Exit(code=1) from None
        try:
            try:
                refuse_legacy_run(settings.state_root)
            except LegacyRunActive:
                logger.error("weaver.lock is held (an older `weaver run`?); exiting")
                typer.echo(
                    "Error: another process holds weaver.lock: an older "
                    "`weaver run` or an offline command. Stop it (`weaver "
                    "uninstall-agent` removes the old agent) before starting "
                    "the worker.",
                    err=True,
                )
                raise typer.Exit(code=EXIT_ALREADY_RUNNING) from None
            try:
                process = service.build_worker_process(
                    database, settings, owner=lock.held
                )
                process.services.start()
            except ConfigError as error:
                logger.critical("worker setup refused: %s", error)
                typer.echo(f"Error: {error}", err=True)
                _hold_when_supervised()
                raise typer.Exit(code=EX_CONFIG) from None
            except Exception as error:
                logger.critical("worker setup failed: %s", type(error).__name__)
                typer.echo(
                    f"Error: worker setup failed ({type(error).__name__}); "
                    f"see {log_file}",
                    err=True,
                )
                raise typer.Exit(code=1) from None
            runner = process.worker
            runner.install_signal_handlers()
            logger.info("worker %s started", runner.worker_id)
            runner.run()
            logger.info("worker %s stopped", runner.worker_id)
        finally:
            lock.release()
    if runner.lost_ownership:
        typer.echo("Error: the worker lost its database lock and stopped", err=True)
        raise typer.Exit(code=1)
    if runner.lane_failed:
        typer.echo("Error: a worker thread stopped unexpectedly; see the log", err=True)
        raise typer.Exit(code=1)


@cli.command()
def scheduler(config: ConfigOption = None, console: ConsoleOption = None) -> None:
    """Register due scheduled jobs until SIGTERM (ADR-054)."""
    settings = _load(config)
    _require_database(settings)
    _server_guards()
    import logging

    from weaver.db.cli import open_database
    from weaver.jobs import service
    from weaver.jobs.worker import install_stop_signals
    from weaver.runtime.logs import configure_logging

    configure_logging(settings.log_root, process="scheduler", console=console)
    logger = logging.getLogger("weaver.scheduler")
    with open_database(
        settings,
        log=logger,
        max_size=service.SCHEDULER_POOL_SIZE,
        idle_in_transaction_timeout=service.IDLE_IN_TRANSACTION_SECONDS,
    ) as database:
        runner = service.build_scheduler(database, settings)
        install_stop_signals(runner.stop, "scheduler")
        logger.info("scheduler started")
        runner.run()
        logger.info("scheduler stopped")


@cli.command()
def reextract(
    config: ConfigOption = None,
    llm: LlmOption = None,
    apply: Annotated[
        bool, typer.Option("--apply", help="Apply a saved plan without LLM calls")
    ] = False,
    source: Annotated[
        str | None, typer.Option("--source", help="Plan only this source ID")
    ] = None,
    json_output: Annotated[
        bool, typer.Option("--json", help="Machine-readable report")
    ] = False,
    yes: Annotated[
        bool,
        typer.Option("--yes", help="Confirm apply/discard; required without a TTY"),
    ] = False,
    plan_out: Annotated[
        Path | None,
        typer.Option(
            "--plan-out",
            help="Save exact preview outside state_root (only preview write)",
        ),
    ] = None,
    plan: Annotated[
        Path | None, typer.Option("--plan", help="Previously reviewed plan to apply")
    ] = None,
    discard: Annotated[
        bool,
        typer.Option(
            "--discard-plan", help="Clear pending journal units; keeps committed facts"
        ),
    ] = False,
    resume: Annotated[
        Path | None,
        typer.Option("--resume", help="Continue an unfinished plan with its sources"),
    ] = None,
    limit: Annotated[
        int, typer.Option("--limit", min=1, help="Max new LLM sources in this run")
    ] = 30,
) -> None:
    """Preview saved approvals, or apply a fingerprinted plan with no model.

    API previews use memory accounting; CLI auth/cache and temporary protocol
    files retain their normal behavior. Apply requires --plan PATH.
    """
    import json
    from contextlib import ExitStack, nullcontext

    import psycopg

    from weaver.action import ActionOutbox
    from weaver.archive import ArchiveIndex
    from weaver.db.cli import open_database
    from weaver.instance_lock import AlreadyRunning, server_stopped
    from weaver.llm import create_client
    from weaver.llm.policy_archive import configured_policy
    from weaver.loom.reextract import (
        apply_report,
        discard_plan,
        load_plan,
        render,
        save_plan,
        wiki_root,
    )
    from weaver.loom.reextract import reextract as execute
    from weaver.spinner.pipeline import SpinnerResults

    settings = _load(config, llm=llm)
    mutation = apply or discard
    if mutation:
        import shlex

        root = shlex.quote(str(settings.state_root))
        typer.echo(
            f"적용 전 백업: cp -a {root} {shlex.quote(str(settings.state_root) + '.backup')} (worker를 중지한 뒤 실행)",
            err=True,
        )
        if not yes:
            if not sys.stdin.isatty():
                typer.echo(
                    "Error: non-interactive apply/discard requires --yes", err=True
                )
                raise typer.Exit(2)
            if not typer.confirm("state_root 백업을 완료했으며 변경을 적용합니까?"):
                raise typer.Exit(2)
    else:
        typer.echo(
            "미리보기: Weaver 상태·사전·원장을 쓰지 않으며 --plan-out만 선택한 파일에 씁니다; LLM 과금 및 CLI 자체 인증/캐시·임시 파일 동작은 유지됩니다.",
            err=True,
        )
    try:
        with (
            server_stopped(settings.state_root, settings.database.url)
            if mutation
            else nullcontext(),
            ExitStack() as stack,
        ):
            if discard and (apply or plan or plan_out):
                raise ValueError(
                    "--discard-plan은 --apply/--plan/--plan-out과 함께 사용할 수 없습니다"
                )
            database = stack.enter_context(open_database(settings))
            if discard:
                count = discard_plan(database, source)
                typer.echo(
                    json.dumps({"discarded": count})
                    if json_output
                    else f"대기 계획 {count}개 정리; 반영된 Thread는 유지됩니다. 다시 계획하십시오."
                )
                return
            outbox = ActionOutbox(database)
            spinner = SpinnerResults(database)
            if apply:
                if plan is None or plan_out is not None or source is not None:
                    raise ValueError(
                        "--apply --plan PATH 필요 (--source/--plan-out 제외)"
                    )
                report = apply_report(
                    settings.state_root,
                    load_plan(plan),
                    database=database,
                    outbox=outbox,
                    spinner=spinner,
                    archive=ArchiveIndex(database),
                    default_sphere=settings.reference.default_sphere,
                )
            else:
                if plan is not None:
                    raise ValueError("--plan에는 --apply가 필요합니다")
                report = execute(
                    settings.state_root,
                    wiki_root(settings),
                    create_client(
                        settings.llm,
                        state_root=settings.state_root,
                        database=database,
                        dry_run=True,
                        policy=configured_policy(settings, database),
                    ),
                    outbox=outbox,
                    spinner=spinner,
                    database=database,
                    source=source,
                    timezone=settings.time.timezone,
                    default_sphere=settings.reference.default_sphere,
                    resume=load_plan(resume) if resume else None,
                    limit=limit,
                    daily_cap=settings.llm.max_cli_calls_per_day,
                )
                if plan_out:
                    save_plan(plan_out, settings.state_root, report)
    except AlreadyRunning:
        typer.echo(
            "Error: a weaver worker (or old server) is running; stop it before "
            "apply/discard",
            err=True,
        )
        raise typer.Exit(3) from None
    except (ValueError, OSError, psycopg.Error) as error:
        message = str(error) if isinstance(error, ValueError) else type(error).__name__
        typer.echo(
            json.dumps({"error": message}, ensure_ascii=False)
            if json_output
            else f"Error: {message}",
            err=not json_output,
        )
        raise typer.Exit(2) from None
    typer.echo(report.model_dump_json() if json_output else render(report))
    if report.errors or any(item.error for item in report.sources):
        raise typer.Exit(1)


class ServerProcess(StrEnum):
    api = "api"
    worker = "worker"
    scheduler = "scheduler"


ProcessOption = Annotated[
    list[ServerProcess] | None,
    typer.Option(
        "--process",
        help="Server process to install or remove (repeatable; default: all three)",
    ),
]


@cli.command("install-agent")
def install_agent(
    config: ConfigOption = None,
    llm: LlmOption = None,
    process: ProcessOption = None,
    python: Annotated[
        str | None,
        typer.Option(
            "--python", help="Absolute interpreter (default: this one, unresolved)"
        ),
    ] = None,
    print_only: Annotated[
        bool, typer.Option("--print", help="Print the plists without installing")
    ] = False,
) -> None:
    """Install and start user LaunchAgents (~/Library/LaunchAgents), one per
    server process; removes the agent of the old ``weaver run``."""
    from weaver.runtime import launchd

    settings = _load(config, llm=llm)
    interpreter = Path(python) if python else Path(sys.executable).absolute()
    if not interpreter.is_absolute() or not interpreter.is_file():
        raise typer.BadParameter("python: expected an existing absolute path")
    for name, directory in (
        ("state_root", settings.state_root),
        ("log_root", settings.log_root),
    ):
        if not directory.is_dir():
            typer.echo(f"Error: {name} does not exist; run --init-directories")
            raise typer.Exit(code=EX_CONFIG)
    processes = [item.value for item in process or list(ServerProcess)]
    plists = {
        name: launchd.render_plist(
            python=interpreter,
            config_file=settings.config_file,
            log_root=settings.log_root,
            working_directory=settings.state_root,
            process=name,
            llm_backend=llm.value if llm is not None and name == "worker" else None,
        )
        for name in processes
    }
    if "worker" in plists:
        _warn_llm_under_launchd(settings, plists["worker"])
    if print_only:
        for plist in plists.values():
            typer.echo(plist.decode("utf-8"), nl=False)
        return
    try:
        if launchd.remove_legacy(home=Path.home(), launchctl=launchd.run_launchctl):
            typer.echo("Removed the old weaver run LaunchAgent")
        for name, plist in plists.items():
            target = launchd.install(
                plist,
                home=Path.home(),
                launchctl=launchd.run_launchctl,
                label=launchd.label_of(name),
            )
            typer.echo(f"Installed {target}")
    except launchd.LaunchdError as error:
        typer.echo(f"Error: {error}", err=True)
        raise typer.Exit(code=1) from None


def _warn_llm_under_launchd(settings: "ServerConfig", plist: bytes) -> None:
    """launchd passes only the plist's EnvironmentVariables, not the shell's."""
    import plistlib

    from weaver.work.gate import llm_status

    environment = plistlib.loads(plist).get("EnvironmentVariables", {})
    llm = llm_status(settings.llm, environment)
    if not llm.available:
        typer.echo(
            f"Warning: under launchd the LLM stage will be skipped ({llm.reason}); "
            "set llm.api_key_file to a private key file (chmod 600).",
            err=True,
        )


@cli.command("uninstall-agent")
def uninstall_agent(process: ProcessOption = None) -> None:
    """Stop LaunchAgents and remove their plists (logs and state are kept)."""
    from weaver.runtime import launchd

    labels = [launchd.label_of(item.value) for item in process or list(ServerProcess)]
    if process is None:
        labels.append(launchd.LABEL)  # the old weaver run agent
    removed = 0
    for label in labels:
        try:
            removed += launchd.uninstall(
                home=Path.home(), launchctl=launchd.run_launchctl, label=label
            )
        except launchd.LaunchdError as error:
            typer.echo(f"Error: {label}: {error}; plist kept", err=True)
            raise typer.Exit(code=1) from None
    typer.echo(
        f"Removed {removed} LaunchAgents." if removed else "LaunchAgents not installed."
    )


@cli.command()
def status(config: ConfigOption = None, llm: LlmOption = None) -> None:
    """Show the LaunchAgents and, from the database, the worker, the LLM gate,
    jobs and recent failures."""
    import json

    from weaver.runtime import launchd
    from weaver.runtime.logs import log_name

    settings = _load(config, llm=llm)
    for name in launchd.PROCESSES:
        state = launchd.status(
            launchctl=launchd.run_launchctl, label=launchd.label_of(name)
        )
        typer.echo(f"launchd {name}: {state}")
    if settings.database.url is None:
        typer.echo("database: not configured")
    else:
        import psycopg

        from weaver.db.cli import open_database
        from weaver.work.status import status_report

        try:
            with open_database(settings) as database:
                report = status_report(database)
            typer.echo(json.dumps(report, ensure_ascii=True, indent=2))
        except psycopg.Error as error:
            typer.echo(f"database: unavailable ({type(error).__name__})")
    for name in launchd.PROCESSES:
        typer.echo(f"log {name}: {settings.log_root / log_name(name)}")
    if settings.wiki.enabled:
        from weaver.wiki.home import VaultNotIgnored, check_vault_ignored

        try:
            check_vault_ignored(
                settings.wiki.vault_root or settings.vault_root, settings.wiki.folder
            )
            typer.echo("wiki home: ignored or not a git vault")
        except VaultNotIgnored as error:
            typer.echo(f"wiki home: {error}")


@cli.command()
def api(
    config: ConfigOption = None,
    web_port: Annotated[
        int, typer.Option("--web-port", min=1, max=65535, help="Web UI port")
    ] = 8765,
    web_host: Annotated[
        str, typer.Option("--web-host", help="Web UI loopback address")
    ] = "127.0.0.1",
    static_dir: Annotated[
        Path | None,
        typer.Option(envvar="WEAVER_WEB_DIR", help="Built web UI (web/out)"),
    ] = None,
    console: ConsoleOption = None,
) -> None:
    """Serve the phone API, the local web UI and the collector capture
    listener in one process until SIGTERM (ADR-054).

    The phone listener uses the configured tailnet address only, over HTTPS,
    and fails closed: if that address is not assigned, nothing starts. Without
    [mobile] bind only the web UI and the collector listener run.
    """
    _server_guards()
    import os

    from weaver.api.process import (
        ListenerConflict,
        check_web_host,
        check_web_listener,
    )

    try:
        check_web_host(web_host)
    except ListenerConflict as error:
        raise typer.BadParameter(str(error)) from None
    os.umask(0o077)
    settings = _load(config)
    try:
        check_web_listener(settings, web_host, web_port)
    except ListenerConflict as error:
        raise typer.BadParameter(str(error)) from None
    _require_database(settings)
    if static_dir is None:
        candidate = Path(__file__).resolve().parents[3] / "web" / "out"
        if candidate.is_dir():
            static_dir = candidate
    if static_dir is None:
        typer.echo(
            "Warning: web/out missing; API only. Run pnpm --dir web build.", err=True
        )
    elif not static_dir.is_dir():
        raise typer.BadParameter("static-dir must be an existing directory")

    from weaver.api import process
    from weaver.runtime.logs import configure_logging

    configure_logging(settings.log_root, process="api", console=console)
    code = process.run(
        settings, web_host=web_host, web_port=web_port, static_dir=static_dir
    )
    if code:
        raise typer.Exit(code=code)


def main(argv: Sequence[str] | None = None) -> int:
    """Invoke the CLI, retaining a return code for successful programmatic calls."""
    try:
        cli(
            args=list(argv) if argv is not None else None,
            prog_name="python -m weaver.app",
        )
    except SystemExit as error:
        if error.code != 0:
            raise
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
