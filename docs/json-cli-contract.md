# edx-dl JSON CLI contract

A wrapper starts one process per command. Use the command name to choose the result model and the record's `type` to choose the event or error model. All field names below are case-sensitive.

## Invocation

| Command and arguments | Input | Output |
| --- | --- | --- |
| `edx-dl login --json --email EMAIL` | One password line on stdin | One `result` or `error` |
| `edx-dl status --json` | Current local session, if any | One `result` or `error` |
| `edx-dl logout --json` | Current local session, if any | One `result` or `error` |
| `edx-dl courses --json` | Saved login session | One `result` or `error` |
| `edx-dl download --json COURSE [--output DIR] [--quality QUALITY] [--subs LANGS]` | Saved login session and course ID or full edX course URL | Stream of records for the whole course |

Pass arguments as separate strings when launching the process. Place `--json` after the command name. Request human-readable help in a separate invocation.

For login, write the password as UTF-8 to the child's stdin and close the pipe. The CLI reads the first line, removes its LF or CRLF terminator and preserves spaces. A nonempty final line ending at EOF is valid. Missing email, an empty password, invalid UTF-8 or a terminal in place of the password pipe yields `invalid_arguments`. An explicit `--password PASSWORD` takes precedence and bypasses stdin. Use the pipe to keep the password out of process arguments. Successful login saves the session under the current user's home directory. Run subsequent commands under the same user and home directory.

| Download option | Default | Accepted value |
| --- | --- | --- |
| `--output`, `-o` | `./downloads` | Base directory. Relative paths resolve against the child's working directory. |
| `--quality`, `-q` | `high` | `high`, `medium`, `low` |
| `--subs`, `-s` | `en` | Comma-separated language codes, or `all` for every published language. An empty string selects no transcripts. |

## Transport and decoding

Stdout contains UTF-8 JSON, one object per LF-terminated line. The CLI flushes each line. Read stdout incrementally and drain stderr concurrently. Stderr is an optional diagnostic channel. A pipe read can contain part of a UTF-8 character, part of a record, or several records. Buffer bytes up to each LF, decode the complete line as UTF-8, and parse it as one JSON object.

All listed fields are required for their record variant unless marked conditional. In field descriptions, `int` denotes an integer-valued JSON number. Consumers can ignore additional object fields. The command is known from the invocation. Records carry no protocol version or command discriminator.

## Session and course list

A successful record has `type: "result"` and a `data` object. A rejected or failed command has `type: "error"` and an `error` object as defined below.

| Command | Fields in `data` |
| --- | --- |
| `login` | `username: string`. The result is emitted after the session is saved. The email can serve as the username when edX supplies no preferred username. |
| `status` | `username: string or null`. A string identifies the current session. A null means login is required. Both are successful queries with exit code 0. |
| `logout` | `username: null`. The local session has been cleared or was already absent. Both outcomes have exit code 0. |
| `courses` | `courses: array`. Each item contains all course fields, an `enrollment` object and an `is_primary` boolean. An empty list yields `{"courses":[]}` with exit code 0. |

Use `data.courses[].id` as the download argument. The CLI copies each field of the upstream course object directly onto the list item. All other fields of the learner's enrollment record go in `enrollment`, which is an empty object when the record contains only course data. Both levels preserve unknown fields, nested structures and explicit nulls. Missing `id`, `name` and `org` keys default to empty strings.

The CLI reserves four keys on each list item:

| Key | Meaning |
| --- | --- |
| `enrollment` | Learner-specific metadata, for example `enrollment.mode` or `enrollment.certificate`. |
| `is_primary` | True for the first course identified by edX as primary, false for all others. If edX supplies no primary course, every item has this flag set to false. |
| `image_url` | Cover URL from `media.course_image.uri`, falling back to `course_image`. |
| `about_url` | Course description URL from `course_about`. |

Both URL aliases resolve relative paths against the LMS URL and return null for missing or blank values. The original URL fields keep their upstream values.

