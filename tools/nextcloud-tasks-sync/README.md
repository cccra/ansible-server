# nextcloud-tasks-sync

Two-way sync between a GTD task-list artifact on claude.ai and Nextcloud Tasks, over
CalDAV. Claude runs it: the artifact's database is reachable only through Claude's
artifact tools, so `sync.py` reads exports of it, writes Nextcloud itself, and leaves
the artifact's side of the merge as files for Claude to send back. Nothing here runs
on the server, and Nextcloud needs only its Tasks app.

## How the two sides map

| Artifact | Nextcloud Tasks |
|---|---|
| List: Inbox, Next, Waiting, Scheduled, Someday | A task list of that name |
| Done | Completed, in the list it was done from |
| Project | A tag of the project's name |
| Context (`@Computer`, ...) | A tag |
| Date | Due date |
| Waiting on | The description's first line, `Waiting on: ...` |
| Notes | The rest of the description |

The sync makes the five lists if they are missing, and finds them again by address if
they are renamed in Nextcloud, so a renamed list keeps syncing under its new name.
Moving a task to another of the five lists moves it to that GTD list. A tag counts as
the project only if it names a project the artifact knows, whatever its capitals: to
give a task a new project from Nextcloud, make the project in the artifact first. Other
tags are left as they are.

Other Nextcloud lists are not synced, and the run says how many tasks they hold. A
synced task moved into one leaves the artifact, as if deleted. Deleting one of the five
lists deletes its tasks from the artifact, subject to `--max-deletes`, and the next sync
makes the list again, empty. The sync never changes the artifact's projects.

Lists made by an earlier version of this script, one per project with the GTD list as a
tag, are recorded in `nc_sync_lists`: the next sync moves their tasks into the five
lists, tags them with their project, and deletes each list once it is empty.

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

From the repository root, with `NEXTCLOUD_URL` set and the artifact's slug to hand:

1. **Export** the four collections, `tasks`, `projects`, `nc_sync` and `nc_sync_lists`,
   into `.nc-sync/` (git ignores it; the artifact tools may refuse files under `/tmp`).
   Which tool depends on the session:
   - `db_list` (`as_file: true`, `limit: 1000`) saves one JSONL file a collection:
     copy each to `.nc-sync/<collection>.jsonl`. A collection with no documents saves
     no file: leave its flag out below.
   - `ArtifactData`'s list action with `out_dir: .nc-sync/raw` saves one JSON file a
     document, in a folder per collection: pass the folders instead of the `.jsonl`
     files. Its reply lists each document's version, which step 4 may need; it gives
     no edit times, so a field changed on both sides takes the artifact's value.
2. **Dry run** and read the summary:

   ```bash
   python3 -I tools/nextcloud-tasks-sync/sync.py --tasks .nc-sync/tasks.jsonl \
     --projects .nc-sync/projects.jsonl --state .nc-sync/nc_sync.jsonl \
     --list-state .nc-sync/nc_sync_lists.jsonl
   ```

3. **Apply**: the same command with `--apply`. Nextcloud is written there and then.
4. **Send the artifact's writes**: `.nc-sync/batches.json` lists calls in order, each
   one group of writes that belong together (all or none). A batch with
   `"tool": "db_write_files"` goes to `db_write_files` with its `files` as they are,
   reading each document from its file; one with `"tool": "db_write"` goes to
   `db_write` with its `ops`. With `ArtifactData`, send the same writes with its write
   action, a batch to a call, and fill each `ifVersion` that is `null` (the export
   gave no versions) from the version the export listed for that document. One call
   at a time, two seconds apart. If a call is refused because a task changed in the
   meantime, skip it: the next sync picks the change up. Never send a dry run's
   batches.
5. Optionally, export again and dry-run: it should find nothing to do.

| Exit | Meaning |
|---|---|
| 0 | Done |
| 1 | Some Nextcloud writes failed and are listed; their artifact writes were left out. Send the rest; the next sync retries them. Nextcloud lets an account make 10 lists an hour, so a list it would not make yet ("Too many calendars created") comes with the next sync |
| 2 | Nextcloud refused a request, usually the login; nothing more was written |
| 3 | The run would delete more tasks than `--max-deletes` (10); nothing was written. Check before rerunning with a higher limit |

## Limits

Recurring tasks sync as one task, and subtasks as tasks of their own. The time a
phone app gives a due date is kept, but the artifact only holds the date. Nextcloud's
own Inbox address is taken by CalDAV scheduling, so the Inbox list's address ends in
`-2`; only its name shows.
