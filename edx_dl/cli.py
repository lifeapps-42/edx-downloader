from __future__ import annotations

import sys
from contextlib import contextmanager, nullcontext
from pathlib import Path
from typing import Any, Iterator, Optional
from urllib.parse import urljoin

import typer
from rich.console import Console
from rich.table import Table

from edx_dl import client, downloader
from edx_dl.client import EdxAuthError, EdxNotEnrolledError
from edx_dl.json_output import DownloadEvents, emit, error_details

app = typer.Typer(
    name="edx-dl",
    help="Download videos and transcripts from your edX courses.",
    add_completion=False,
)
console = Console()


@contextmanager
def _request(json_mode: bool, status: str = "") -> Iterator[None]:
    with console.status(status) if status and not json_mode else nullcontext():
        try:
            yield
        except (EdxAuthError, EdxNotEnrolledError) as exc:
            if json_mode:
                raise
            console.print(f"[bold red]Error:[/bold red] {exc}")
            raise typer.Exit(1)


class InvalidArguments(ValueError):
    """A safe, user-facing argument error in JSON mode."""


def _stdin_password() -> str:
    if sys.stdin.isatty():
        raise InvalidArguments("Pipe the password to stdin or supply --password.")
    try:
        line = sys.stdin.buffer.readline().decode("utf-8")
    except UnicodeDecodeError:
        raise InvalidArguments("The password on stdin must be UTF-8.") from None
    if line.endswith("\r\n"):
        return line[:-2]
    return line.removesuffix("\n")


@app.command()
def login(
    email: Optional[str] = typer.Option(None, help="edX account email"),
    password: Optional[str] = typer.Option(None, help="edX account password"),
    json_mode: bool = typer.Option(False, "--json", help="Write a JSON result."),
) -> None:
    """Authenticate with edX and save credentials locally."""
    if json_mode:
        if not email:
            raise InvalidArguments("Supply --email.")
        if password is None:
            password = _stdin_password()
        if not password:
            raise InvalidArguments("Supply a nonempty password.")
        cfg = client.login(email, password)
        emit("result", data={"username": cfg["username"]})
        return

    if email is None:
        email = typer.prompt("Email")
    if password is None:
        password = typer.prompt("Password", hide_input=True)
    try:
        cfg = client.login(email, password)
        console.print(
            f"\n[bold green]Logged in as [cyan]{cfg['username']}[/cyan][/bold green]"
        )
        console.print(f"Token saved to {client.CONFIG_FILE}")
    except Exception as exc:
        console.print(f"\n[bold red]Login failed:[/bold red] {exc}")
        raise typer.Exit(1)


@contextmanager
def _session_errors(json_mode: bool) -> Iterator[None]:
    try:
        yield
    except Exception as exc:
        if json_mode:
            raise
        console.print(f"[bold red]Error:[/bold red] {error_details(exc)['message']}")
        raise typer.Exit(1) from exc


@app.command()
def status(
    json_mode: bool = typer.Option(False, "--json", help="Write a JSON result."),
) -> None:
    """Show the username for the current CLI session."""
    with _session_errors(json_mode):
        username = client.session_username()
    if json_mode:
        emit("result", data={"username": username})
    else:
        console.print(f"Logged in as {username}" if username else "Not logged in.", markup=False)


@app.command()
def logout(
    json_mode: bool = typer.Option(False, "--json", help="Write a JSON result."),
) -> None:
    """Remove the saved local session."""
    with _session_errors(json_mode):
        client.logout()
    if json_mode:
        emit("result", data={"username": None})
    else:
        console.print("Logged out locally.")


def _course_url(value: object) -> str | None:
    if isinstance(value, str) and value.strip():
        return urljoin(client.BASE_URL, value.strip())
    return None


def _json_courses(token: str, username: str) -> list[dict[str, Any]]:
    rows: dict[str, dict[str, Any]] = {}
    primary_seen = False
    pages = client.fetch_enrollment_pages(token, username, include_progress=True)
    for enrollment, is_primary in client.iter_enrollments_with_primary(pages):
        course = enrollment.get("course", {})
        cid = course.get("id", "")
        if cid not in rows:
            rows[cid] = {"enrollment": {}, "is_primary": False}
        row = rows[cid]
        if is_primary and not primary_seen:
            row["is_primary"] = True
            primary_seen = True
        for key, value in course.items():
            row.setdefault(key, value)
        for key, value in enrollment.items():
            if key != "course":
                row["enrollment"].setdefault(key, value)

    for row in rows.values():
        for key in ("id", "name", "org"):
            row.setdefault(key, "")
        media = row.get("media")
        image = media.get("course_image") if isinstance(media, dict) else None
        uri = image.get("uri") if isinstance(image, dict) else None
        row["image_url"] = _course_url(uri) or _course_url(row.get("course_image"))
        row["about_url"] = _course_url(row.get("course_about"))
    return list(rows.values())


