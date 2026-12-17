# nextcloud-tasks-sync

Two-way sync between a GTD task-list artifact on claude.ai and Nextcloud Tasks, over
CalDAV. Claude runs it: the artifact's database is reachable only through Claude's
artifact tools, so `sync.py` reads exports of it, writes Nextcloud itself, and leaves
the artifact's side of the merge as files for Claude to send back. Nothing here runs
on the server, and Nextcloud needs only its Tasks app.

## How the two sides map

| Artifact | Nextcloud Tasks |
|---|---|
| Project | A task list of the same name; tasks with no project go in "No project" |
| Project outcome | The list's description (artifact to Nextcloud only) |
| List: Inbox, Next, Waiting, Scheduled, Someday | A tag of that name |
| Done | Completed, keeping the tag of the list it was in |
| Context (`@Computer`, ...) | A tag |
| Date | Due date |
| Waiting on | The description's first line, `Waiting on: ...` |
| Notes | The rest of the description |

A task added in Nextcloud with no list tag lands in the Inbox. Moving a task to another
list in Nextcloud moves it to that project, making one of the list if need be; renaming
or deleting a list renames or deletes the project. Lists in Nextcloud whose name matches no project are left alone,
and the run says so; to sync one, make a project of that name in the artifact.

Merging is per field, against what both sides held after the last sync, kept in the
artifact's `nc_sync` and `nc_sync_lists` collections (text as hashes, not copies). A
field changed on one side takes that side's value; a field changed on both takes the
side edited most recently, and the run lists it. A task deleted on one side is deleted
on the other unless the other side changed it since, in which case it comes back. Only
the properties a changed field maps to are rewritten in a task's iCalendar data, so
reminders, priorities, start dates and anything a phone app keeps there survive.

## Credentials

The script sends no password of its own unless `NEXTCLOUD_USER` and
`NEXTCLOUD_APP_PASSWORD` are set. In a Claude Code cloud session they are not: a
Nextcloud app password is saved as a network secret for the Nextcloud host on the
cloud environment, and the proxy adds it to every request there. It has to be an app
password (Nextcloud, Settings, Security, Devices & sessions), not the account's own:
Nextcloud answers "password login forbidden" to that over CalDAV. The app password
can have "Allow filesystem access" turned off; CalDAV does not need it.

Nextcloud's address comes from `--base-url` or `NEXTCLOUD_URL`.

## Running a sync

From the repository root, with `SLUG` the artifact's slug:

1. **Export** the four collections with `db_list` (`as_file: true`, `limit: 1000`):
   `tasks`, `projects`, `nc_sync`, `nc_sync_lists`. Copy each file it saves to
   `.nc-sync/<collection>.jsonl` (git ignores `.nc-sync/`; the artifact tools may
   refuse files under `/tmp`). A collection with no documents saves no file: leave
   its flag out below.
2. **Dry run** and read the summary:

   ```bash
   python3 -I tools/nextcloud-tasks-sync/sync.py --tasks .nc-sync/tasks.jsonl \
     --projects .nc-sync/projects.jsonl --state .nc-sync/nc_sync.jsonl \
     --list-state .nc-sync/nc_sync_lists.jsonl
   ```

3. **Apply**: the same command with `--apply`. Nextcloud is written there and then.
4. **Send the artifact's writes**: `.nc-sync/batches.json` lists calls in order. A
   batch with `"tool": "db_write_files"` goes to `db_write_files` with its `files` as
   they are; one with `"tool": "db_write"` goes to `db_write` with its `ops`. One call
   at a time, two seconds apart. Each call is one group of writes that belong
   together, so if one is refused because a task changed in the meantime, skip it:
   the next sync picks the change up. Never send a dry run's batches.
5. Optionally, export again and dry-run: it should find nothing to do.

| Exit | Meaning |
|---|---|
| 0 | Done |
| 1 | Some Nextcloud writes failed and are listed; their artifact writes were left out. Send the rest; the next sync retries them |
| 2 | Nextcloud refused a request, usually the login; nothing more was written |
| 3 | The run would delete more tasks and lists than `--max-deletes` (10); nothing was written. Check before rerunning with a higher limit |

## Limits

Recurring tasks sync as one task, and subtasks as tasks of their own. The time a
phone app gives a due date is kept, but the artifact only holds the date. A list's
description follows the project's outcome, never the other way.
