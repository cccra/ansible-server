#!/usr/bin/env python3
"""Two-way sync between a GTD task-list artifact and Nextcloud Tasks, over CalDAV.

The artifact keeps its tasks in a database that only Claude's artifact tools reach, so
this script never touches it. Claude exports the collections to files (db_list or
ArtifactData), this script merges them with what Nextcloud holds and writes Nextcloud
itself, and the artifact's side of the merge comes out as batches of writes, for Claude
to send. README.md beside this file has the whole procedure.

Each artifact project is a Nextcloud task list, and tasks without one go in "No
project". The GTD list (Inbox, Next, Waiting, Scheduled, Someday) and the context
(@Computer, ...) are tags; Done is a completed task. "Waiting on" heads the
description. Tasks added in Nextcloud with no list tag land in the Inbox.

Merging is per field, against what both sides held after the last sync, kept in the
artifact's nc_sync collection: a field changed on one side only takes that side's
value, and a field changed on both takes the side edited most recently. A task deleted
on one side is deleted on the other, unless the other side changed it since, in which
case it comes back. Only the properties a changed field maps to are rewritten in a
task's iCalendar data, so reminders, priorities, start dates and anything else
Nextcloud or a phone app keeps there survive.

Standard library only. Without NEXTCLOUD_USER and NEXTCLOUD_APP_PASSWORD it sends no
credentials, which is how it runs in a Claude Code cloud session: the network proxy
adds the saved app password to requests for the Nextcloud host.
"""

import argparse
import base64
import datetime as dt
import hashlib
import json
import os
import re
import shutil
import ssl
import sys
import urllib.error
import urllib.parse
import urllib.request
import uuid
import xml.etree.ElementTree as ET
from xml.sax.saxutils import escape as xml_escape
from zoneinfo import ZoneInfo

GTD_LISTS = ("Inbox", "Next", "Waiting", "Scheduled", "Someday")
LIST_BY_LOWER = {name.lower(): name for name in GTD_LISTS}
NO_PROJECT = "No project"
FIELDS = ("task", "notes", "waiting_on", "list", "context", "project", "due", "done", "done_on")
# What both sides held after the last sync keeps these as short hashes, not copies.
HASHED = ("task", "notes", "waiting_on")
WAIT_PREFIX = "Waiting on: "
PRODID = "-//nextcloud-tasks-sync//EN"
UID_PREFIX = "gtd-"
STATE = "nc_sync"
LIST_STATE = "nc_sync_lists"
BATCH_OPS = 50            # db_write and db_write_files take up to 50 a call
BATCH_BYTES = 900 * 1024  # db_write_files takes up to 960 KiB of documents a call

D = "{DAV:}"
C = "{urn:ietf:params:xml:ns:caldav}"
OC = "{http://owncloud.org/ns}"
NC = "{http://nextcloud.com/ns}"
NS = {"d": "DAV:", "c": "urn:ietf:params:xml:ns:caldav"}


# ---------------------------------------------------------------- iCalendar text

def unfold(text):
    lines = []
    for line in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        if line[:1] in (" ", "\t") and lines:
            lines[-1] += line[1:]
        elif line:
            lines.append(line)
    return lines


def fold(line):
    """Folds a content line at 75 octets, never inside a UTF-8 character."""
    if len(line.encode()) <= 75:
        return line
    parts, cur, size, limit = [], "", 0, 75
    for ch in line:
        n = len(ch.encode())
        if size + n > limit:
            parts.append(cur)
            cur, size, limit = "", 0, 74  # a continuation line starts with a space
        cur += ch
        size += n
    parts.append(cur)
    return "\r\n ".join(parts)


def _split_unquoted(s, sep):
    parts, cur, quoted = [], "", False
    for ch in s:
        if ch == '"':
            quoted = not quoted
        if ch == sep and not quoted:
            parts.append(cur)
            cur = ""
        else:
            cur += ch
    parts.append(cur)
    return parts


def parse_line(line):
    """Splits a content line into (NAME, {PARAM: value}, raw value)."""
    quoted = False
    for i, ch in enumerate(line):
        if ch == '"':
            quoted = not quoted
        elif ch == ":" and not quoted:
            head, value = line[:i], line[i + 1:]
            break
    else:
        return line.upper(), {}, ""
    parts = _split_unquoted(head, ";")
    params = {}
    for p in parts[1:]:
        k, _, v = p.partition("=")
        params[k.upper()] = v.strip('"')
    return parts[0].upper(), params, value


def unescape(value):
    out, i = [], 0
    while i < len(value):
        ch = value[i]
        if ch == "\\" and i + 1 < len(value):
            nxt = value[i + 1]
            out.append("\n" if nxt in "nN" else nxt)
            i += 2
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def escape(value):
    return (value.replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,")
            .replace("\r\n", "\n").replace("\n", "\\n"))


def split_text_list(value):
    """A comma-separated TEXT list, such as CATEGORIES, with escaped commas kept."""
    items, cur, i = [], "", 0
    while i < len(value):
        if value[i] == "\\" and i + 1 < len(value):
            cur += value[i:i + 2]
            i += 2
            continue
        if value[i] == ",":
            items.append(cur)
            cur = ""
        else:
            cur += value[i]
        i += 1
    items.append(cur)
    return [t for t in (unescape(x).strip() for x in items) if t]