The CLI follows pagination internally and requests course progress with the initial enrollment request. Courses keep their first-seen order, processing each page's primary course before its regular results. If an ID appears again, the CLI adds previously missing course and enrollment fields while keeping the first value for each key. A later primary designation updates the flag on the existing item.

Available fields depend on the deployment, course and learner. [Open edX enrollment serializers](https://github.com/openedx/openedx-platform/blob/master/lms/djangoapps/mobile_api/users/serializers.py)

| Location on the list item | Examples |
| --- | --- |
| Course fields | `id`, `name`, `number`, `org`, `org_logo`, `start`, `start_display`, `start_type`, `end`, `is_self_paced`, `dynamic_upgrade_deadline`, `courseware_access`, `subscription_id` |
| Course media and links | `media`, `course_image`, `course_about`, `course_sharing_utm_parameters`, `course_updates`, `course_handouts`, `discussion_url`, legacy `video_outline` |
| `enrollment` | `created`, `is_active`, `mode`, `course_modes`, `audit_access_expires`, `certificate`, `course_progress` (assignment counts) |
| `enrollment` on the primary course | `course_status` (last visited course location), `course_assignments` (past and future assignments) |

Example login records from two separate invocations:

```jsonl
{"type":"result","data":{"username":"alex"}}
{"type":"error","error":{"code":"invalid_credentials","message":"edX rejected the email or password."}}
```

Use `status` on application startup. It reads the saved session and checks the token's expiration locally. An unexpired token can still have been revoked on the server. Within 60 seconds of expiration, or after expiration, the CLI attempts a refresh if possible. A missing session, an expired token without a refresh token, or a rejected refresh grant yields a null username. A network failure, a server failure or unreadable session data yields an error (exit 1). The wrapper should treat that error as an unknown state.

Example status records from separate invocations. Logout returns the second record on success.

```jsonl
{"type":"result","data":{"username":"alex"}}
{"type":"result","data":{"username":null}}
{"type":"error","error":{"code":"http_error","message":"HTTP request failed.","http_status":503}}
```

Logout removes local credentials and works offline, including when the saved JSON is corrupt. Server tokens and downloads already on disk are unaffected. A running download can continue using credentials it holds in memory. If the UI should stop it on sign-out, terminate the download separately. If local removal fails, logout emits an error such as `io_error`.

Example courses records from two separate invocations:

```jsonl
{"type":"result","data":{"courses":[{"id":"course-v1:HarvardX+CS50+X","name":"CS50","org":"HarvardX","is_self_paced":true,"image_url":null,"about_url":null,"enrollment":{"mode":"audit"},"is_primary":true}]}}
{"type":"error","error":{"code":"auth_required","message":"Run edx-dl login to continue."}}
```

## Download stream

For a finished course traversal the sequence is:

```text
started → (file_started → progress* → file_finished)* → result
```

The first record can instead be a terminal `error`, for example if the session has expired. A fatal error after `started` also ends the stream and may leave the current file without a `file_finished`. A file-level error appears *inside* `file_finished` and traversal continues.

| Record `type` | Fields alongside `type` | Interpretation |
| --- | --- | --- |
| `started` | `course_id: string`, `title: string`, `total_files: int` | The plan is ready. Count one video per video block and one transcript for each distinct selected language with a published URL for that block. A video with no usable source counts. |
| `file_started` | `id: int`, `kind: "video" or "transcript"`, `path: string`. For a transcript, also `lang: string`. | Files are processed sequentially. IDs start at 1 and are local to this invocation. The path is relative to `--output` and uses forward slashes on both platforms. This event also precedes an existing-file check. |
| `progress` | `id: int`, `bytes_done: int`, `bytes_total: int or null` | Cumulative decoded bytes written for the active HTTP transfer. A null total means the decoded size is unknown. Updates are throttled and can end below the final byte count. YouTube transfers provide start and finish events only. |
| `file_finished` | `id: int`, `status: string`. For `failed` and `unavailable`, also `error: object`. | Closes the file identified by `id`. See the four outcomes below. |
| `result` | `data: object` | Terminal download summary. |
| `error` | `error: object` | Terminal command failure. A summary is unavailable. |

| File status | Meaning |
| --- | --- |
| `downloaded` | The transfer saved the file. |
| `existing` | The downloader found a nonempty target file and reused it. The existence check uses file size. |
| `failed` | A transfer was attempted or preparing its target failed. The error describes the failure. |
| `unavailable` | The video is web-only, lacks a usable source for the chosen quality, or requires a missing downloader. |

The terminal `data` contains `status` (`"complete"` or `"partial"`) and five nonnegative integers: `total_files`, `downloaded`, `existing`, `failed`, and `unavailable`. The four outcome counts sum to `total_files`, which matches `started.total_files`. Each count equals the number of corresponding `file_finished` records. A plan with zero files emits `started` followed immediately by a `complete` result with all counts zero.

For course progress, divide the count of all `file_finished` records by `total_files` when positive. A course can reach 100% processed and still finish `partial`. Re-running the command creates a fresh plan and fresh IDs. Completed nonempty targets can be reused.

Example stream for a video with one requested transcript. The video is already on disk and the transcript request fails. The process exits with code 3.

```jsonl
{"type":"started","course_id":"course-v1:HarvardX+CS50+X","title":"CS50","total_files":2}
{"type":"file_started","id":1,"kind":"video","path":"CS50/01 - Week 0/01 - Lecture/01 - Intro.mp4"}
{"type":"file_finished","id":1,"status":"existing"}
{"type":"file_started","id":2,"kind":"transcript","path":"CS50/01 - Week 0/01 - Lecture/01 - Intro [en].srt","lang":"en"}
{"type":"file_finished","id":2,"status":"failed","error":{"code":"http_error","message":"HTTP request failed.","http_status":503}}
{"type":"result","data":{"status":"partial","total_files":2,"downloaded":0,"existing":1,"failed":1,"unavailable":0}}
```

## Error model

Every error object contains `code: string` and `message: string`. Use the code for branching and the message for diagnostics. For `http_error`, the object also carries `http_status: int`. Use the enclosing record to determine whether the error ended a file or the command. A wrapper can preserve an unfamiliar error code as a string.

| Code | Where it occurs | Meaning |
| --- | --- | --- |
| `invalid_arguments` | Command | Invalid arguments or password input. |
| `invalid_credentials` | Login | edX rejected the supplied credentials. |
| `auth_required` | Courses, download | A saved session is missing or edX requires a new login. |
| `course_unavailable` | Download command | edX denied access to the course or could not find it. |
| `http_error` | Command or file | An HTTP request returned an unsuccessful status. |
| `network_error` | Command or file | A request or transfer failed at the transport level. |
| `io_error` | Command or file | Local input or output failed, for example while saving the session or writing a file. |
| `invalid_data` | Command or file | Invalid session, course or response data, including an empty HTTP file response. |
| `internal_error` | Command | Unexpected downloader failure. |
| `web_only` | Unavailable video | The video is only available on the web. |
| `no_video_source` | Unavailable video | No usable video source was found. |
| `yt_dlp_missing` | Unavailable video | The video requires yt-dlp and the executable could not be located. |
| `yt_dlp_failed` | Failed video | yt-dlp failed to save the expected video file. |

## Resolving the operation

Read stdout through EOF and await the process exit code. Match **both** the single terminal record and the exit code before resolving the wrapper operation.

| Exit code | Required terminal record | Wrapper outcome |
| --- | --- | --- |
| 0 | `result` for login, status, logout or courses, or download `result` with `status: "complete"` | Success. For download, both `failed` and `unavailable` are zero. |
| 3 | Download `result` with `status: "partial"` | Return the download summary and retain file-level reasons. At least one file failed or was unavailable, possibly every file. |
| 1 | `error` | Command failure. Previously emitted file outcomes remain observable. |
| 2 | `error` with `code: "invalid_arguments"` | Invocation or input failure. |

A launch failure, a killed process, EOF without a terminal record, malformed output, multiple terminal records, records after the terminal record, or a mismatched exit code is a process or protocol failure. Preserve any observed file events for the caller. Only a valid terminal summary establishes the final course outcome.
