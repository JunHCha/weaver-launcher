"""Source maintenance commands; preview is always the default."""

from collections import Counter
from collections.abc import Callable, Collection, Iterator
from contextlib import contextmanager
from datetime import datetime
from typing import TYPE_CHECKING, Annotated

import typer

if TYPE_CHECKING:
    from weaver.config import ServerConfig
    from weaver.db.database import Database
    from weaver.runtime.source_reprocess import Plan
    from weaver.runtime.source_retry import RetryTarget

sources_cli = typer.Typer(add_completion=False, help="Inspect and recover Sources.")

ConfigOption = Annotated[str | None, typer.Option("--config")]
ApplyOption = Annotated[bool, typer.Option("--apply")]
ErrorClassOption = Annotated[str | None, typer.Option("--error-class")]
StatusOption = Annotated[
    str,
    typer.Option(
        "--status",
        help="failed (final), retry (queued after a failed attempt) or"
        " waiting_llm (held for the LLM gate or policy)",
    ),
]
SinceOption = Annotated[
    str | None, typer.Option("--since", help="Inclusive captured_at, ISO timezone")
]
UntilOption = Annotated[
    str | None, typer.Option("--until", help="Exclusive captured_at, ISO timezone")
]
SourceIdOption = Annotated[list[str] | None, typer.Option("--source-id")]
LimitOption = Annotated[int | None, typer.Option("--limit", min=1)]
AllowPackagesOption = Annotated[
    bool,
    typer.Option(
        "--allow-unreadable-packages",
        help="Apply despite unreadable package rows, after checking them",
    ),
]
AllowThreadsOption = Annotated[
    bool,
    typer.Option(
        "--allow-unreadable-threads",
        help="Apply despite unreadable Fabric rows, after checking them",
    ),
]


def _date(value: str | None) -> datetime | None:
    if value is None:
        return None
    try:
        parsed = datetime.fromisoformat(value)
        if parsed.tzinfo is None:
            raise ValueError()
        return parsed
    except ValueError:
        raise typer.BadParameter("dates require ISO 8601 with a timezone") from None


def _preview(targets: "list[RetryTarget]", limit: int | None) -> None:
    typer.echo(f"Eligible Sources: {len(targets)} (limit: {limit or 'none'})")
    for reason, count in sorted(
        Counter(target.error_class or "(none)" for target in targets).items()
    ):
        typer.echo(f"  {reason}: {count}")
    if targets:
        dates = [target.captured_at for target in targets]
        typer.echo(
            f"Captured range: {min(dates).isoformat()} .. {max(dates).isoformat()}"
        )
    else:
        typer.echo("Captured range: (empty)")
    typer.echo("Order: archive arrival (oldest first); dates filter captured_at.")
    for target in targets:
        typer.echo(f"  {target.source_id}")


def _selector(
    settings: "ServerConfig",
    database: "Database",
    unreadable_packages: list[str],
    *,
    status: str,
    error_class: str | None,
    since: str | None,
    until: str | None,
    source_ids: list[str] | None,
    limit: int | None,
) -> "Callable[..., list[RetryTarget]]":
    """Selection shared by retry and reprocess; reports what it left out."""
    from weaver.runtime.source_retry import select_targets

    start, end = _date(since), _date(until)

    def select(approved: Collection[str] = ()) -> "list[RetryTarget]":
        unreadable: list[str] = []
        unreadable_packages.clear()
        excluded: dict[str, str] = {}
        targets = select_targets(
            database,
            status=status,
            error_class=error_class,
            since=start,
            until=end,
            source_ids=tuple(source_ids or ()),
            limit=limit,
            unreadable=unreadable,
            unreadable_packages=unreadable_packages,
            excluded=excluded,
            approved=approved,
        )
        for source_id in unreadable:
            typer.echo(f"Skipped unreadable archive row: {source_id}")
        if unreadable_packages:
            typer.echo(
                f"Unreadable package rows: {len(unreadable_packages)} skipped"
                f" ({', '.join(unreadable_packages)}); their Sources are not protected."
            )
        for source_id, reason in excluded.items():
            typer.echo(f"Excluded {source_id}: {reason}")
        return targets

    return select


def _refuse(rows: str, risk: str, option: str) -> None:
    typer.echo(
        f"Error: refusing to apply with unreadable {rows} rows; {risk}."
        f" Check those rows, then use {option}.",
        err=True,
    )
    raise typer.Exit(1)


@contextmanager
def _errors(action: str) -> Iterator[None]:
    import psycopg

    from weaver.instance_lock import EXIT_ALREADY_RUNNING, AlreadyRunning

    try:
        yield
    except AlreadyRunning:
        typer.echo(f"Error: stop the Weaver worker before applying {action}.", err=True)
        raise typer.Exit(EXIT_ALREADY_RUNNING) from None
    except (ValueError, OSError, psycopg.Error) as error:
        typer.echo(f"Error: {error}", err=True)
        raise typer.Exit(1) from None