def ical_utc(when):
    return when.astimezone(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def parse_ical_time(value, params, tz):
    """(local date, aware datetime or None for a date) of a DATE or DATE-TIME value."""
    v = value.strip()
    if params.get("VALUE", "").upper() == "DATE" or len(v) == 8:
        return dt.date(int(v[:4]), int(v[4:6]), int(v[6:8])), None
    stamp = dt.datetime.strptime(v[:15], "%Y%m%dT%H%M%S")
    if v.endswith("Z"):
        aware = stamp.replace(tzinfo=dt.timezone.utc)
    else:
        try:
            aware = stamp.replace(tzinfo=ZoneInfo(params["TZID"]) if "TZID" in params else tz)
        except (KeyError, ValueError):  # a TZID that is not an IANA name
            aware = stamp.replace(tzinfo=tz)
    return aware.astimezone(tz).date(), aware


class Todo:
    """A calendar object holding a task, kept as its content lines so that whatever this
    script does not manage passes through untouched. Edits go to the master VTODO, the
    one without a RECURRENCE-ID."""

    def __init__(self, ics):
        self.lines = unfold(ics)
        self.start, self.end = self._master()

    def _spans(self):
        depth, start = 0, None
        for i, line in enumerate(self.lines):
            u = line.upper()
            if u.startswith("BEGIN:"):
                depth += 1
                if u == "BEGIN:VTODO" and depth == 2:
                    start = i
            elif u.startswith("END:"):
                if u == "END:VTODO" and depth == 2 and start is not None:
                    yield start, i
                    start = None
                depth -= 1

    def _master(self):
        spans = list(self._spans())
        if not spans:
            raise ValueError("no VTODO in calendar object")
        for span in spans:
            if not any(parse_line(self.lines[i])[0] == "RECURRENCE-ID" for i in self._top(span)):
                return span
        return spans[0]

    def _top(self, span=None):
        """Indices of the master VTODO's own properties, skipping nested VALARMs."""
        s, e = span or (self.start, self.end)
        depth = 0
        for i in range(s + 1, e):
            u = self.lines[i].upper()
            if u.startswith("BEGIN:"):
                depth += 1
            elif u.startswith("END:"):
                depth -= 1
            elif depth == 0:
                yield i

    def props(self, name):
        return [p for p in (parse_line(self.lines[i]) for i in self._top()) if p[0] == name]

    def first(self, name):
        found = self.props(name)
        return found[0] if found else None

    def text(self, name):
        p = self.first(name)
        return unescape(p[2]).replace("\r\n", "\n") if p else ""

    def categories(self):
        cats = []
        for _, _, value in self.props("CATEGORIES"):
            cats += split_text_list(value)
        return cats

    def replace(self, name, new_lines):
        """Drops every NAME property of the master VTODO and adds new_lines, ahead of any
        nested component, where RFC 5545 wants properties."""
        drop = {i for i in self._top() if parse_line(self.lines[i])[0] == name}
        at = next((i for i in range(self.start + 1, self.end)
                   if self.lines[i].upper().startswith("BEGIN:")), self.end)
        out = []
        for i, line in enumerate(self.lines):
            if i == at:
                out.extend(new_lines)
            if i not in drop:
                out.append(line)
        self.lines = out
        self.start, self.end = self._master()

    def serialize(self):
        return "\r\n".join(fold(line) for line in self.lines) + "\r\n"

    @classmethod
    def new(cls, uid, created):
        return cls("\r\n".join([
            "BEGIN:VCALENDAR", "VERSION:2.0", f"PRODID:{PRODID}", "BEGIN:VTODO",
            f"UID:{uid}", f"CREATED:{ical_utc(created)}", "END:VTODO", "END:VCALENDAR"]))


# ---------------------------------------------------------------- the task model

def split_description(desc):
    if desc.startswith(WAIT_PREFIX):
        first, _, rest = desc.partition("\n")
        return first[len(WAIT_PREFIX):], rest.lstrip("\n")
    return "", desc


def join_description(waiting_on, notes):
    if waiting_on:
        return WAIT_PREFIX + waiting_on + ("\n\n" + notes if notes else "")
    return notes


def context_tag(context):
    return context if not context or context.startswith("@") else "@" + context


def from_artifact(data):
    """A task document as the fields both sides share."""
    lst = data.get("list") or "Inbox"
    done = lst == "Done"
    if done:
        lst = data.get("prev_list") if data.get("prev_list") in GTD_LISTS else "Next"
    elif lst not in GTD_LISTS:
        lst = "Inbox"
    return {
        "task": data.get("task") or "",
        "notes": (data.get("notes") or "").replace("\r\n", "\n"),
        "waiting_on": data.get("waiting_on") or "",
        "list": lst,
        "context": data.get("context") or "",
        "project": data.get("project") or "",
        "due": data.get("due") or "",
        "done": done,
        "done_on": (data.get("done_on") or "") if done else "",
    }


def from_todo(todo, list_name, base, tz):
    """A Nextcloud task as the fields both sides share. A missing list tag means the
    list did not change, or Inbox for a task new from Nextcloud."""
    cats = todo.categories()
    lst = next((LIST_BY_LOWER[c.lower()] for c in cats if c.lower() in LIST_BY_LOWER), None)
    if lst is None:
        lst = base["list"] if base else "Inbox"
    waiting_on, notes = split_description(todo.text("DESCRIPTION"))
    due = ""
    p = todo.first("DUE")
    if p and p[2].strip():
        try:
            due = parse_ical_time(p[2], p[1], tz)[0].isoformat()
        except ValueError:
            due = base["due"] if base else ""
    status = todo.text("STATUS").strip().upper()
    completed = todo.first("COMPLETED")
    done = status == "COMPLETED" or (not status and (completed is not None
                                                     or todo.text("PERCENT-COMPLETE").strip() == "100"))
    done_on = ""
    if done:
        if completed and completed[2].strip():
            try:
                done_on = parse_ical_time(completed[2], completed[1], tz)[0].isoformat()
            except ValueError:
                pass
        if not done_on and base and base.get("done"):
            done_on = base.get("done_on", "")
    return {
        "task": todo.text("SUMMARY"),
        "notes": notes,
        "waiting_on": waiting_on,
        "list": lst,
        "context": next((c for c in cats if c.startswith("@")), ""),
        "project": "" if list_name == NO_PROJECT else list_name,
        "due": due,
        "done": done,
        "done_on": done_on,
    }


def write_todo(todo, have, want, tz, now):
    """Rewrites the properties of fields where want differs from have (None: all)."""
    def changed(*fields):
        return have is None or any(have[f] != want[f] for f in fields)

    if changed("task"):
        todo.replace("SUMMARY", [f"SUMMARY:{escape(want['task'])}"])
    if changed("notes", "waiting_on"):
        desc = join_description(want["waiting_on"], want["notes"])
        todo.replace("DESCRIPTION", [f"DESCRIPTION:{escape(desc)}"] if desc else [])
    if changed("list", "context"):
        others = [c for c in todo.categories() if c.lower() not in LIST_BY_LOWER and not c.startswith("@")]
        cats = [want["list"]] + ([context_tag(want["context"])] if want["context"] else []) + others
        todo.replace("CATEGORIES", ["CATEGORIES:" + ",".join(escape(c) for c in cats)])
    if changed("due"):
        lines = []
        if want["due"]:
            day = dt.date.fromisoformat(want["due"])
            old = todo.first("DUE")
            timed = None
            if old and old[2].strip():
                try:
                    timed = parse_ical_time(old[2], old[1], tz)[1]
                except ValueError:
                    pass
            if timed:  # keep the time of day a phone app set, on the new date
                local = dt.datetime.combine(day, timed.astimezone(tz).timetz().replace(tzinfo=None), tz)
                lines = [f"DUE:{ical_utc(local)}"]
            else:
                lines = [f"DUE;VALUE=DATE:{day.strftime('%Y%m%d')}"]
        todo.replace("DUE", lines)
    if changed("done", "done_on"):
        if want["done"]:
            day = dt.date.fromisoformat(want["done_on"]) if want["done_on"] else now.astimezone(tz).date()
            todo.replace("STATUS", ["STATUS:COMPLETED"])
            todo.replace("COMPLETED", [f"COMPLETED:{ical_utc(dt.datetime.combine(day, dt.time(12), tz))}"])
            todo.replace("PERCENT-COMPLETE", ["PERCENT-COMPLETE:100"])
        else:
            todo.replace("STATUS", ["STATUS:NEEDS-ACTION"])
            todo.replace("COMPLETED", [])
            todo.replace("PERCENT-COMPLETE", [])
    todo.replace("LAST-MODIFIED", [f"LAST-MODIFIED:{ical_utc(now)}"])
    todo.replace("DTSTAMP", [f"DTSTAMP:{ical_utc(now)}"])


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()[:16]


def to_base(fields):
    return {f: digest(v) if f in HASHED else v for f, v in fields.items()}


def at_base(f, value, base):
    return base is not None and f in base and (digest(value) if f in HASHED else value) == base[f]


def merge(a, n, base, artifact_newer):
    """Per-field three-way merge; returns the result and the fields both sides changed."""
    out, conflicts = {}, []
    for f in FIELDS:
        av, nv = a[f], n[f]
        if av == nv:
            out[f] = av
        elif at_base(f, av, base):
            out[f] = nv
        elif at_base(f, nv, base):
            out[f] = av
        else:
            out[f] = av if artifact_newer else nv
            conflicts.append(f)
    return out, conflicts


def settle(fields, today):
    """Keeps done and done_on consistent after a merge."""
    if fields["done"] and not fields["done_on"]:
        fields["done_on"] = today
    if not fields["done"]:
        fields["done_on"] = ""
    return fields


def artifact_fields(fields, data):
    """The task document fields to write so it holds the merged fields."""
    want = {k: fields[k] for k in ("task", "notes", "waiting_on", "context", "project", "due")}
    if fields["done"]:
        want.update(list="Done", prev_list=fields["list"], done_on=fields["done_on"])
    else:
        want.update(list=fields["list"], done_on="")
    return {k: v for k, v in want.items() if (data.get(k) or "") != v}


def slugify(name, fallback):
    return re.sub(r"[^a-z0-9]+", "-", name.strip().lower()).strip("-") or fallback


def parse_stamp(value):
    try:
        return dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (AttributeError, ValueError):
        return dt.datetime.min.replace(tzinfo=dt.timezone.utc)


# ---------------------------------------------------------------- CalDAV

class DavError(Exception):
    def __init__(self, method, href, status, body=b""):
        super().__init__(f"{method} {href}: HTTP {status} {body[:300].decode(errors='replace').strip()}")
        self.status = status


class Dav:
    def __init__(self, root, user=None, password=None):
        self.root = root if root.endswith("/") else root + "/"
        parts = urllib.parse.urlsplit(self.root)
        self.origin = f"{parts.scheme}://{parts.netloc}"
        self.auth = ("Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()
                     if user and password else None)
        # build_opener keeps its ProxyHandler, which reads HTTPS_PROXY.
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPSHandler(context=ssl.create_default_context()))

    def url(self, href):
        return href if href.startswith(("http://", "https://")) else self.origin + href

    def request(self, method, href, body=None, headers=None, ok=(200, 201, 204, 207)):
        h = {"User-Agent": "nextcloud-tasks-sync"}
        h.update(headers or {})
        if self.auth:
            h["Authorization"] = self.auth
        data = body.encode() if isinstance(body, str) else body
        req = urllib.request.Request(self.url(href), data=data, method=method, headers=h)
        try:
            with self.opener.open(req, timeout=60) as resp:
                status, rheaders, rbody = resp.status, resp.headers, resp.read()
        except urllib.error.HTTPError as e:
            status, rheaders, rbody = e.code, e.headers, e.read()
        if status not in ok:
            raise DavError(method, href, status, rbody)
        return status, rheaders, rbody

    @staticmethod
    def multistatus(raw):
        out = []
        for resp in ET.fromstring(raw).findall("d:response", NS):
            href = resp.findtext("d:href", namespaces=NS)
            props = {}
            for ps in resp.findall("d:propstat", NS):
                status = (ps.findtext("d:status", default="", namespaces=NS) or "").split()
                prop = ps.find("d:prop", NS)
                if len(status) > 1 and status[1] == "200" and prop is not None:
                    for p in prop:
                        props[p.tag] = p
            out.append((href, props))
        return out

    def propfind(self, href, props, depth, extra_ns=""):
        body = (f'<?xml version="1.0" encoding="utf-8"?><d:propfind xmlns:d="DAV:" '
                f'xmlns:c="urn:ietf:params:xml:ns:caldav" {extra_ns}><d:prop>{props}</d:prop></d:propfind>')
        _, _, raw = self.request("PROPFIND", href, body,
                                 {"Depth": str(depth), "Content-Type": "application/xml; charset=utf-8"})
        return self.multistatus(raw)

    def discover(self):
        res = self.propfind(self.root, "<d:current-user-principal/>", 0)
        el = res[0][1].get(D + "current-user-principal") if res else None
        principal = el.findtext("d:href", namespaces=NS) if el is not None else None
        if not principal:
            raise DavError("PROPFIND", self.root, "no current-user-principal (not logged in?)")
        res = self.propfind(principal, "<c:calendar-home-set/>", 0)
        el = res[0][1].get(C + "calendar-home-set") if res else None
        home = el.findtext("d:href", namespaces=NS) if el is not None else None
        if not home:
            raise DavError("PROPFIND", principal, "no calendar-home-set")
        return principal, home

    def calendars(self, home, principal):
        """The task lists this account owns: calendars that take VTODOs."""
        res = self.propfind(home, "<d:displayname/><d:resourcetype/><c:supported-calendar-component-set/>"
                                  "<c:calendar-description/><oc:owner-principal/><nc:deleted-at/>", 1,
                            'xmlns:oc="http://owncloud.org/ns" xmlns:nc="http://nextcloud.com/ns"')
        me = principal.rstrip("/").rsplit("/", 1)[-1]
        out = []
        for href, props in res:
            rt = props.get(D + "resourcetype")
            if rt is None or rt.find("c:calendar", NS) is None:
                continue
            deleted = props.get(NC + "deleted-at")
            if deleted is not None and (deleted.text or "").strip():
                continue
            comps = props.get(C + "supported-calendar-component-set")
            if comps is not None and len(comps) and not any(
                    (c.get("name") or "").upper() == "VTODO" for c in comps):
                continue
            owner = props.get(OC + "owner-principal")
            if owner is not None and (owner.text or "").strip() and \
                    owner.text.strip().rstrip("/").rsplit("/", 1)[-1] != me:
                continue  # shared with this account by someone else
            name_el = props.get(D + "displayname")
            name = (name_el.text or "").strip() if name_el is not None else ""
            desc_el = props.get(C + "calendar-description")
            out.append({
                "href": href,
                "name": name or urllib.parse.unquote(href.rstrip("/").rsplit("/", 1)[-1]),
                "description": (desc_el.text or "") if desc_el is not None else "",
            })
        return out

    def todos(self, cal_href):
        body = ('<?xml version="1.0" encoding="utf-8"?><c:calendar-query xmlns:d="DAV:" '
                'xmlns:c="urn:ietf:params:xml:ns:caldav"><d:prop><d:getetag/><c:calendar-data/></d:prop>'
                '<c:filter><c:comp-filter name="VCALENDAR"><c:comp-filter name="VTODO"/></c:comp-filter>'
                '</c:filter></c:calendar-query>')
        _, _, raw = self.request("REPORT", cal_href, body,
                                 {"Depth": "1", "Content-Type": "application/xml; charset=utf-8"})
        for href, props in self.multistatus(raw):
            data = props.get(C + "calendar-data")
            etag = props.get(D + "getetag")
            if data is not None and data.text:
                yield href, (etag.text if etag is not None else None), data.text

    def mkcalendar(self, home, name, description):
        base = slugify(name, "list")
        props = (f"<d:displayname>{xml_escape(name)}</d:displayname>"
                 f"<c:calendar-description>{xml_escape(description)}</c:calendar-description>"
                 '<c:supported-calendar-component-set><c:comp name="VTODO"/></c:supported-calendar-component-set>')
        body = ('<?xml version="1.0" encoding="utf-8"?><c:mkcalendar xmlns:d="DAV:" '
                f'xmlns:c="urn:ietf:params:xml:ns:caldav"><d:set><d:prop>{props}</d:prop></d:set></c:mkcalendar>')
        for n in range(1, 8):  # a URI can be taken by a list in Nextcloud's trash bin
            href = home.rstrip("/") + "/" + urllib.parse.quote(base if n == 1 else f"{base}-{n}") + "/"
            status, _, raw = self.request("MKCALENDAR", href, body,
                                          {"Content-Type": "application/xml; charset=utf-8"},
                                          ok=(200, 201, 403, 405, 409))
            if status in (200, 201):
                return href
        raise DavError("MKCALENDAR", home, status, raw)

    def set_description(self, cal_href, description):
        body = ('<?xml version="1.0" encoding="utf-8"?><d:propertyupdate xmlns:d="DAV:" '
                'xmlns:c="urn:ietf:params:xml:ns:caldav"><d:set><d:prop>'
                f'<c:calendar-description>{xml_escape(description)}</c:calendar-description>'
                '</d:prop></d:set></d:propertyupdate>')
        self.request("PROPPATCH", cal_href, body, {"Content-Type": "application/xml; charset=utf-8"})

    def put(self, href, ics, etag=None, create=False):
        headers = {"Content-Type": "text/calendar; charset=utf-8"}
        if create:
            headers["If-None-Match"] = "*"
        elif etag:
            headers["If-Match"] = etag
        self.request("PUT", href, ics, headers)

    def move(self, href, dest_href, etag=None):
        headers = {"Destination": self.url(dest_href), "Overwrite": "F"}
        if etag:
            headers["If-Match"] = etag
        self.request("MOVE", href, None, headers)

    def delete(self, href, etag=None):
        self.request("DELETE", href, None, {"If-Match": etag} if etag else {})


