"""``weaver jobs``: operator commands over the job queue."""

from typing import Annotated

import typer

jobs_cli = typer.Typer(
    add_completion=False, pretty_exceptions_enable=False, no_args_is_help=True
)


@jobs_cli.command("retry")
def retry(
    job_id: Annotated[int, typer.Argument(help="ID of a failed job")],
    config: Annotated[
        str | None,
        typer.Option("--config", help="TOML file (overrides WEAVER_CONFIG)"),
    ] = None,
) -> None:
    """Queue a failed job again with all its attempts.

    A stopped approval (``review.apply``; the phone shows ``apply_stopped``)
    is not retried by itself: this queues it again and its operation waits
    again. Safe while the worker runs.
    """
    from weaver.app import _load
    from weaver.db.cli import open_database
    from weaver.work.reviews import APPLY, reopen

    settings = _load(config)
    with open_database(settings) as database:
        try:
            with database.uow() as uow:
                job = uow.jobs.get(job_id)
                if job is None:
                    raise ValueError("unknown job")
                if job.state != "failed":
                    raise ValueError("only a failed job can be retried")
                if job.kind == APPLY:
                    reopen(uow, job)
                retried = uow.jobs.retry(job_id)
        except ValueError as error:
            typer.echo(f"Error: {error}", err=True)
            raise typer.Exit(2) from None
    typer.echo(f"Queued job {retried.id} ({retried.kind}) again")