@app.command()
def courses(
    json_mode: bool = typer.Option(False, "--json", help="Write a JSON result."),
) -> None:
    """List all courses you are enrolled in."""
    with _request(json_mode):
        token, username = client.ensure_token()
    with _request(json_mode, "Fetching enrolled courses..."):
        if json_mode:
            emit("result", data={"courses": _json_courses(token, username)})
            return
        enrollments = client.fetch_enrollments(token, username)

    rows = []
    seen: set[str] = set()
    for enrollment in enrollments:
        course = enrollment.get("course", {})
        cid = course.get("id", "")
        if cid not in seen:
            seen.add(cid)
            rows.append({"id": cid, "name": course.get("name", ""), "org": course.get("org", "")})

    if not rows:
        console.print("[yellow]No enrolled courses found.[/yellow]")
        raise typer.Exit()

    table = Table(title="Enrolled Courses", show_lines=True)
    table.add_column("#", style="dim", width=4)
    table.add_column("Course ID", style="cyan", max_width=50)
    table.add_column("Name", style="green")
    table.add_column("Org", style="magenta")

    for idx, row in enumerate(rows, start=1):
        table.add_row(str(idx), row["id"], row["name"], row["org"])

    console.print(table)
    console.print(
        "\n[dim]Use the Course ID above with the download command:[/dim]"
    )
    console.print("[dim]  edx-dl download <course-id>[/dim]\n")


@app.command()
def download(
    course: str = typer.Argument(
        help=(
            "Course ID (e.g. course-v1:HarvardX+CS50+X) or a full edX course URL."
        )
    ),
    output: Path = typer.Option(
        Path("./downloads"),
        "--output", "-o",
        help="Base output directory for downloaded files.",
    ),
    quality: str = typer.Option(
        "high",
        "--quality", "-q",
        help="Video quality: high (720p mp4), medium (360p mp4), or low (360p).",
    ),
    subtitles: str = typer.Option(
        "en",
        "--subs", "-s",
        help="Comma-separated transcript language codes (e.g. en,es,fr). Use 'all' for every available language.",
    ),
    json_mode: bool = typer.Option(False, "--json", help="Stream JSON Lines events."),
) -> None:
    """Download all videos and transcripts for a course."""
    if json_mode and quality not in downloader.QUALITY_PREF:
        raise InvalidArguments("Quality must be high, medium or low.")
    if not json_mode:
        with _request(False):
            token, username = client.ensure_token()
    try:
        course_id = client.parse_course_id(course)
    except ValueError as exc:
        if json_mode:
            raise InvalidArguments("Supply a course ID or a full edX course URL.") from exc
        console.print(f"[bold red]Error:[/bold red] {exc}")
        raise typer.Exit(1)

    if json_mode:
        token, username = client.ensure_token()
    else:
        console.print(f"\n[bold]Course:[/bold] [cyan]{course_id}[/cyan]")
    with _request(json_mode, "Fetching course structure..."):
        data = client.fetch_course_blocks(token, username, course_id)

    blocks = data.get("blocks", {})
    root_id = data.get("root", "")
    if not blocks or not root_id:
        if json_mode:
            raise ValueError("Missing course blocks.")
        console.print("[red]Could not retrieve course blocks.[/red]")
        raise typer.Exit(1)

    items = downloader.build_course_tree(blocks, root_id)

    video_count = len(items)
    root_name = blocks.get(root_id, {}).get("display_name", course_id)
    if not json_mode:
        console.print(f"[bold]Title:[/bold] {root_name}")
        console.print(f"[bold]Videos:[/bold] {video_count}")
        if video_count == 0:
            console.print("[yellow]No videos found in this course.[/yellow]")
            raise typer.Exit()

    if subtitles.strip().lower() == "all":
        languages = sorted({lang for item in items for lang in item["transcripts"]})
        subtitle_label = "all available languages"
    else:
        languages = [s.strip() for s in subtitles.split(",") if s.strip()]
        subtitle_label = ", ".join(languages)
    if not json_mode:
        console.print(f"[bold]Subtitles:[/bold] {subtitle_label}")
        console.print(f"[bold]Quality:[/bold] {quality}")
        console.print(f"[bold]Output:[/bold] {output.resolve()}\n")

    events = DownloadEvents(course_id, root_name) if json_mode else None
    downloader.download_course(
        items,
        output_dir=output,
        quality=quality,
        token=token,
        transcript_langs=list(dict.fromkeys(languages)) if json_mode else languages,
        events=events,
    )
    if events is not None and events.finish():
        raise typer.Exit(3)


def _mode_flags(command: str, args: list[str]) -> set[str]:
    # Typer normally prints usage errors before invoking the command. Select its
    # error handler early without mistaking an option value for a flag.
    value_options = {
        "login": {"--email", "--password"},
        "download": {"-o", "--output", "-q", "--quality", "-s", "--subs"},
    }.get(command, set())
    flags = set()
    arguments = iter(args)
    for arg in arguments:
        if arg == "--":
            break
        if arg in value_options:
            next(arguments, None)
        elif arg in {"--json", "--help"}:
            flags.add(arg)
    return flags


def main() -> None:
    command = sys.argv[1] if len(sys.argv) > 1 else ""
    flags = _mode_flags(command, sys.argv[2:])
    if command not in {"login", "status", "logout", "courses", "download"} or "--json" not in flags:
        app()
        return

    try:
        if "--help" in flags:
            raise InvalidArguments("Use --help on its own to display command help.")
        exit_code = app(args=sys.argv[1:], standalone_mode=False)
    except InvalidArguments as exc:
        emit("error", error={"code": "invalid_arguments", "message": str(exc)})
        exit_code = 2
    except Exception as exc:
        if getattr(exc, "exit_code", None) == 2:  # Typer usage error
            emit("error", error={"code": "invalid_arguments", "message": "Invalid command arguments."})
            exit_code = 2
        else:
            emit("error", error=error_details(exc, login=command == "login"))
            exit_code = 1
    raise SystemExit(exit_code)


if __name__ == "__main__":
    main()