# ---------------------------------------------------------------- the sync

def load(path):
    """An export of a collection: a JSONL file from db_list with as_file, one object a
    line with id, data, version and updatedAt; or a directory of <id>.json files holding
    each document's data alone, as ArtifactData saves them, which leaves version and
    updatedAt unknown."""
    docs = {}
    if not path:
        return docs
    if os.path.isdir(path):
        for name in sorted(os.listdir(path)):
            if name.endswith(".json"):
                with open(os.path.join(path, name), encoding="utf-8") as f:
                    docs[name[:-5]] = {"id": name[:-5], "data": json.load(f), "version": None, "updatedAt": None}
        return docs
    with open(path, encoding="utf-8") as f:
        for line in f:
            i = line.find("{")
            if i < 0:
                continue
            rec = json.loads(line[i:])
            if "id" not in rec:
                continue
            if "data" not in rec:
                sys.exit(f"{path}: document {rec['id']} came without its data (too large?); "
                         "export it again without as_file before syncing")
            docs[rec["id"]] = rec
    return docs


class Sync:
    def __init__(self, args):
        self.args = args
        self.tz = ZoneInfo(args.tz)
        self.now = dt.datetime.now(dt.timezone.utc)
        self.today = self.now.astimezone(self.tz).date().isoformat()
        self.tasks = load(args.tasks)
        self.projects = load(args.projects)
        self.state = load(args.state)
        self.list_state = load(args.list_state)
        self.dav = Dav(args.dav_url or args.base_url.rstrip("/") + "/remote.php/dav/",
                       os.environ.get("NEXTCLOUD_USER"), os.environ.get("NEXTCLOUD_APP_PASSWORD"))
        self.actions = []       # Nextcloud writes for a task: {key, kind, ...}
        self.groups = {}        # key -> artifact ops, sent only if the key's Nextcloud writes worked
        self.order = []
        self.notes = []
        self.errors = []
        self.counts = {k: 0 for k in (
            "nc_created", "nc_updated", "nc_moved", "nc_deleted", "art_created", "art_updated",
            "art_deleted", "lists_created", "lists_deleted", "projects_created", "projects_renamed",
            "projects_deleted")}
        self.conflicts = []

    # -- helpers

    def ops(self, key, *ops):
        if key not in self.groups:
            self.groups[key] = []
            self.order.append(key)
        self.groups[key].extend(ops)

    def state_op(self, tid, uid, base):
        s = self.state.get(tid)
        data = {"uid": uid, "base": to_base(base)}
        if s and s["data"] == data:
            return []
        op = {"op": "set", "path": f"{STATE}/{tid}", "data": data}
        if s:
            op["ifVersion"] = s["version"]
        return [op]

    def state_delete(self, tid):
        s = self.state.get(tid)
        return [{"op": "delete", "path": f"{STATE}/{tid}", "ifVersion": s["version"]}] if s else []

    # -- reading Nextcloud

    def read_nextcloud(self):
        principal, self.home = self.dav.discover()
        self.cals = self.dav.calendars(self.home, principal)
        self.lists_before = len(self.cals)
        self.cal_by_href = {c["href"]: c for c in self.cals}
        self.cal_by_name = {}
        for c in self.cals:
            if c["name"] in self.cal_by_name:
                self.notes.append(f'Two Nextcloud lists are called "{c["name"]}"; only one is synced.')
            else:
                self.cal_by_name[c["name"]] = c
        self.remote = {}
        self.per_cal = {c["href"]: 0 for c in self.cals}
        for cal in self.cals:
            for href, etag, ics in self.dav.todos(cal["href"]):
                try:
                    todo = Todo(ics)
                except ValueError:
                    continue
                uid_p = todo.first("UID")
                if not uid_p:
                    continue
                uid = uid_p[2].strip()
                if uid in self.remote:
                    self.notes.append(f"Task UID {uid} is in two Nextcloud lists; using the first.")
                    continue
                stamp = todo.first("LAST-MODIFIED") or todo.first("DTSTAMP")
                try:
                    modified = parse_ical_time(stamp[2], stamp[1], self.tz)[1] if stamp else None
                except ValueError:
                    modified = None
                self.remote[uid] = {"uid": uid, "href": href, "etag": etag, "cal": cal, "todo": todo,
                                    "modified": modified or dt.datetime.min.replace(tzinfo=dt.timezone.utc)}
                self.per_cal[cal["href"]] += 1

    # -- lists and projects

    def plan_lists(self):
        """Lists renamed or deleted in Nextcloud since the last sync rename or delete
        their project in the artifact."""
        self.project_by_name = {p["data"].get("project"): p for p in self.projects.values()
                                if p["data"].get("project")}
        self.renamed = {}  # old project name -> new
        self.gone_lists = set()
        for sid, rec in self.list_state.items():
            href, old = rec["data"].get("href"), rec["data"].get("project")
            cal = self.cal_by_href.get(href)
            if cal is None:
                self.gone_lists.add(old)
            elif cal["name"] != old and old in self.project_by_name and cal["name"] not in self.project_by_name \
                    and self.cal_by_name.get(cal["name"]) is cal and old != NO_PROJECT:
                self.renamed[old] = cal["name"]

    def wanted_lists(self, final_projects):
        names = {NO_PROJECT}
        for name in self.project_by_name:
            names.add(self.renamed.get(name, name))
        names |= {p or NO_PROJECT for p in final_projects}
        return names

    # -- per task

    def plan_tasks(self):
        uid_of = {tid: s["data"].get("uid") for tid, s in self.state.items()}
        claimed = set()
        self.final_projects = []
        self.deletions = 0
        for tid in sorted(set(self.tasks) | set(self.state)):
            t, s = self.tasks.get(tid), self.state.get(tid)
            base = s["data"].get("base") if s else None
            uid = uid_of.get(tid) or UID_PREFIX + tid
            r = self.remote.get(uid)
            if r:
                claimed.add(uid)
            a = from_artifact(t["data"]) if t else None
            n = from_todo(r["todo"], r["cal"]["name"], base, self.tz) if r else None
            if a and a["project"] in self.renamed:
                a_renamed = dict(a, project=self.renamed[a["project"]])
            else:
                a_renamed = a
            key = f"task:{tid}"

            if a and n:
                # With no edit time (a per-document export), the artifact wins a conflict.
                newer = not t.get("updatedAt") or parse_stamp(t["updatedAt"]) >= r["modified"]
                m, conflicts = merge(a_renamed, n, base and dict(
                    base, project=self.renamed.get(base.get("project"), base.get("project"))), newer)
                settle(m, self.today)
                if conflicts:
                    why = "newer" if t.get("updatedAt") else "the artifact's edit time is unknown"
                    self.conflicts.append((m["task"], conflicts, "artifact" if newer else "Nextcloud", why))
                if m != n:
                    self.actions.append({"key": key, "kind": "update", "remote": r, "have": n, "want": m})
                changes = artifact_fields(m, t["data"])
                if changes:
                    self.ops(key, {"op": "update", "path": f"tasks/{tid}", "ifVersion": t["version"],
                                   "data": changes})
                    self.counts["art_updated"] += 1
                self.ops(key, *self.state_op(tid, uid, m))
                self.final_projects.append(m["project"])
            elif a and not n:
                if s and base == to_base(a):  # deleted in Nextcloud, unchanged here since
                    self.ops(key, {"op": "delete", "path": f"tasks/{tid}", "ifVersion": t["version"]},
                             *self.state_delete(tid))
                    self.counts["art_deleted"] += 1
                    self.deletions += 1
                else:  # new here, or changed here after Nextcloud deleted it
                    m = settle(dict(a_renamed), self.today)
                    self.actions.append({"key": key, "kind": "create", "uid": uid, "want": m,
                                         "created": parse_stamp(t["data"].get("created") or t.get("updatedAt")
                                                                or self.now.isoformat())})
                    changes = artifact_fields(m, t["data"])
                    if changes:
                        self.ops(key, {"op": "update", "path": f"tasks/{tid}", "ifVersion": t["version"],
                                       "data": changes})
                    self.ops(key, *self.state_op(tid, uid, m))
                    self.final_projects.append(m["project"])
            elif n:  # deleted in the artifact
                if base is None or base == to_base(n):
                    self.actions.append({"key": key, "kind": "delete", "remote": r})
                    self.ops(key, *self.state_delete(tid))
                    self.deletions += 1
                else:  # changed in Nextcloud after the artifact deleted it: bring it back
                    m = settle(dict(n), self.today)
                    self.ops(key, {"op": "set", "path": f"tasks/{tid}", "data": self.new_doc(m, r)},
                             *self.state_op(tid, uid, m))
                    self.counts["art_created"] += 1
                    self.final_projects.append(m["project"])
            else:  # gone from both
                self.ops(key, *self.state_delete(tid))

        managed = self.wanted_lists(self.final_projects)
        for uid, r in self.remote.items():
            if uid in claimed or r["cal"]["name"] not in managed:
                continue
            tid = uuid.uuid4().hex[:20]
            m = settle(from_todo(r["todo"], r["cal"]["name"], None, self.tz), self.today)
            key = f"task:{tid}"
            self.ops(key, {"op": "set", "path": f"tasks/{tid}", "data": self.new_doc(m, r)},
                     *self.state_op(tid, uid, m))
            self.counts["art_created"] += 1
            self.final_projects.append(m["project"])
            claimed.add(uid)
        self.claimed = claimed

    def new_doc(self, m, r):
        created = r["todo"].first("CREATED")
        try:
            created_at = parse_ical_time(created[2], created[1], self.tz)[1] if created else None
        except ValueError:
            created_at = None
        created_at = created_at or self.now
        doc = {"task": m["task"], "list": "Done" if m["done"] else m["list"], "context": m["context"],
               "project": m["project"], "due": m["due"], "waiting_on": m["waiting_on"], "notes": m["notes"],
               "added": created_at.astimezone(self.tz).date().isoformat(), "done_on": m["done_on"],
               "created": created_at.astimezone(dt.timezone.utc).isoformat().replace("+00:00", "Z")}
        if m["done"]:
            doc["prev_list"] = m["list"]
        return doc

    def plan_projects(self):
        """Projects follow list renames and deletions in Nextcloud, and lists pulled
        from Nextcloud get a project."""
        ids = set(self.projects)
        used = {p for p in self.final_projects if p}

        def free_id(name):
            base = slugify(name, "project")
            pid, n = base, 2
            while pid in ids:
                pid, n = f"{base}-{n}", n + 1
            ids.add(pid)
            return pid

        for old, new in self.renamed.items():
            p = self.project_by_name[old]
            pid = free_id(new)
            self.ops(f"project:{old}",
                     {"op": "set", "path": f"projects/{pid}", "data": dict(p["data"], project=new)},
                     {"op": "delete", "path": f"projects/{p['id']}", "ifVersion": p["version"]})
            self.counts["projects_renamed"] += 1
        # Only a list that came from Nextcloud gets a project; a name artifact tasks
        # already carry without one stays as the artifact has it.
        known = {self.renamed.get(n, n) for n in self.project_by_name}
        known |= {self.renamed.get(p, p) for p in
                  (t["data"].get("project") for t in self.tasks.values()) if p}
        for name in sorted(used - known):
            cal = self.cal_by_name.get(name)
            self.ops(f"project:{name}", {"op": "set", "path": f"projects/{free_id(name)}", "data": {
                "project": name, "outcome": cal["description"] if cal else "", "area": ""}})
            self.counts["projects_created"] += 1
        for name in sorted(self.gone_lists):
            p = self.project_by_name.get(name)
            if p and name not in used and name not in self.renamed:
                self.ops(f"project:{name}", {"op": "delete", "path": f"projects/{p['id']}",
                                             "ifVersion": p["version"]})
                self.counts["projects_deleted"] += 1
                del self.project_by_name[name]

    # -- running it

    def run(self):
        # Never leave an earlier run's writes lying where they could be sent again.
        self.batch_file = os.path.join(self.args.out, "batches.json")
        self.docs_dir = os.path.join(self.args.out, "docs")
        if os.path.exists(self.batch_file):
            os.remove(self.batch_file)
        shutil.rmtree(self.docs_dir, ignore_errors=True)
        self.read_nextcloud()
        self.plan_lists()
        self.plan_tasks()
        self.plan_projects()
        lists = self.wanted_lists(self.final_projects)
        missing = sorted(n for n in lists if n not in self.cal_by_name)
        outcomes = {self.renamed.get(n, n): (p["data"].get("outcome") or "") for n, p in self.project_by_name.items()}

        # Lists this sync made or kept that it no longer needs, once emptied.
        moving_out = {}
        for act in self.actions:
            if act["kind"] in ("delete", "update") and (act["kind"] == "delete" or act["have"]["project"] != act["want"]["project"]):
                h = act["remote"]["cal"]["href"]
                moving_out[h] = moving_out.get(h, 0) + 1
        recorded = {rec["data"].get("href") for rec in self.list_state.values()}
        drop_lists = [c for c in self.cals if c["href"] in recorded and c["name"] not in lists
                      and self.per_cal[c["href"]] - moving_out.get(c["href"], 0) == 0]

        if self.deletions + len(drop_lists) > self.args.max_deletes:
            print(f"Stopping: this sync would delete {self.deletions} tasks and {len(drop_lists)} lists, "
                  f"more than --max-deletes {self.args.max_deletes}. Nothing was written. Check the "
                  "exports and Nextcloud, then rerun with a higher --max-deletes if it is right.",
                  file=sys.stderr)
            return 3

        failed_keys = set()
        if self.args.apply:
            for name in missing:
                try:
                    href = self.dav.mkcalendar(self.home, name, outcomes.get(name, ""))
                    cal = {"href": href, "name": name, "description": outcomes.get(name, "")}
                    self.cals.append(cal)
                    self.cal_by_name[name] = cal
                    self.per_cal[href] = 0
                    self.counts["lists_created"] += 1
                except DavError as e:
                    self.errors.append(f'Could not create the list "{name}": {e}')
            for name, outcome in sorted(outcomes.items()):
                cal = self.cal_by_name.get(name)
                if cal and outcome and cal["description"] != outcome:
                    try:
                        self.dav.set_description(cal["href"], outcome)
                    except DavError as e:
                        self.errors.append(f'Could not set the description of "{name}": {e}')
            for act in self.actions:
                try:
                    self.apply_action(act)
                except (DavError, KeyError, ValueError) as e:
                    failed_keys.add(act["key"])
                    self.errors.append(f"{act['kind']} {act.get('want', {}).get('task') or act['key']}: {e}")
            for cal in drop_lists:
                try:
                    self.dav.delete(cal["href"])
                    self.counts["lists_deleted"] += 1
                    self.cals.remove(cal)
                except DavError as e:
                    self.errors.append(f'Could not delete the empty list "{cal["name"]}": {e}')
        else:
            self.counts["lists_created"] = len(missing)
            self.counts["lists_deleted"] = len(drop_lists)
            for act in self.actions:
                self.count_action(act)

        # Remember which list is which project, to spot renames and deletions next time.
        seen = set()
        for cal in self.cals:
            if cal["name"] in lists and self.cal_by_name.get(cal["name"]) is cal:
                sid = slugify(cal["href"].rstrip("/").rsplit("/", 1)[-1], "list")
                seen.add(sid)
                rec = self.list_state.get(sid)
                data = {"href": cal["href"], "project": cal["name"]}
                if not rec or rec["data"] != data:
                    op = {"op": "set", "path": f"{LIST_STATE}/{sid}", "data": data}
                    if rec:
                        op["ifVersion"] = rec["version"]
                    self.ops("lists", op)
        for sid, rec in self.list_state.items():
            if sid not in seen:
                self.ops("lists", {"op": "delete", "path": f"{LIST_STATE}/{sid}", "ifVersion": rec["version"]})

        return self.report(failed_keys, lists)

    def count_action(self, act):
        if act["kind"] == "create":
            self.counts["nc_created"] += 1
        elif act["kind"] == "delete":
            self.counts["nc_deleted"] += 1
        else:
            if act["have"]["project"] != act["want"]["project"]:
                self.counts["nc_moved"] += 1
            self.counts["nc_updated"] += 1

    def apply_action(self, act):
        want = act.get("want")
        if act["kind"] == "create":
            cal = self.cal_by_name[want["project"] or NO_PROJECT]
            todo = Todo.new(act["uid"], act["created"])
            write_todo(todo, None, want, self.tz, self.now)
            name = re.sub(r"[^A-Za-z0-9@._-]", "_", act["uid"]) + ".ics"
            self.dav.put(cal["href"].rstrip("/") + "/" + name, todo.serialize(), create=True)
        elif act["kind"] == "delete":
            r = act["remote"]
            self.dav.delete(r["href"], r["etag"])
        else:
            r = act["remote"]
            href, etag = r["href"], r["etag"]
            if act["have"]["project"] != want["project"]:
                cal = self.cal_by_name[want["project"] or NO_PROJECT]
                dest = cal["href"].rstrip("/") + "/" + href.rstrip("/").rsplit("/", 1)[-1]
                self.dav.move(href, dest, etag)
                href, etag = dest, None
            todo = r["todo"]
            write_todo(todo, act["have"], want, self.tz, self.now)
            self.dav.put(href, todo.serialize(), etag)
        self.count_action(act)

    def batches(self, failed_keys):
        """The artifact's writes as calls to send in order. A group of writes that has to
        land together stays in one call. Groups without a delete go to db_write_files,
        each document written to a file first, so their text never has to pass through
        Claude; the rest go to db_write with their ops inline."""
        os.makedirs(self.docs_dir, exist_ok=True)
        files, ops = [], []
        for key in self.order:
            group = self.groups[key]
            if key in failed_keys or not group:
                continue
            if any(op["op"] == "delete" for op in group):
                ops.append(group)
                continue
            entries = []
            for op in group:
                name = re.sub(r"[^A-Za-z0-9_.-]", "_", op["path"].replace("/", "__")) + ".json"
                path = os.path.abspath(os.path.join(self.docs_dir, name))
                body = json.dumps(op["data"], ensure_ascii=False, separators=(",", ":"))
                with open(path, "w", encoding="utf-8") as f:
                    f.write(body)
                entry = {"op": op["op"], "path": op["path"], "file_path": path}
                if "ifVersion" in op:
                    entry["ifVersion"] = op["ifVersion"]
                entries.append((entry, len(body.encode())))
            files.append(entries)

        out = []
        for tool, groups, key in (("db_write_files", files, "files"), ("db_write", ops, "ops")):
            cur, size = [], 0
            for group in groups:
                gsize = sum(g[1] for g in group) if tool == "db_write_files" else 0
                if cur and (len(cur) + len(group) > BATCH_OPS or size + gsize > BATCH_BYTES):
                    out.append({"tool": tool, key: cur})
                    cur, size = [], 0
                if tool == "db_write_files":
                    cur.extend(entry for entry, _ in group)
                else:
                    cur.extend(group)
                size += gsize
            if cur:
                out.append({"tool": tool, key: cur})
        return out

    def report(self, failed_keys, lists):
        batches = self.batches(failed_keys)

        c = self.counts
        mode = "Applied to Nextcloud" if self.args.apply else "Dry run, nothing written"
        lines = [
            f"{mode}. Before this sync, Nextcloud held {len(self.remote)} tasks in {self.lists_before} task lists.",
            f"To Nextcloud: {c['nc_created']} created, {c['nc_updated']} updated "
            f"({c['nc_moved']} moved to another list), {c['nc_deleted']} deleted; "
            f"{c['lists_created']} lists created, {c['lists_deleted']} emptied lists deleted.",
            f"To the artifact: {c['art_created']} created, {c['art_updated']} updated, "
            f"{c['art_deleted']} deleted; projects {c['projects_created']} created, "
            f"{c['projects_renamed']} renamed, {c['projects_deleted']} deleted.",
        ]
        for task, fields, side, why in self.conflicts:
            lines.append(f'Changed on both sides, kept the {side}\'s ({why}): "{task}" ({", ".join(fields)})')
        for cal in self.cals:
            unsynced = sum(1 for r in self.remote.values()
                           if r["cal"] is cal and r["uid"] not in self.claimed)
            if cal["name"] not in lists and unsynced:
                lines.append(f'Not synced: the Nextcloud list "{cal["name"]}" ({unsynced} tasks) matches no '
                             "project. Make a project of that name in the artifact to sync it.")
        lines += self.notes
        lines += [f"ERROR {e}" for e in self.errors]
        n_ops = sum(len(b.get("files") or b.get("ops")) for b in batches)
        unknown = sum(1 for b in batches for w in (b.get("files") or b.get("ops"))
                      if "ifVersion" in w and w["ifVersion"] is None)
        if unknown:
            lines.append(f"{unknown} writes have ifVersion null: the export gave no versions. Fill each from "
                         "the version the artifact tool listed for that document before sending.")
        lines.append(f"Artifact writes: {n_ops} in {len(batches)} calls"
                     + ("" if self.args.apply else " (a dry run's: do not send these)") + f", in {self.batch_file}")
        with open(self.batch_file, "w", encoding="utf-8") as f:
            json.dump({"generated": self.now.isoformat(), "applied": bool(self.args.apply),
                       "batches": batches, "summary": lines}, f, indent=1, ensure_ascii=False)
        print("\n".join(lines))
        return 1 if self.errors else 0


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--tasks", help="export of the tasks collection (JSONL)")
    ap.add_argument("--projects", help="export of the projects collection (JSONL)")
    ap.add_argument("--state", help=f"export of the {STATE} collection (JSONL); leave out on the first sync")
    ap.add_argument("--list-state", help=f"export of the {LIST_STATE} collection (JSONL)")
    ap.add_argument("--base-url", default=os.environ.get("NEXTCLOUD_URL"),
                    help="Nextcloud's address, such as https://nextcloud.example.com; default $NEXTCLOUD_URL")
    ap.add_argument("--dav-url", help="the DAV root, if not BASE_URL/remote.php/dav/")
    ap.add_argument("--tz", default="Europe/London", help="the time zone dates are read in")
    ap.add_argument("--apply", action="store_true", help="write to Nextcloud; without it, only report")
    ap.add_argument("--max-deletes", type=int, default=10,
                    help="stop before writing anything if more tasks and lists than this would be deleted")
    ap.add_argument("--out", default=".nc-sync", help="directory for the artifact's writes: batches.json, "
                    "and docs/ for db_write_files; Claude's artifact tools may refuse files under /tmp")
    args = ap.parse_args()
    if not args.tasks:
        ap.error("--tasks is required")
    if not (args.base_url or args.dav_url):
        ap.error("give Nextcloud's address with --base-url or NEXTCLOUD_URL")
    try:
        sys.exit(Sync(args).run())
    except DavError as e:
        print(f"Nextcloud refused a request, nothing more was written: {e}", file=sys.stderr)
        sys.exit(2)


if __name__ == "__main__":
    main()
