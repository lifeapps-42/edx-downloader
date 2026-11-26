# edx-downloader

A CLI tool to download videos and transcripts from your [edX](https://www.edx.org) courses.

> **v2.0** is a complete rewrite. It uses the official edX mobile API instead of
> HTML scraping, making it faster, more reliable, and capable of downloading
> transcripts in any language. See the [v1 branch](https://github.com/rehmatworks/edx-downloader/tree/v1)
> for the legacy version.

## Installation

The upstream installation command is `pip install edx-downloader`. For this fork’s JSON commands, install from its checkout with Python 3.10 or later.

```bash
git clone https://github.com/lifeapps-42/edx-downloader.git
cd edx-downloader
python -m pip install .
```

For courses with YouTube-hosted videos, install the existing optional dependency from the same checkout:

```bash
python -m pip install ".[youtube]"
```

## Quick Start

```bash
# 1. Log in (you'll be prompted for credentials)
edx-dl login

# 2. List your enrolled courses
edx-dl courses

# 3. Download a course
edx-dl download "course-v1:HarvardX+CS50+X"
```

## Commands

### `edx-dl login`

Authenticate with edX. Your JWT token is saved to `~/.edx-dl/config.json`
and refreshed automatically when it expires.

```bash
edx-dl login
# Email: you@example.com
# Password: ****
```

### `edx-dl status` and `edx-dl logout`

Use `edx-dl status` to display the current username. The CLI checks the saved token locally and attempts a refresh if it is expiring. Use `edx-dl logout` to remove the local session. You can run logout offline or repeat it when already signed out.

```sh
edx-dl status --json
# {"type":"result","data":{"username":"alex"}}
edx-dl logout --json
# {"type":"result","data":{"username":null}}
```

After logout, `status --json` also returns a null username. A temporary refresh failure returns an error. Apps can show the account name from either a successful login or a later status query.

### `edx-dl courses`

List all courses you are enrolled in, showing Course IDs you can use
with the download command.

```bash
edx-dl courses
```

### `edx-dl download`

Download all videos and transcripts for a course.

```bash
# By course ID
edx-dl download "course-v1:HarvardX+CS50+X"

# By full URL
edx-dl download "https://courses.edx.org/courses/course-v1:HarvardX+CS50+X/course/"
```

#### Options

| Flag | Default | Description |
|------|---------|-------------|
| `-o`, `--output` | `./downloads` | Output directory |
| `-q`, `--quality` | `high` | Video quality: `high` (720p) or `medium` (360p) |
| `-s`, `--subs` | `en` | Transcript languages (comma-separated, or `all`) |

#### Examples

```bash
# Download with English + Spanish subtitles to a custom folder
edx-dl download "course-v1:HarvardX+CS50+X" -s "en,es" -o ~/courses

# Download all available transcript languages at 360p
edx-dl download "course-v1:HarvardX+CS50+X" -q medium -s all

# Resume an interrupted download (already-downloaded files are skipped)
edx-dl download "course-v1:HarvardX+CS50+X"
```

## Machine-readable output

The standalone [JSON CLI contract](docs/json-cli-contract.md) specifies the inputs, record types, event order, error codes and exit codes for wrapper implementations.

Pass `--json` after the command name. The CLI writes UTF-8 JSON to stdout and flushes each record after its newline. Read stderr separately for optional diagnostics. Commands without the flag use the interactive terminal output.

### Login and enrolled courses

```sh
# Have the calling process pipe one password line into this command.
edx-dl login --json --email you@example.com
edx-dl courses --json
```

For `login --json`, supply `--email` and pipe one UTF-8 password line to stdin. LF and CRLF line endings are removed, and spaces are preserved. A final line ending at EOF also works. An empty password, invalid UTF-8 or an interactive stdin returns `invalid_arguments`. An explicit `--password` takes precedence and bypasses stdin, but places the password in the process arguments. Interactive `edx-dl login` prompts for missing credentials and hides password entry.

For example, a Dart caller can write the password directly to the child's pipe:

```dart
import 'dart:convert';
import 'dart:io';

Future<(int, Map<String, dynamic>)> login(String email, String password) async {
  final child = await Process.start('edx-dl', ['login', '--json', '--email', email]);
  final stdoutText = child.stdout.transform(utf8.decoder).join();
  final stderrDone = child.stderr.drain<void>();
  child.stdin.add(utf8.encode('$password\n'));
  await child.stdin.close();
  final text = await stdoutText;
  await stderrDone;
  return (await child.exitCode, jsonDecode(text) as Map<String, dynamic>);
}
```

Each invocation writes one object. Login returns the username after saving the session. Courses returns one entry per course ID in enrollment order, or an empty array. Example responses, one per invocation:

```jsonl
{"type":"result","data":{"username":"alex"}}
{"type":"error","error":{"code":"invalid_credentials","message":"edX rejected the email or password."}}
{"type":"result","data":{"courses":[{"id":"course-v1:HarvardX+CS50+X","name":"CS50","org":"HarvardX"}]}}
{"type":"error","error":{"code":"auth_required","message":"Run edx-dl login to continue."}}
```

### Whole-course download

```sh
edx-dl download --json "course-v1:HarvardX+CS50+X" --subs en --output ./downloads
```

Read stdout as JSON Lines while the process runs. In Dart, use `child.stdout.transform(utf8.decoder).transform(const LineSplitter())`, decode each line with `jsonDecode`, and drain stderr concurrently. A course with one video and one published English transcript could produce:

```jsonl
{"type":"started","course_id":"course-v1:HarvardX+CS50+X","title":"CS50","total_files":2}
{"type":"file_started","id":1,"kind":"video","path":"CS50/01 - Week 0/01 - Lecture/01 - Intro.mp4"}
{"type":"progress","id":1,"bytes_done":65536,"bytes_total":1048576}
{"type":"file_finished","id":1,"status":"downloaded"}
{"type":"file_started","id":2,"kind":"transcript","path":"CS50/01 - Week 0/01 - Lecture/01 - Intro [en].srt","lang":"en"}
{"type":"file_finished","id":2,"status":"failed","error":{"code":"http_error","message":"HTTP request failed.","http_status":503}}
{"type":"result","data":{"status":"partial","total_files":2,"downloaded":1,"existing":0,"failed":1,"unavailable":0}}
```

- `started.total_files` counts one video per video block plus each requested transcript with a published URL. `--subs all` selects every published language. A video without a downloadable source still counts.
- `file_started.id` is unique within the run. Paths are relative to `--output` and use forward slashes. Transcripts also carry `lang`.
- `progress.bytes_done` counts bytes written for the current HTTP download. `bytes_total` is `null` when the decoded size is unknown. Updates are throttled, so a final byte count is optional. YouTube downloads report file start and finish only.
- `file_finished.status` is `downloaded`, `existing` (a nonempty file was already present), `failed` (the transfer failed), or `unavailable` (no usable source or required tool). The latter two include an `error` object. For overall progress, count all finished files and divide by `total_files` when it is positive.

### Completion and errors

| Exit code | Final record | Meaning |
| --- | --- | --- |
| 0 | `result` | Login, status, logout or course listing succeeded, or download status is `complete`. An empty download plan also completes with zero counts. |
| 1 | `error` | The operation could not finish. An error fetching the course structure can occur before `started`. |
| 2 | `error` | Invalid invocation, with code `invalid_arguments`. Use `--help` separately for human-readable help. |
| 3 | `result` | Download status is `partial`. The plan was processed and at least one file failed or was unavailable, possibly every file. |

Use `error.code` for program logic and `error.message` for diagnostics. Command errors include `invalid_arguments`, `invalid_credentials`, `auth_required`, `course_unavailable`, `http_error`, `network_error`, `io_error`, `invalid_data` and `internal_error`. File-specific reasons also include `web_only`, `no_video_source`, `yt_dlp_missing` and `yt_dlp_failed`. An `http_error` includes the numeric `http_status`.

Check the terminal record **and** the exit code. A stream that ends early, contains malformed JSON, or has a mismatched exit code indicates a process or protocol failure. Downloading again with the same output directory skips existing nonempty files and retries missing files.

## Output Structure

```
downloads/
└── CS50s Introduction to Computer Science/
    ├── 01 - Week 0/
    │   ├── 01 - Lecture/
    │   │   ├── 01 - Introduction.mp4
    │   │   ├── 01 - Introduction [en].srt
    │   │   └── 01 - Introduction [es].srt
    │   └── 02 - Problem Set/
    │       └── ...
    └── 02 - Week 1/
        └── ...
```

## Features

- **Fast**: Single API call retrieves the entire course structure (no HTML scraping)
- **Reliable**: Uses the stable edX mobile API with JWT authentication
- **Transcripts**: Download subtitles in any available language
- **Quality choice**: Pick between 720p and 360p MP4 downloads
- **Resume support**: Re-run the same command to skip already-downloaded files
- **YouTube fallback**: Automatically uses `yt-dlp` for YouTube-hosted videos (if installed)
- **Auto token refresh**: JWT tokens are refreshed automatically, even during long downloads
- **Smart naming**: Falls back to section names when video blocks have generic titles

## Requirements

- Python 3.10+
- An [edX](https://www.edx.org) account enrolled in the course(s) you want to download

## Disclaimer

This tool is intended to help learners download course videos for offline study.
Do not use it to redistribute copyrighted content. You are responsible for
complying with edX's terms of service.

## License

MIT