@sources_cli.command("retry")
def retry(
    config: ConfigOption = None,
    apply: ApplyOption = False,
    error_class: ErrorClassOption = None,
    status: StatusOption = "failed",
    since: SinceOption = None,
    until: UntilOption = None,
    source_ids: SourceIdOption = None,
    limit: LimitOption = None,
    allow_unreadable_packages: AllowPackagesOption = False,
) -> None:
    """Preview eligible Sources; --apply also requires interactive confirmation.

    Stop the server before applying. Completed Sources and any Source with a
    review package are excluded. Unreadable package rows make --apply refuse,
    because their Sources cannot be excluded. LLM daily limits remain in force
    after restart.
    """
    from weaver.app import _load
    from weaver.db.cli import open_database
    from weaver.instance_lock import server_stopped
    from weaver.runtime.source_retry import reset_targets

    settings = _load(config)
    with open_database(settings) as database:
        unreadable_packages: list[str] = []
        select = _selector(
            settings,
            database,
            unreadable_packages,
            status=status,
            error_class=error_class,
            since=since,
            until=until,
            source_ids=source_ids,
            limit=limit,
        )
        with _errors("retries"):
            if not apply:
                _preview(select(), limit)
                typer.echo("Preview only. Use --apply to reset these Sources.")
                return
            with server_stopped(settings.state_root, database.url):
                targets = select()
                _preview(targets, limit)
                if unreadable_packages and not allow_unreadable_packages:
                    _refuse(
                        "package",
                        "a Source with a review package could be reset",
                        "--allow-unreadable-packages",
                    )
                if not targets:
                    return
                typer.confirm("Reset these Sources for retry?", abort=True)
                count = reset_targets(database, targets)
                typer.echo(f"Reset {count} Sources. Start the worker to process them.")


def _preview_plan(plan: "Plan", limit: int | None) -> None:
    from weaver.runtime.source_reprocess import estimate_llm_calls

    _preview(plan.targets, limit)
    typer.echo(f"Sources to reset: {len(plan.targets)}")
    typer.echo(f"pipeline_stage_run rows to back up (kept): {len(plan.stages)}")
    typer.echo(f"spinner_result rows to delete: {len(plan.spinner)}")
    typer.echo(f"pipeline_item rows to delete: {len(plan.pipeline)}")
    low, high = estimate_llm_calls(plan)
    count = str(low) if low == high else f"{low}..{high}"
    typer.echo(
        f"Estimated LLM calls to rebuild review documents: {count}"
        " (excluding retries, approval and Wiki)"
    )


@sources_cli.command("reprocess")
def reprocess(
    config: ConfigOption = None,
    apply: ApplyOption = False,
    error_class: ErrorClassOption = None,
    status: StatusOption = "failed",
    since: SinceOption = None,
    until: UntilOption = None,
    source_ids: SourceIdOption = None,
    limit: LimitOption = None,
    allow_unreadable_packages: AllowPackagesOption = False,
    allow_unreadable_threads: AllowThreadsOption = False,
) -> None:
    """Discard derived artifacts so Sources are processed again from Spinner.

    Previews by default. --apply needs a stopped server, backs up what it will
    change under state_root/backups and asks for confirmation; declining deletes
    that backup. Completed
    Sources and Sources with a review package or a Fabric Thread are excluded.
    Unreadable package or Fabric rows make --apply refuse.
    """
    from weaver.app import _load
    from weaver.db.cli import open_database
    from weaver.instance_lock import server_stopped
    from weaver.runtime import source_reprocess as service

    settings = _load(config)
    with open_database(settings) as database:
        unreadable_packages: list[str] = []
        unreadable_threads: list[str] = []
        select = _selector(
            settings,
            database,
            unreadable_packages,
            status=status,
            error_class=error_class,
            since=since,
            until=until,
            source_ids=source_ids,
            limit=limit,
        )

        def plan_now() -> "Plan":
            unreadable_threads.clear()
            approved = service.approved_sources(database, unreadable_threads)
            if unreadable_threads:
                typer.echo(
                    f"Unreadable Fabric rows: {len(unreadable_threads)} skipped"
                    f" ({', '.join(unreadable_threads)}); their Sources are not protected."
                )
            return service.build_plan(database, select(approved))

        with _errors("reprocess"):
            if not apply:
                _preview_plan(plan_now(), limit)
                typer.echo("Preview only. Use --apply to back up, delete and reset.")
                return
            with server_stopped(settings.state_root, database.url):
                plan = plan_now()
                _preview_plan(plan, limit)
                if unreadable_packages and not allow_unreadable_packages:
                    _refuse(
                        "package",
                        "a Source with a review package could be reprocessed",
                        "--allow-unreadable-packages",
                    )
                if unreadable_threads and not allow_unreadable_threads:
                    _refuse(
                        "Fabric",
                        "a Source with an approved Thread could be reprocessed",
                        "--allow-unreadable-threads",
                    )
                if not plan.targets:
                    return
                backup = service.back_up(settings.state_root, plan)
                typer.echo(f"Backup: {backup}")
                try:
                    typer.confirm(
                        "Delete these artifacts and reset the Sources?", abort=True
                    )
                except BaseException:  # declined, EOF or interrupt: nothing applied
                    service.discard_backup(backup)
                    typer.echo(f"거절, 백업 삭제: {backup}")
                    raise
                try:
                    done = service.apply(database, plan)
                except service.ReprocessError as error:
                    typer.echo(f"Error: {error}", err=True)
                    typer.echo(f"Backup: {backup}", err=True)
                    raise typer.Exit(1) from None
                for line in done:
                    typer.echo(line)
                typer.echo("Start the worker to process these Sources again.")
