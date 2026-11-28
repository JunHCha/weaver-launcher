"""Source maintenance commands; preview is always the default."""

from collections import Counter
from datetime import datetime
from typing import TYPE_CHECKING, Annotated

import typer

if TYPE_CHECKING:
    from weaver.runtime.source_retry import RetryTarget

sources_cli = typer.Typer(add_completion=False, help="Inspect and recover Sources.")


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


@sources_cli.command("retry")
def retry(
    config: Annotated[str | None, typer.Option("--config")] = None,
    apply: Annotated[bool, typer.Option("--apply")] = False,
    error_class: Annotated[str | None, typer.Option("--error-class")] = None,
    status: Annotated[str, typer.Option("--status")] = "failed",
    since: Annotated[
        str | None, typer.Option("--since", help="Inclusive captured_at, ISO timezone")
    ] = None,
    until: Annotated[
        str | None, typer.Option("--until", help="Exclusive captured_at, ISO timezone")
    ] = None,
    source_ids: Annotated[list[str] | None, typer.Option("--source-id")] = None,
    limit: Annotated[int | None, typer.Option("--limit", min=1)] = None,
    allow_unreadable_packages: Annotated[
        bool,
        typer.Option(
            "--allow-unreadable-packages",
            help="Apply despite unreadable package rows, after checking them",
        ),
    ] = False,
) -> None:
    """Preview eligible Sources; --apply also requires interactive confirmation.

    Stop the server before applying. Completed Sources and any Source with a
    review package are excluded. Unreadable package rows make --apply refuse,
    because their Sources cannot be excluded. LLM daily limits remain in force
    after restart.
    """
    import sqlite3

    from weaver.app import _load
    from weaver.runtime import EXIT_ALREADY_RUNNING, AlreadyRunning, InstanceLock
    from weaver.runtime.source_retry import reset_targets, select_targets

    settings = _load(config)
    start, end = _date(since), _date(until)

    unreadable_packages: list[str] = []

    def select() -> "list[RetryTarget]":
        unreadable: list[str] = []
        unreadable_packages.clear()
        excluded: dict[str, str] = {}
        targets = select_targets(
            settings.state_root,
            settings.archive_root,
            status=status,
            error_class=error_class,
            since=start,
            until=end,
            source_ids=tuple(source_ids or ()),
            limit=limit,
            unreadable=unreadable,
            unreadable_packages=unreadable_packages,
            excluded=excluded,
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

    try:
        if not apply:
            _preview(select(), limit)
            typer.echo("Preview only. Use --apply to reset runtime progress.")
            return
        with InstanceLock(settings.state_root / "weaver.lock"):
            targets = select()
            _preview(targets, limit)
            if unreadable_packages and not allow_unreadable_packages:
                typer.echo(
                    "Error: refusing to apply with unreadable package rows; a Source"
                    " with a review package could be reset. Check those rows, then"
                    " use --allow-unreadable-packages.",
                    err=True,
                )
                raise typer.Exit(1)
            if not targets:
                return
            typer.confirm("Reset these Sources for retry?", abort=True)
            count = reset_targets(settings.state_root, targets)
            typer.echo(f"Reset {count} Sources. Start the server to process them.")
    except AlreadyRunning:
        typer.echo("Error: stop the Weaver server before applying retries.", err=True)
        raise typer.Exit(EXIT_ALREADY_RUNNING) from None
    except (ValueError, OSError, sqlite3.Error) as error:
        typer.echo(f"Error: {error}", err=True)
        raise typer.Exit(1) from None
