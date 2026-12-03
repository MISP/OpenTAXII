#!/usr/bin/env python3
"""opentaxii-ctl - install, check, feed and remove an OpenTAXII (TAXII 2.1)
server on one Debian/Ubuntu machine running systemd (LXC container or VM).

Settings come from a configuration file: opentaxii-ctl.conf next to this
script, $OPENTAXII_CTL_CONFIG, or -c FILE. Run "opentaxii-ctl.py help".

Every run writes a log file in LOG_DIR. When something fails, the script
prints the step and the command that failed, and a hint when the cause is
recognised. "opentaxii-ctl.py report" bundles logs and diagnostics with
secrets redacted.

Standard library only, Python 3.10 or later. The same file also runs as two
helpers, which the script starts itself:
- "_client": TAXII 2.1 requests made with misp-cabby, in the client
  virtualenv (CLIENT_VENV);
- "_server": account, API root and collection changes made with OpenTAXII,
  in the server virtualenv, as the service user.

Adding a command: write a cmd_NAME method of Ctl (dashes in NAME become
underscores) and add its parser to build_parser().
"""

import argparse
import collections
import datetime
import difflib
import email.utils
import fcntl
import glob
import hashlib
import json
import os
import pwd
import re
import reprlib
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tarfile
import tempfile
import time
import traceback
import urllib.parse
import uuid

if sys.version_info < (3, 10):
    sys.exit("opentaxii-ctl needs Python 3.10 or later")

CTL_VERSION = "0.1.0"
TAXII_MT = "application/taxii+json;version=2.1"
GENERATOR = "opentaxii-ctl.py"

if sys.stderr.isatty() and not os.environ.get("NO_COLOR"):
    C_RED, C_GREEN, C_YELLOW = "\033[31m", "\033[32m", "\033[33m"
    C_BOLD, C_DIM, C_OFF = "\033[1m", "\033[2m", "\033[0m"
else:
    C_RED = C_GREEN = C_YELLOW = C_BOLD = C_DIM = C_OFF = ""


# ---------------------------------------------------------------------------
# TAXII answers, STIX objects and timestamps (used by the script and by the
# "_client" helper)
# ---------------------------------------------------------------------------

UTC = datetime.timezone.utc
STAMP = re.compile(
    r"(\d{4}-\d\d-\d\d)(?:[T ](\d\d:\d\d:\d\d)(?:\.(\d+))?)?(Z|[+-]\d\d:?\d\d)?$"
)
EPOCH = "1970-01-01T00:00:00.000000Z"
# Without X-TAXII-Date-Added-Last, the watermark is the server time of the
# first page minus this many seconds.
WATERMARK_MARGIN = 300


class TaxiiError(Exception):
    """A TAXII answer or an objects file the script cannot use."""


def clean(value):
    """VALUE as one line: runs of whitespace become one space."""
    return " ".join(str(value).split())


def yes_no(value):
    return "yes" if value else "no"


def is_yes(value):
    return str(value).lower() in ("yes", "y", "true", "1", "on")


def is_uuid(value):
    return bool(
        re.fullmatch(
            r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}",
            value,
        )
    )


def load_json(raw):
    """Bytes of a TAXII answer -> JSON value."""
    if not raw.strip():
        raise TaxiiError("empty response body")
    try:
        return json.loads(raw)
    except ValueError as error:
        snippet = clean(raw[:300].decode("utf-8", "replace"))
        raise TaxiiError(f"response is not JSON ({error}): {snippet}") from None


def load_object(raw):
    """Bytes of a TAXII answer -> JSON object."""
    data = load_json(raw)
    if not isinstance(data, dict):
        raise TaxiiError(f"response is not a JSON object: {clean(json.dumps(data))[:300]}")
    return data


def collection_line(item):
    """(id, can read, can write, title) of a collection resource."""
    return (
        str(item.get("id") or "-"),
        yes_no(item.get("can_read")),
        yes_no(item.get("can_write")),
        str(item.get("title") or ""),
    )


def parse_discovery(raw):
    """(default API root or "-", API roots) of a discovery answer."""
    data = load_object(raw)
    return str(data.get("default") or "-"), [str(root) for root in data.get("api_roots") or []]


def parse_apiroot(raw):
    """(max_content_length or "-", title) of an API root answer."""
    data = load_object(raw)
    return str(data.get("max_content_length") or "-"), str(data.get("title") or "")


def parse_collections(raw):
    return [collection_line(item) for item in load_object(raw).get("collections") or []]


def parse_collection(raw):
    return collection_line(load_object(raw))


def find_collection(raw, title):
    """IDs of the collections titled TITLE."""
    return [
        str(item.get("id"))
        for item in load_object(raw).get("collections") or []
        if item.get("title") == title
    ]


def parse_page(raw):
    """Envelope page -> (objects, more, next token or None)."""
    data = load_object(raw)
    objects = data.get("objects") or []
    if not isinstance(objects, list):
        raise TaxiiError('"objects" is not a list')
    return objects, bool(data.get("more")), data.get("next") or None


def type_summary(objects):
    """indicator=3,malware=1: the six most common object types."""
    types = collections.Counter(
        str(obj.get("type", "?")) for obj in objects if isinstance(obj, dict)
    )
    summary = ",".join(f"{name}={count}" for name, count in types.most_common(6))
    if len(types) > 6:
        summary += ",..."
    return summary


def first_id(objects):
    """ID of the first object, "-" when there is none."""
    if objects and isinstance(objects[0], dict):
        return str(objects[0].get("id") or "-")
    return "-"


def parse_status(raw):
    """A TAXII status resource. Raises TaxiiError, ValueError or TypeError
    when RAW is not one."""
    data = load_object(raw)
    failures = []
    for failure in (data.get("failures") or [])[:20]:
        if isinstance(failure, dict):
            failures.append((str(failure.get("id") or "-"), clean(failure.get("message") or "")[:300]))
    return {
        "status": str(data.get("status") or "-"),
        "ok": int(data.get("success_count") or 0),
        "failed": int(data.get("failure_count") or 0),
        "pending": int(data.get("pending_count") or 0),
        "id": str(data.get("id") or "-"),
        "failures": failures,
        "answer": data,
    }


def error_message(raw):
    """One line saying what a server answered: the TAXII error fields when
    the body is a TAXII error, else the start of the body."""
    text = raw.decode("utf-8", "replace").strip()
    if not text:
        return "(empty body)"
    try:
        data = json.loads(text)
    except ValueError:
        return clean(text)[:300]
    if isinstance(data, dict):
        parts = [
            clean(data[key])
            for key in ("title", "description", "error_code", "message", "details")
            if data.get(key)
        ]
        if parts:
            return " - ".join(parts)[:300]
    return clean(json.dumps(data))[:300]


def iter_objects(value):
    if isinstance(value, list):
        for item in value:
            yield from iter_objects(item)
    elif isinstance(value, dict) and isinstance(value.get("objects"), list):
        yield from value["objects"]
    elif isinstance(value, dict) and "type" in value and "id" in value:
        yield value
    else:
        raise ValueError("found JSON that is neither a STIX object, a bundle nor an envelope")


def read_objects(path):
    """STIX objects of a JSON file (envelope, bundle, object list) or of a
    JSON lines file. Raises TaxiiError."""
    with open(path, "rb") as stream:
        raw = stream.read()
    try:
        documents = [json.loads(raw)]
    except ValueError:
        documents = []
        for number, line in enumerate(raw.splitlines(), 1):
            if line.strip():
                try:
                    documents.append(json.loads(line))
                except ValueError as error:
                    raise TaxiiError(f"{path} line {number}: not JSON ({error})") from None
    try:
        return [obj for document in documents for obj in iter_objects(document)]
    except ValueError as error:
        raise TaxiiError(f"{path}: {error}") from None


def batches(objects, size):
    """OBJECTS in lists of SIZE."""
    return [objects[start:start + size] for start in range(0, len(objects), size)]


def parse_stamp(value):
    """RFC 3339 timestamp -> datetime in UTC; None when it is not one."""
    match = STAMP.match(str(value or "").strip())
    if not match:
        return None
    day, clock, fraction, zone = match.groups()
    stamp = datetime.datetime.strptime(f"{day}T{clock or '00:00:00'}", "%Y-%m-%dT%H:%M:%S")
    stamp = stamp.replace(microsecond=int((fraction or "0")[:6].ljust(6, "0")))
    offset = datetime.timedelta(0)
    if zone and zone != "Z":
        offset = datetime.timedelta(hours=int(zone[1:3]), minutes=int(zone[-2:]))
        if zone[0] == "-":
            offset = -offset
    return stamp.replace(tzinfo=datetime.timezone(offset)).astimezone(UTC)


def format_stamp(stamp):
    """The form OpenTAXII and misp-cabby use: six fraction digits and Z."""
    return stamp.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def version_key(value):
    """A version timestamp in the form OpenTAXII lists it."""
    stamp = parse_stamp(value)
    return format_stamp(stamp) if stamp else str(value)


def object_key(obj):
    """(id, version) as OpenTAXII stores an object: version is modified, else
    created, else 1970-01-01."""
    for field in ("modified", "created"):
        if field in obj:
            return str(obj.get("id")), version_key(obj[field])
    return str(obj.get("id")), EPOCH


def next_watermark(base, count, date, stamps):
    """Where the next sync starts: the latest X-TAXII-Date-Added-Last of the
    run; when objects came without that header, the server Date of the first
    page minus WATERMARK_MARGIN. Never earlier than BASE. "" when unknown."""
    seen = [stamp for stamp in map(parse_stamp, stamps) if stamp]
    candidates = [parse_stamp(base)] + seen
    if not seen and count > 0 and date:
        try:
            served = email.utils.parsedate_to_datetime(date)
        except (TypeError, ValueError):
            served = None
        if served is not None:
            if served.tzinfo is None:
                served = served.replace(tzinfo=UTC)
            candidates.append(served - datetime.timedelta(seconds=WATERMARK_MARGIN))
    candidates = [stamp for stamp in candidates if stamp]
    return format_stamp(max(candidates)) if candidates else ""


class Refused:
    """Objects a collection refused, kept across runs: one line per object,
    id, version and the server's message, tab separated. A new version of a
    refused object is not in the index: it is pushed again."""

    def __init__(self, path):
        self.path = path
        self.entries = {}
        if path and os.path.exists(path):
            with open(path) as stream:
                for line in stream:
                    fields = line.rstrip("\n").split("\t")
                    if len(fields) >= 2:
                        self.entries[(fields[0], fields[1])] = fields[2] if len(fields) > 2 else ""

    def split(self, objects):
        """objects -> (objects to push, objects refused before)."""
        push, known = [], []
        for obj in objects:
            (known if object_key(obj) in self.entries else push).append(obj)
        return push, known

    def add(self, obj, message):
        key = object_key(obj)
        if not self.path or key in self.entries:
            return
        self.entries[key] = clean(message)
        with open(self.path, "a") as stream:
            stream.write("\t".join(key + (self.entries[key],)) + "\n")

    def record(self, objects, status):
        """After a 2xx answer: the objects the status lists as failures join
        the index, the others leave it."""
        failures = {
            str(item.get("id")): item.get("message", "")
            for item in status.get("failures") or []
            if isinstance(item, dict)
        }
        for obj in objects:
            if str(obj.get("id")) in failures:
                self.add(obj, failures[str(obj.get("id"))])
        self.forget([obj for obj in objects if str(obj.get("id")) not in failures])

    def forget(self, objects):
        """Accepted objects leave the index. Returns how many did."""
        gone = {key for key in map(object_key, objects) if key in self.entries}
        if not gone:
            return 0
        for key in gone:
            del self.entries[key]
        with open(self.path + ".tmp", "w") as stream:
            for key, message in self.entries.items():
                stream.write("\t".join(key + (message,)) + "\n")
        os.replace(self.path + ".tmp", self.path)
        return len(gone)


def secs(seconds):
    """0.338519 -> 0.34s"""
    try:
        return f"{float(seconds):.2f}s"
    except (TypeError, ValueError):
        return "?s"


def human_size(count):
    try:
        count = int(float(count or 0))
    except ValueError:
        count = 0
    if count >= 1048576:
        return f"{count // 1048576}.{(count % 1048576) * 10 // 1048576} MB"
    if count >= 1024:
        return f"{count // 1024} KB"
    return f"{count} B"


# ---------------------------------------------------------------------------
# "_client" helper: TAXII 2.1 requests made with misp-cabby (cabby.client21),
# run with the client virtualenv.
#
#   _client CONFIG get SIDE KIND ROOT_URL [COLLECTION_ID]
#       One resource as JSON on stdout. KIND: discovery, apiroot, collections,
#       collection, objects1 (first page of one object).
#   _client CONFIG transfer [options]
#       Pages from a collection to another collection or a file, or the
#       objects of a file to a collection. Progress goes to stdout as events,
#       one JSON list per line: INFO/OK/WARN/DETAIL text, RESUME args,
#       CONTINUE args, TOTALS pages read ok failed pending skipped present,
#       REJECTS file, WATERMARK newest-date-added first-page-date (after
#       reading every page), ERROR, END.
#
# When a request fails, the failed request is described as JSON in the
# config's error_file and the exit code is 3: the script replays the request
# with curl to get the transport details.
# ---------------------------------------------------------------------------

# Characters of match[id] values per manifest request: gunicorn refuses
# request lines over 4094 bytes.
PRECHECK_URL_BUDGET = 3000


def id_batches(ids):
    """Split IDs into match[id] lists that keep the request line short."""
    batch, length = [], 0
    for value in ids:
        cost = len(urllib.parse.quote(value, safe="")) + 3  # and the %2C separator
        if batch and length + cost > PRECHECK_URL_BUDGET:
            yield batch
            batch, length = [], 0
        batch.append(value)
        length += cost
    if batch:
        yield batch


class TransferStats:
    def __init__(self):
        self.pages = self.read = self.ok = self.failed = self.pending = 0
        self.skipped = self.present = 0


class ClientHelper:
    """The "_client" helper. Imports misp-cabby: only runs in CLIENT_VENV."""

    def __init__(self, config):
        import requests
        from cabby.client21 import Client21
        from cabby.exceptions import InvalidResponseError

        self.requests = requests
        self.client_class = Client21
        self.invalid_response = InvalidResponseError
        self.failures = (requests.RequestException, InvalidResponseError, ValueError, OSError)
        self.config = config
        self.events = False
        self.last = {}

    def emit(self, kind, *fields):
        if self.events:
            print(json.dumps([kind] + [clean(field) for field in fields]), flush=True)
        elif kind in ("INFO", "OK", "WARN", "DETAIL"):
            print(clean(fields[0]), file=sys.stderr)

    def emit_totals(self, stats):
        self.emit("TOTALS", stats.pages, stats.read, stats.ok, stats.failed, stats.pending,
                  stats.skipped, stats.present)

    def remember(self, response, *args, **kwargs):
        """requests hook: keep the last response, log each request."""
        request = response.request
        self.last.update(
            url=request.url,
            status=response.status_code,
            content_type=response.headers.get("Content-Type", ""),
            size=len(response.content),
            headers=response.headers,
        )
        url = request.url
        if len(url) > 300:
            url = f"{url[:200]}... ({len(url)} characters)"
        self.emit("DETAIL", f"cabby: {request.method} {url} -> HTTP {response.status_code} "
                            f"in {secs(response.elapsed.total_seconds())} ({human_size(self.last['size'])})")

    def fail(self, exc, side, op, method, url, collection_url=None):
        """Describe the failed request for the script, then exit 3."""
        response = getattr(exc, "response", None)
        request = getattr(exc, "request", None)
        record = {
            "side": side,
            "op": op,
            "method": method,
            "url": getattr(request, "url", None) or url,
            "exception": type(exc).__name__,
            "message": clean(exc)[:1000],
            "collection_url": collection_url,
        }
        if response is not None:
            record.update(status=response.status_code,
                          content_type=response.headers.get("Content-Type", ""),
                          server_message=error_message(response.content))
        elif isinstance(exc, self.invalid_response) and self.last:
            # The answer arrived but broke a TAXII rule: the hook saw it.
            record.update(url=self.last["url"], status=self.last["status"],
                          content_type=self.last["content_type"])
        with open(self.config["error_file"], "w") as stream:
            json.dump(record, stream)
        self.emit("ERROR", op)
        sys.exit(3)

    def client_for(self, side):
        conf = self.config["sides"][side]
        client = self.client_class(conf["discovery"], headers=conf.get("headers") or None,
                                   timeout=self.config["timeout"])
        client.set_auth(username=conf.get("username"), password=conf.get("password"),
                        ca_cert=conf.get("ca") or None)
        if conf.get("insecure"):
            import urllib3

            urllib3.disable_warnings()
            client.session.verify = False
        client.session.hooks["response"].append(self.remember)
        return client

    def api_root(self, side, root_url, op):
        try:
            return self.client_for(side).api_root(root_url)
        except self.failures as exc:
            self.fail(exc, side, op, "GET", root_url)

    def get(self, side, kind, root_url="", collection_id=""):
        url = root_url
        try:
            if kind == "discovery":
                client = self.client_for(side)
                url = client.discovery_url
                data = client.discover()
            else:
                root = self.client_for(side).api_root(root_url)
                if kind == "apiroot":
                    data = root.info()
                elif kind == "collections":
                    url = root_url + "collections/"
                    data = root.get_collections()
                elif kind == "collection":
                    url = f"{root_url}collections/{collection_id}/"
                    data = root.get_collection(collection_id)
                elif kind == "objects1":
                    url = f"{root_url}collections/{collection_id}/objects/?limit=1"
                    data = next(iter(root.object_pages(collection_id, limit=1)))
                else:
                    sys.exit(f"unknown resource {kind}")
        except self.failures as exc:
            self.fail(exc, side, f"get {kind}", "GET", url)
        json.dump(data, sys.stdout)

    def pull(self, args, target, out, stats):
        op_url = f"{args.src_root}collections/{args.src_collection}/objects/"
        root = self.api_root(args.src, args.src_root, f"connect to {args.src}")
        match = {}
        for item in args.match:
            field, _, value = item.partition("=")
            match.setdefault(field, []).append(value)
        # The script passes --added-after normalised by format_stamp: the
        # exact form misp-cabby accepts.
        filters = {"limit": args.limit, "match": match or None, "next_token": args.next,
                   "added_after": args.added_after or None}
        pages = root.object_pages(args.src_collection, **filters)
        token = args.next
        number = 0
        warned = False
        complete = False
        newest = first_date = None
        while True:
            self.emit("RESUME", f"--next {shlex.quote(token)}" if token else "")
            started = time.monotonic()
            try:
                page = next(pages)
            except StopIteration:
                complete = True
                break
            except self.failures as exc:
                self.fail(exc, args.src, f"page {number + 1}: read from {args.src}", "GET", op_url)
            number += 1
            headers = self.last.get("headers") or {}
            stamp = parse_stamp(headers.get("X-TAXII-Date-Added-Last"))
            if stamp and (newest is None or stamp > newest):
                newest = stamp
            if first_date is None:
                first_date = headers.get("Date") or "-"
            objects = page.get("objects") or []
            stats.pages = number
            stats.read += len(objects)
            summary = type_summary(objects)
            self.emit("INFO", f"page {number}: {len(objects)} objects from {args.src} in "
                              f"{secs(time.monotonic() - started)} ({human_size(self.last.get('size', 0))})"
                              + (f": {summary}" if summary else ""))
            self.emit("DETAIL", f"page {number}: more={page.get('more')} next={page.get('next')}")
            if objects:
                if target is not None:
                    target.push(objects, f"page {number}", stats)
                else:
                    out.write(json.dumps({"objects": objects}) + "\n")
                    out.flush()
            self.emit_totals(stats)
            if not page.get("more"):
                complete = True
                break
            token = page.get("next") or None
            if token is None and not warned:
                warned = True
                self.emit("WARN", f"the {args.src} server pages with X-TAXII-Date-Added-Last instead of "
                                  "'next': an interrupted run cannot resume from the failed page")
            if args.max_pages and number >= args.max_pages:
                self.emit("INFO", f"stopping after {number} pages (--max-pages)")
                if token:
                    self.emit("CONTINUE", f"--next {shlex.quote(token)}")
                break
        if complete:
            self.emit("WATERMARK", format_stamp(newest) if newest else "-", first_date or "-")

    def push_file(self, args, target, stats):
        try:
            chunks = batches(read_objects(args.file), args.batch)
        except (OSError, TaxiiError) as error:
            sys.exit(str(error))
        for number, objects in enumerate(chunks, 1):
            if number < args.start:
                continue
            self.emit("RESUME", f"--start {number}")
            stats.pages = number
            stats.read += len(objects)
            target.push(objects, f"batch {number}/{len(chunks)}", stats)
            self.emit_totals(stats)

    def transfer(self, argv):
        self.events = True
        parser = argparse.ArgumentParser(prog="_client transfer")
        parser.add_argument("--src")
        parser.add_argument("--src-root")
        parser.add_argument("--src-collection")
        parser.add_argument("--dst")
        parser.add_argument("--dst-root")
        parser.add_argument("--dst-collection")
        parser.add_argument("--out")
        parser.add_argument("--out-fd", type=int)
        parser.add_argument("--file")
        parser.add_argument("--batch", type=int, default=500)
        parser.add_argument("--start", type=int, default=1)
        parser.add_argument("--limit", type=int)
        parser.add_argument("--added-after")
        parser.add_argument("--match", action="append", default=[])
        parser.add_argument("--next")
        parser.add_argument("--max-pages", type=int, default=0)
        parser.add_argument("--strict", action="store_true")
        parser.add_argument("--rejects")
        parser.add_argument("--refused")
        parser.add_argument("--skip-refused", action="store_true")
        parser.add_argument("--precheck", action="store_true")
        args = parser.parse_args(argv)
        stats = TransferStats()
        target = None
        if args.dst:
            target = ClientTarget(self, args.dst, args.dst_root, args.dst_collection, args)
        if args.file:
            self.push_file(args, target, stats)
        else:
            out = None
            if args.out_fd is not None:
                out = os.fdopen(args.out_fd, "w")
            elif args.out:
                out = open(args.out, "a")
            self.pull(args, target, out, stats)
            if out is not None:
                out.close()
        self.emit_totals(stats)
        self.emit("RESUME", "")
        self.emit("END")


class ClientTarget:
    """A collection that receives objects, for the "_client" helper."""

    def __init__(self, helper, side, root_url, collection_id, args):
        self.helper = helper
        self.side = side
        self.collection_id = collection_id
        self.url = f"{root_url}collections/{collection_id}/"
        self.root = helper.api_root(side, root_url, f"connect to {side}")
        self.strict = args.strict
        self.rejects = args.rejects
        self.refused = Refused(args.refused)
        self.skip_refused = args.skip_refused
        self.precheck = args.precheck

    def _add(self, objects):
        return self.root.add_objects(self.collection_id, {"objects": objects})

    def fail(self, exc, op, method="POST", url=None):
        self.helper.fail(exc, self.side, op, method, url or self.url + "objects/", self.url)

    def push(self, objects, label, stats):
        emit = self.helper.emit
        if self.skip_refused:
            objects, known = self.refused.split(objects)
            if known:
                stats.skipped += len(known)
                emit("INFO", f"{label}: skipped {len(known)} objects {self.side} refused in an earlier run")
        if self.precheck and objects:
            objects = self.drop_present(objects, label, stats)
        if not objects:
            return
        started = time.monotonic()
        try:
            status = self._add(objects)
        except self.helper.requests.HTTPError as exc:
            code = exc.response.status_code if exc.response is not None else None
            if code in (400, 422) and not self.strict:
                emit("WARN", f"{label}: {self.side} refused the page with HTTP {code}: "
                             f"{error_message(exc.response.content)}")
                self.isolate(objects, label, stats)
                return
            self.fail(exc, f"{label}: push to {self.side}")
        except self.helper.failures as exc:
            self.fail(exc, f"{label}: push to {self.side}")
        self.refused.record(objects, status)
        self.report(status, label, stats, time.monotonic() - started)

    def drop_present(self, objects, label, stats):
        """--precheck: leave out the (id, version) pairs the manifest of the
        collection already lists."""
        started = time.monotonic()
        present = set()
        try:
            for batch in id_batches(sorted({str(obj.get("id")) for obj in objects})):
                for page in self.root.manifest_pages(self.collection_id,
                                                     match={"id": batch, "version": "all"}):
                    for entry in page.get("objects") or []:
                        present.add((entry.get("id"), version_key(entry.get("version"))))
        except self.helper.requests.HTTPError as exc:
            code = exc.response.status_code if exc.response is not None else "?"
            self.helper.emit("WARN", f"{label}: pre-check: {self.side} answered HTTP {code} "
                                     "to the manifest request: pushing without pre-check from now on")
            self.precheck = False
            return objects
        except self.helper.failures as exc:
            self.fail(exc, f"{label}: pre-check on {self.side}", "GET", self.url + "manifest/")
        push = [obj for obj in objects if object_key(obj) not in present]
        stats.present += len(objects) - len(push)
        self.helper.emit("INFO", f"{label}: pre-check: {len(objects) - len(push)} of {len(objects)} objects "
                                 f"already in {self.side} ({secs(time.monotonic() - started)})")
        return push

    def report(self, status, label, stats, seconds):
        emit = self.helper.emit
        accepted = int(status.get("success_count") or 0)
        refused = int(status.get("failure_count") or 0)
        pending = int(status.get("pending_count") or 0)
        stats.ok += accepted
        stats.failed += refused
        stats.pending += pending
        line = (f"{label}: {self.side} accepted {accepted}, refused {refused}, pending {pending} "
                f"(status {status.get('status', '?')}, {secs(seconds)})")
        if refused:
            emit("WARN", line)
            for failure in (status.get("failures") or [])[:20]:
                emit("WARN", f"  refused {failure.get('id', '?')}: {failure.get('message', '')}")
        else:
            emit("OK", line)
        emit("DETAIL", f"{label}: status id {status.get('id', '-')}")

    def isolate(self, objects, label, stats):
        """The server refused the whole page: find the invalid objects."""
        emit = self.helper.emit
        emit("WARN", f"{label}: retrying its {len(objects)} objects one by one to find the invalid ones")
        accepted = refused = 0
        for obj in objects:
            try:
                status = self._add([obj])
            except self.helper.requests.HTTPError as exc:
                if exc.response is None or exc.response.status_code not in (400, 422):
                    self.fail(exc, f"{label}: push of one object to {self.side}")
                refused += 1
                stats.failed += 1
                message = error_message(exc.response.content)
                emit("WARN", f"  refused {obj.get('id', '?')}: {message}")
                with open(self.rejects, "a") as stream:
                    stream.write(json.dumps({"objects": [obj]}) + "\n")
                emit("REJECTS", self.rejects)
                self.refused.add(obj, message)
                continue
            except self.helper.failures as exc:
                self.fail(exc, f"{label}: push of one object to {self.side}")
            self.refused.record([obj], status)
            accepted += int(status.get("success_count") or 0)
            stats.ok += int(status.get("success_count") or 0)
            stats.pending += int(status.get("pending_count") or 0)
        emit("WARN", f"{label}: {self.side} accepted {accepted}, refused {refused} (saved to {self.rejects})")


def client_main(argv):
    """Entry point of the "_client" helper: CONFIG get|transfer ARGS..."""
    with open(argv[0]) as stream:
        helper = ClientHelper(json.load(stream))
    command, args = argv[1], argv[2:]
    if command == "get":
        helper.get(*args)
    elif command == "transfer":
        helper.transfer(args)
    else:
        sys.exit(f"unknown command {command}")


# ---------------------------------------------------------------------------
# "_server" helper: runs with the OpenTAXII virtualenv as the service user,
# with OPENTAXII_CONFIG set. Reads the password from OTCTL_PASSWORD.
# ---------------------------------------------------------------------------


def server_main(argv):
    """Entry point of the "_server" helper: COMMAND ARGS..."""
    from opentaxii.cli import app
    from opentaxii.persistence.sqldb import taxii2models
    from sqlalchemy import func

    command, args = argv[0], argv[1:]
    server = app.taxii_server
    if server.servers.taxii2 is None:
        sys.exit("TAXII 2 is disabled in the server configuration")
    api = server.servers.taxii2.persistence.api
    session = api.db.session
    password = os.environ.get("OTCTL_PASSWORD", "")

    def object_counts():
        model = taxii2models.STIXObject
        query = session.query(model.collection_id, func.count()).group_by(model.collection_id)
        return {str(collection_id): count for collection_id, count in query.all()}

    with app.app_context():
        if command == "auth-check":
            (username,) = args
            names = sorted(account.username for account in server.auth.get_accounts())
            print("accounts", ",".join(names) or "-")
            if username not in names:
                print("password no-account")
            elif server.auth.authenticate(username, password):
                print("password ok")
            else:
                print("password wrong")

        elif command == "account-ensure":
            (username,) = args
            if not password:
                sys.exit("empty password")
            account = next((a for a in server.auth.get_accounts() if a.username == username), None)
            if account is None:
                server.auth.api.create_account(username=username, password=password, is_admin=True)
                print("created")
                return
            changes = []
            if not server.auth.authenticate(username, password):
                changes.append("password")
            if not account.is_admin:
                account.is_admin = True
                changes.append("admin")
            if changes:
                server.auth.api.update_account(account, password if "password" in changes else None)
                print("updated", ",".join(changes))
            else:
                print("unchanged")

        elif command == "roots":
            for root in api.get_api_roots():
                print(root.id, yes_no(root.default), yes_no(root.is_public), root.title)

        elif command == "root-ensure":
            root_id, title, description, public = args
            roots = api.get_api_roots()
            if root_id:
                root = api.get_api_root(uuid.UUID(root_id))
                if root is not None:
                    print(root.id, "exists", yes_no(root.default))
                    return
                default = not any(r.default for r in roots)
            else:
                defaults = [r for r in roots if r.default]
                if defaults:
                    print(defaults[0].id, "exists", "yes")
                    return
                root_id, default = None, True
            root = api.add_api_root(
                title=title,
                description=description or None,
                default=default,
                is_public=is_yes(public),
                api_root_id=root_id,
            )
            print(root.id, "created", yes_no(default))

        elif command == "collections":
            (root_id,) = args
            counts = object_counts()
            for collection in api.get_collections(uuid.UUID(root_id)):
                print(
                    collection.id,
                    counts.get(str(collection.id), 0),
                    yes_no(collection.is_public),
                    yes_no(collection.is_public_write),
                    collection.title,
                )

        elif command in ("collection-ensure", "collection-add"):
            root_id, collection_id, title, description, alias, public, public_write = args
            root_uuid = uuid.UUID(root_id)
            if api.get_api_root(root_uuid) is None:
                sys.exit(f"API root {root_id} does not exist")
            if command == "collection-ensure":
                if collection_id:
                    existing = api.get_collection(root_uuid, collection_id)
                    if existing is not None:
                        print(existing.id, "exists", existing.title)
                        return
                else:
                    matches = [c for c in api.get_collections(root_uuid) if c.title == title]
                    if len(matches) > 1:
                        sys.exit(f"{len(matches)} collections are titled {title!r}: "
                                 "set LOCAL_COLLECTION_ID to the one to use")
                    if matches:
                        print(matches[0].id, "exists", title)
                        return
            if not title:
                sys.exit("a title is needed to create a collection")
            if collection_id:
                model = taxii2models.Collection
                other = session.query(model).filter(model.id == uuid.UUID(collection_id)).one_or_none()
                if other is not None:
                    sys.exit(f"collection {collection_id} already exists in API root {other.api_root_id}")
                obj = model(
                    id=uuid.UUID(collection_id),
                    api_root_id=root_uuid,
                    title=title,
                    description=description or None,
                    alias=alias or None,
                    is_public=is_yes(public),
                    is_public_write=is_yes(public_write),
                )
                session.add(obj)
                session.commit()
                print(obj.id, "created", title)
            else:
                created = api.add_collection(
                    api_root_id=root_uuid,
                    title=title,
                    description=description or None,
                    alias=alias or None,
                    is_public=is_yes(public),
                    is_public_write=is_yes(public_write),
                )
                print(created.id, "created", title)

        else:
            sys.exit(f"unknown helper command {command}")


# ---------------------------------------------------------------------------
# Configuration file: shell syntax, KEY=value
# ---------------------------------------------------------------------------

CONFIG_DEFAULTS = {
    "OPENTAXII_VERSION": "1.0.0",
    "OPENTAXII_PACKAGE": "",
    "GUNICORN_PACKAGE": "gunicorn>=23.0.0",
    "EXTRA_PIP_PACKAGES": "",
    "TAXII_CLIENT": "cabby",
    "CABBY_PACKAGE": "misp-cabby==1.0.0",
    "CLIENT_VENV": "",
    "INSTALL_DIR": "/opt/opentaxii",
    "CONF_DIR": "/etc/opentaxii",
    "DATA_DIR": "/var/lib/opentaxii",
    "SERVICE_NAME": "opentaxii",
    "SERVICE_USER": "opentaxii",
    "DOMAIN": "localhost",
    "LISTEN_ADDRESS": "127.0.0.1",
    "LISTEN_PORT": "9000",
    "WORKERS": "2",
    "TIMEOUT": "300",
    "MAX_CONTENT_LENGTH": "209715200",
    "TLS": "yes",
    "TLS_CERT": "",
    "TLS_KEY": "",
    "TLS_DAYS": "825",
    "AUTH_SECRET": "",
    "TOKEN_TTL": "3600",
    "AUTH_DB_URL": "",
    "DATA_DB_URL": "",
    "SERVER_TITLE": "TAXII2 Server",
    "PUBLIC_DISCOVERY": "yes",
    "LOCAL_URL": "",
    "LOCAL_USER": "admin",
    "LOCAL_PASSWORD": "",
    "LOCAL_ROOT_ID": "",
    "LOCAL_ROOT_TITLE": "Default",
    "LOCAL_ROOT_DESCRIPTION": "",
    "LOCAL_ROOT_PUBLIC": "no",
    "LOCAL_COLLECTION_ID": "",
    "LOCAL_COLLECTION_TITLE": "Feed",
    "LOCAL_COLLECTION_DESCRIPTION": "",
    "LOCAL_COLLECTION_ALIAS": "",
    "LOCAL_COLLECTION_PUBLIC": "no",
    "LOCAL_COLLECTION_PUBLIC_WRITE": "no",
    "REMOTE_URL": "",
    "REMOTE_COLLECTION_ID": "",
    "REMOTE_COLLECTION_TITLE": "",
    "REMOTE_AUTH": "bearer",
    "REMOTE_TOKEN": "",
    "REMOTE_USER": "",
    "REMOTE_PASSWORD": "",
    "REMOTE_CA": "",
    "REMOTE_INSECURE": "no",
    "PAGE_LIMIT": "",
    "PUSH_BATCH": "500",
    "HTTP_TIMEOUT": "300",
    "SKIP_REFUSED": "no",
    "STATE_DIR": "/var/lib/opentaxii-ctl",
    "LOG_DIR": "/var/log/opentaxii-ctl",
    "LOG_KEEP": "50",
    "BACKUP_DIR": "/root",
}
SECRET_KEYS = ("AUTH_SECRET", "LOCAL_PASSWORD", "REMOTE_TOKEN", "REMOTE_PASSWORD")
YES_NO_KEYS = ("TLS", "PUBLIC_DISCOVERY", "LOCAL_ROOT_PUBLIC", "LOCAL_COLLECTION_PUBLIC",
               "LOCAL_COLLECTION_PUBLIC_WRITE", "REMOTE_INSECURE", "SKIP_REFUSED")
NUMBER_KEYS = ("LISTEN_PORT", "WORKERS", "TIMEOUT", "MAX_CONTENT_LENGTH", "TLS_DAYS", "TOKEN_TTL",
               "PUSH_BATCH", "HTTP_TIMEOUT", "LOG_KEEP")
PATH_KEYS = ("INSTALL_DIR", "CONF_DIR", "DATA_DIR", "STATE_DIR", "LOG_DIR", "BACKUP_DIR")
SHELL_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
POSITIVE = re.compile(r"[1-9][0-9]*")
SAFE_PATH = re.compile(r"/[A-Za-z0-9._/-]+")


class ConfigError(Exception):
    """A line of the configuration file the script cannot read."""


def shell_expand(text, pos, values):
    """$NAME or ${NAME} at TEXT[POS] -> (value, position after it)."""
    rest = text[pos + 1:]
    if rest.startswith("{"):
        end = rest.find("}")
        name = rest[1:end] if end > 0 else rest[1:]
        if end < 0 or not SHELL_NAME.fullmatch(name):
            raise ConfigError(f"unsupported expansion ${{{name}")
        after = pos + end + 2
    else:
        match = SHELL_NAME.match(rest)
        if not match:
            if rest[:1] and (rest[0].isdigit() or rest[0] in "?!$#@*-("):
                raise ConfigError(f"unsupported expansion ${rest[0]}")
            return "$", pos + 1
        name = match.group()
        after = pos + len(name) + 1
    if name in values:
        return values[name], after
    if name in os.environ:
        return os.environ[name], after
    raise ConfigError(f"${name} is not set")


def shell_word(text, values):
    """The shell word at the start of TEXT -> (value, rest of TEXT). Quotes,
    backslashes and $NAME work as in the shell."""
    out = []
    pos = 0
    while pos < len(text):
        char = text[pos]
        if char in " \t":
            break
        if char == "\\":
            if pos + 1 >= len(text):
                raise ConfigError("a value cannot continue on the next line")
            out.append(text[pos + 1])
            pos += 2
        elif char == "'":
            end = text.find("'", pos + 1)
            if end < 0:
                raise ConfigError("unterminated single quote")
            out.append(text[pos + 1:end])
            pos = end + 1
        elif char == '"':
            pos += 1
            while True:
                if pos >= len(text):
                    raise ConfigError("unterminated double quote")
                char = text[pos]
                if char == '"':
                    pos += 1
                    break
                if char == "\\" and pos + 1 < len(text) and text[pos + 1] in '$`"\\':
                    out.append(text[pos + 1])
                    pos += 2
                elif char == "$":
                    value, pos = shell_expand(text, pos, values)
                    out.append(value)
                elif char == "`":
                    raise ConfigError("command substitution is not supported")
                else:
                    out.append(char)
                    pos += 1
        elif char == "$":
            value, pos = shell_expand(text, pos, values)
            out.append(value)
        elif char in "`;|&<>()":
            raise ConfigError(f"unsupported shell syntax {char!r}")
        else:
            out.append(char)
            pos += 1
    return "".join(out), text[pos:]


def parse_config(text, values):
    """Apply the KEY=value lines of TEXT to VALUES, in order. Returns the
    names set, in order."""
    names = []
    for number, line in enumerate(text.split("\n"), 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        match = re.match(r"(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)=", line)
        try:
            if not match:
                raise ConfigError("not a KEY=value setting")
            value, rest = shell_word(line[match.end():], values)
            rest = rest.strip()
            if rest and not rest.startswith("#"):
                raise ConfigError("text after the value: quote values that hold spaces")
        except ConfigError as error:
            raise ConfigError(f"line {number}: {error}") from None
        values[match.group(1)] = value
        names.append(match.group(1))
    return names


def describe_secret(value):
    """Length and suspicious characters of a secret, never the value."""
    if not value:
        return "(empty)"
    notes = ""
    if value != value.strip():
        notes += ", leading or trailing whitespace"
    if "\r" in value:
        notes += ", contains a carriage return"
    if not value.isprintable():
        notes += ", non-printable characters"
    if value == "change-me":
        notes += ", still the example value"
    return f"*** ({len(value)} characters{notes})"


class Config:
    """Settings, as strings: the defaults, then the configuration file, then
    the derived values (VENV, SERVER_YML, UNIT_FILE)."""

    def __init__(self, values):
        self.__dict__.update(values)


# ---------------------------------------------------------------------------
# Small tools
# ---------------------------------------------------------------------------

URL_PASSWORD = re.compile(r"(://[^/:@\s]+:)[^*@/\s][^@/\s]*@")
AUTH_HEADER = re.compile(r"([Aa]uthorization:[ \t]*)([A-Za-z]+[ \t]+)?[^ \t\n]+")


def output_of(*cmd, stderr=False):
    """Standard output of CMD without the final newlines (and its standard
    error with stderr=True); "" when it cannot run."""
    try:
        proc = subprocess.run(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT if stderr else subprocess.DEVNULL,
                              text=True, errors="replace")
    except OSError:
        return ""
    return proc.stdout.rstrip("\n")


def succeeds(*cmd):
    """CMD runs and exits with 0. Output discarded."""
    try:
        return subprocess.run(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL).returncode == 0
    except OSError:
        return False


def last_lines(text, count):
    return "\n".join(text.splitlines()[-count:])


def stamp_now():
    return time.strftime("%Y%m%d-%H%M%S")


def file_sha256(path):
    try:
        with open(path, "rb") as stream:
            return hashlib.sha256(stream.read()).hexdigest()
    except OSError:
        return ""


def make_dir(path, owner=None, group=None, mode=None):
    """install -d: create PATH and its parents, set the owner and mode of PATH."""
    os.makedirs(path, exist_ok=True)
    if owner is not None:
        shutil.chown(path, owner, group)
    if mode is not None:
        os.chmod(path, mode)


def user_exists(name):
    try:
        pwd.getpwnam(name)
    except KeyError:
        return False
    return True


def os_release():
    """Fields of /etc/os-release, {} when it cannot be read."""
    import platform

    try:
        return platform.freedesktop_os_release()
    except OSError:
        return {}


def curl_quote(value):
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


yaml_quote = curl_quote


class HttpResult:
    """The last HTTP request made with curl, or what the TAXII client saw.
    code is "000" when no complete response arrived."""

    def __init__(self):
        self.code = "000"
        self.time = ""
        self.up = ""
        self.down = ""
        self.err = ""
        self.ctype = ""
        self.headers = ""

    def header(self, name):
        """A response header, or ""."""
        value = ""
        for line in self.headers.splitlines():
            key, sep, rest = line.partition(":")
            if sep and key.strip().lower() == name.lower():
                value = rest.strip()
        return value


class PullOptions:
    """Options of sync, copy and pull."""

    def __init__(self):
        self.limit = ""
        self.added_after = ""
        self.next = ""
        self.max_pages = 0
        self.match = []
        self.full = False
        self.precheck = False
        self.strict = False
        self.skip_refused_option = ""


# ---------------------------------------------------------------------------
# One run of the script
# ---------------------------------------------------------------------------


class Ctl:
    """One run: configuration, log, temporary files, and the state the steps
    share. Methods named cmd_* are the commands."""

    def __init__(self, options):
        self.me = sys.argv[0]
        self.prog = os.path.basename(self.me)
        self.script_path = os.path.realpath(__file__)
        self.script_dir = os.path.dirname(self.script_path)
        self.config_path = options.config or ""
        self.verbose = options.verbose
        self.debug = options.debug
        self.assume_yes = options.yes
        self.force_curl = options.curl
        self.command = options.command
        self.step_name = "start"
        self.start_time = self.step_start = time.monotonic()
        self.log_path = ""
        self.log_stream = None
        self.tmp = ""
        self.lock_stream = None
        self.resume_hint = ""
        self.secrets = []
        self.cfg = Config(CONFIG_DEFAULTS)
        self.client_mode = ""
        self.root_url = {}
        self.collection_id = {}
        self.collection_url = {}
        self.last = HttpResult()
        self.body = b""
        self.fetch_via = ""
        self.client_err = ""
        self.client_ok = ""
        self.client_http_warned = set()
        self.check_failed = 0
        self.run_out = ""
        self.server_out = ""
        self.setup_root = ""
        self.setup_collection = ""
        # Transfers
        self.pull = PullOptions()
        self.pull_complete = False
        self.skip_known = False
        self.rejects = ""
        self.refused_index = ""
        self.state_ok = False
        self.wm_file = self.wm_key = self.wm_saved = self.wm_base = self.wm_date = ""
        self.wm_save = self.wm_moved = False
        self.wm_stamps = []
        self.totals = TransferStats()

    # -- Output, logging and redaction ---------------------------------------

    def redact(self, text):
        """Every configured secret becomes ***, and passwords in URLs
        (https://user:password@host, proxies included)."""
        text = str(text)
        for secret in self.secrets:
            if len(secret) >= 3:
                text = text.replace(secret, "***")
        return URL_PASSWORD.sub(r"\1***@", text)

    def redact_stream(self, text):
        """Same as redact, plus Authorization headers."""
        if isinstance(text, bytes):
            text = text.decode("utf-8", "replace")
        return "\n".join(AUTH_HEADER.sub(r"\1\2***", line, count=1)
                         for line in self.redact(text).split("\n"))

    def emit(self, level, color, message):
        """Terminal (stderr) and log file."""
        message = self.redact(message)
        if self.log_stream:
            self.log_stream.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {level:<5} "
                                  f"[{self.step_name}] {message}\n")
            self.log_stream.flush()
        print(f"{color}{time.strftime('%H:%M:%S')} {level:<5}{C_OFF} {message}", file=sys.stderr, flush=True)

    def info(self, message):
        self.emit("INFO", "", message)

    def ok(self, message):
        self.emit("OK", C_GREEN, message)

    def warn(self, message):
        self.emit("WARN", C_YELLOW, message)

    def err(self, message):
        self.emit("ERROR", C_RED, message)

    def hint(self, message):
        self.emit("HINT", C_YELLOW, message)

    def passed(self, message):
        self.emit("PASS", C_GREEN, message)

    def fail(self, message, *hints):
        """A failed check; the run goes on."""
        self.emit("FAIL", C_RED, message)
        for text in hints:
            if text:
                self.hint(text)
        self.check_failed += 1

    def die(self, message, *hints):
        self.err(message)
        for text in hints:
            if text:
                self.hint(text)
        raise SystemExit(1)

    def usage_error(self, message):
        print(f'{self.prog}: {message}\nRun "{self.prog} help" for usage.', file=sys.stderr)
        raise SystemExit(2)

    def detail(self, message):
        """Log file only (terminal too with -v)."""
        message = self.redact(message)
        if self.log_stream:
            self.log_stream.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')}       [{self.step_name}] {message}\n")
            self.log_stream.flush()
        if self.verbose:
            print(f"{C_DIM}{message}{C_OFF}", file=sys.stderr, flush=True)

    def detail_text(self, text):
        """Copy TEXT (output of a command, a file) into the log, indented and
        redacted."""
        if self.log_stream and text:
            for line in self.redact_stream(text).split("\n"):
                if line:
                    self.log_stream.write(f"    | {line}\n")
            self.log_stream.flush()

    def print_indented(self, text):
        """TEXT on the terminal, indented and redacted."""
        for line in self.redact_stream(text).split("\n"):
            if line:
                print(f"    {line}", file=sys.stderr)

    def step(self, name):
        if self.step_name != "start":
            self.detail(f"step took {int(time.monotonic() - self.step_start)}s")
        self.step_name = name
        self.step_start = time.monotonic()
        self.emit("STEP", C_BOLD, f"== {name}")

    def on_error(self, exc):
        """An unexpected exception: what and where."""
        frames = traceback.extract_tb(exc.__traceback__)
        where = " < ".join(f"{frame.name}:{frame.lineno}" for frame in reversed(frames))
        self.err(f"unexpected error: {type(exc).__name__}: {exc}")
        self.err(f"where: {where} (function:line, innermost first)")
        if self.log_stream:
            self.detail_text("".join(traceback.format_exception(type(exc), exc, exc.__traceback__)))

    def finish(self, rc):
        """End of the run: result line, temporary files."""
        sys.settrace(None)
        if self.log_path:
            self.detail(f"step took {int(time.monotonic() - self.step_start)}s")
            total = int(time.monotonic() - self.start_time)
            if rc == 0:
                self.emit("DONE", C_GREEN, f"{self.command} finished in {total}s")
            else:
                if rc in (130, 143):
                    self.emit("FAIL", C_RED, f"{self.command} interrupted in step '{self.step_name}'")
                else:
                    self.emit("FAIL", C_RED, f"{self.command} failed in step '{self.step_name}' "
                                             f"(exit {rc}) after {total}s")
                if self.resume_hint:
                    self.hint(f"resume with: {self.resume_hint}")
                print(f"  log:     {self.log_path}\n  support: {self.me} report", file=sys.stderr)
        if self.tmp and os.path.isdir(self.tmp):
            shutil.rmtree(self.tmp, ignore_errors=True)

    # -- Configuration -------------------------------------------------------

    def load_config(self):
        path = (self.config_path or os.environ.get("OPENTAXII_CTL_CONFIG")
                or os.path.join(self.script_dir, "opentaxii-ctl.conf"))
        if not os.path.isfile(path):
            self.die(f"configuration file not found: {path}",
                     f"copy opentaxii-ctl.conf.example to {self.script_dir}/opentaxii-ctl.conf "
                     "and edit it, or pass -c FILE")
        path = self.config_path = os.path.realpath(path)
        with open(path, "rb") as stream:
            raw = stream.read()
        if b"\r" in raw:
            self.die(f"{path} has Windows line endings: passwords would end with a hidden carriage return",
                     f"fix with: sed -i 's/\\r$//' {path}")
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError as error:
            self.die(f"{path} is not UTF-8 text ({error})")
        values = dict(CONFIG_DEFAULTS)
        try:
            names = parse_config(text, values)
        except ConfigError as error:
            self.die(f"cannot read {path}: {error}",
                     "shell syntax: KEY=value; quote values that hold spaces or $ ` \" \\ "
                     "with single quotes: LOCAL_PASSWORD='p@ss $word'")
        # Settings in the file that the script does not know: typos.
        for name in names:
            if name not in CONFIG_DEFAULTS:
                self.warn(f"unknown setting {name} in {path} (typo?)")
        c = self.cfg = Config(values)

        # Derived values.
        version = c.OPENTAXII_VERSION
        c.OPENTAXII_PACKAGE = c.OPENTAXII_PACKAGE or (
            f"https://github.com/MISP/OpenTAXII/releases/download/{version}/"
            f"misp_opentaxii-{version}-py3-none-any.whl")
        package = c.OPENTAXII_PACKAGE
        if "://" not in package and not package.startswith("/") and package.endswith(".whl"):
            c.OPENTAXII_PACKAGE = os.path.join(self.script_dir, package)
        c.VENV = f"{c.INSTALL_DIR}/venv"
        c.CLIENT_VENV = c.CLIENT_VENV or f"{c.INSTALL_DIR}/client"
        self.client_mode = "curl" if self.force_curl else c.TAXII_CLIENT
        c.SERVER_YML = f"{c.CONF_DIR}/opentaxii.yml"
        c.UNIT_FILE = f"/etc/systemd/system/{c.SERVICE_NAME}.service"
        c.TLS_CERT = c.TLS_CERT or f"{c.CONF_DIR}/tls/cert.pem"
        c.TLS_KEY = c.TLS_KEY or f"{c.CONF_DIR}/tls/key.pem"
        c.AUTH_DB_URL = c.AUTH_DB_URL or f"sqlite:///{c.DATA_DIR}/auth.db"
        c.DATA_DB_URL = c.DATA_DB_URL or f"sqlite:///{c.DATA_DIR}/data.db"
        if not c.LOCAL_URL:
            scheme = "https" if is_yes(c.TLS) else "http"
            host = c.LISTEN_ADDRESS
            if host in ("0.0.0.0", "*", ""):
                host = "127.0.0.1"
            elif host in ("::", "[::]"):
                host = "[::1]"
            elif ":" in host:
                host = f"[{host}]"
            c.LOCAL_URL = f"{scheme}://{host}:{c.LISTEN_PORT}"
        c.LOCAL_URL = c.LOCAL_URL.removesuffix("/")
        if c.REMOTE_URL and not c.REMOTE_URL.endswith("/"):
            c.REMOTE_URL += "/"

        # Validation: collect every problem, then stop once.
        problems = []
        for key in YES_NO_KEYS:
            value = getattr(c, key)
            if value.lower() not in ("yes", "y", "true", "1", "on", "no", "n", "false", "0", "off"):
                problems.append(f"{key} must be yes or no, not '{value}'")
        for key in NUMBER_KEYS:
            if not POSITIVE.fullmatch(getattr(c, key)):
                problems.append(f"{key} must be a positive number, not '{getattr(c, key)}'")
        if c.PAGE_LIMIT and not POSITIVE.fullmatch(c.PAGE_LIMIT):
            problems.append(f"PAGE_LIMIT must be empty or a positive number, not '{c.PAGE_LIMIT}'")
        for key in ("LOCAL_ROOT_ID", "LOCAL_COLLECTION_ID"):
            value = getattr(c, key)
            if value and not is_uuid(value):
                problems.append(f"{key} must be a UUID like 0b2f4c7e-8d1a-4e59-9c3b-5f6a7d8e9f01, not '{value}'")
        if re.search(r"[\s/?#]", c.REMOTE_COLLECTION_ID):
            problems.append(f"REMOTE_COLLECTION_ID must be a bare collection ID, not '{c.REMOTE_COLLECTION_ID}'")
        for key in PATH_KEYS:
            if not SAFE_PATH.fullmatch(getattr(c, key)):
                problems.append(f"{key} must be an absolute path without spaces, not '{getattr(c, key)}'")
        for key in ("SERVICE_NAME", "SERVICE_USER"):
            if not re.fullmatch(r"[a-z_][a-z0-9_-]*", getattr(c, key)):
                problems.append(f"{key} must be lowercase letters, digits, - or _, not '{getattr(c, key)}'")
        if c.TAXII_CLIENT not in ("cabby", "curl"):
            problems.append(f"TAXII_CLIENT must be cabby or curl, not '{c.TAXII_CLIENT}'")
        if not SAFE_PATH.fullmatch(c.CLIENT_VENV):
            problems.append(f"CLIENT_VENV must be an absolute path without spaces, not '{c.CLIENT_VENV}'")
        if c.REMOTE_AUTH not in ("bearer", "basic", "none"):
            problems.append(f"REMOTE_AUTH must be bearer, basic or none, not '{c.REMOTE_AUTH}'")
        if c.REMOTE_URL and not re.match(r"https?://", c.REMOTE_URL):
            problems.append(f"REMOTE_URL must start with https:// or http://, not '{c.REMOTE_URL}'")
        if c.REMOTE_CA and not os.access(c.REMOTE_CA, os.R_OK):
            problems.append(f"REMOTE_CA file not readable: {c.REMOTE_CA}")
        if problems:
            for problem in problems:
                self.err(f"config: {problem}")
            self.die(f"fix {path} and run again")

        self.secrets = [getattr(c, key) for key in SECRET_KEYS if getattr(c, key)]

    def config_lines(self):
        c = self.cfg
        lines = [f"{'config file':<30} {self.config_path}"]
        for key in CONFIG_DEFAULTS:
            value = getattr(c, key)
            if key in SECRET_KEYS:
                value = describe_secret(value)
            elif key.endswith("_DB_URL"):
                value = re.sub(r"(://[^/:@]+:)[^@/]+@", r"\1***@", value, count=1)
            lines.append(f"{key:<30} {value}")
        for label, value in (("(derived) VENV", c.VENV), ("(derived) SERVER_YML", c.SERVER_YML),
                             ("(derived) UNIT_FILE", c.UNIT_FILE),
                             ("(this run) TAXII requests", self.client_mode)):
            lines.append(f"{label:<30} {value}")
        return lines

    def side_config_problem(self, side):
        """What stops a side (local or remote) from being used; "" if nothing."""
        c = self.cfg
        if side == "local":
            if not c.LOCAL_PASSWORD or c.LOCAL_PASSWORD == "change-me":
                return f"LOCAL_PASSWORD is not set in {self.config_path}"
        elif side == "remote":
            if not c.REMOTE_URL:
                return f"REMOTE_URL is not set in {self.config_path}"
            if "example." in c.REMOTE_URL:
                return f"REMOTE_URL still has the example value in {self.config_path}"
            if not c.REMOTE_COLLECTION_ID and not c.REMOTE_COLLECTION_TITLE:
                return f"set REMOTE_COLLECTION_ID (or REMOTE_COLLECTION_TITLE) in {self.config_path}"
            if c.REMOTE_AUTH == "bearer" and (not c.REMOTE_TOKEN or c.REMOTE_TOKEN == "change-me"):
                return f"REMOTE_AUTH=bearer but REMOTE_TOKEN is not set in {self.config_path}"
            if c.REMOTE_AUTH == "basic" and (not c.REMOTE_USER or not c.REMOTE_PASSWORD):
                return f"REMOTE_AUTH=basic but REMOTE_USER or REMOTE_PASSWORD is not set in {self.config_path}"
        return ""

    def need_side(self, side):
        problem = self.side_config_problem(side)
        if problem:
            self.die(problem)

    # -- Running things ------------------------------------------------------

    def init_run(self):
        c = self.cfg
        self.tmp = tempfile.mkdtemp(prefix="opentaxii-ctl.")
        try:
            os.makedirs(c.LOG_DIR, exist_ok=True)
            writable = os.access(c.LOG_DIR, os.W_OK)
        except OSError:
            writable = False
        if not writable:
            state_home = os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state")
            c.LOG_DIR = f"{state_home}/opentaxii-ctl"
            try:
                os.makedirs(c.LOG_DIR, exist_ok=True)
            except OSError:
                c.LOG_DIR = f"{tempfile.gettempdir()}/opentaxii-ctl-{os.geteuid()}"
                os.makedirs(c.LOG_DIR, exist_ok=True)
        os.chmod(c.LOG_DIR, 0o700)
        self.log_path = f"{c.LOG_DIR}/{stamp_now()}-{self.command}.log"
        descriptor = os.open(self.log_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        os.chmod(self.log_path, 0o600)
        self.log_stream = os.fdopen(descriptor, "a")
        latest = f"{c.LOG_DIR}/latest.log"
        link = f"{latest}.{os.getpid()}"
        os.symlink(os.path.basename(self.log_path), link)
        os.replace(link, latest)
        # Keep the newest LOG_KEEP run logs (and their traces).
        for old in self.run_logs()[int(c.LOG_KEEP):]:
            for path in (old, old.removesuffix(".log") + ".trace"):
                if os.path.lexists(path):
                    os.remove(path)

        release = os_release()
        system = release.get("PRETTY_NAME") or " ".join(os.uname()[i] for i in (0, 2))
        self.log_stream.write(
            f"# opentaxii-ctl {CTL_VERSION}, {file_sha256(self.script_path)[:16]}\n"
            f"# command: {self.redact(shlex.join([self.prog] + sys.argv[1:]))}\n"
            f"# user: {pwd.getpwuid(os.geteuid()).pw_name}, host: {socket.gethostname()}, pwd: {os.getcwd()}\n"
            f"# system: {system}, python {sys.version.split()[0]}\n"
        )
        for line in self.config_lines():
            self.log_stream.write(f"# {line}\n")
        self.log_stream.flush()

        if self.debug:
            trace = self.log_path.removesuffix(".log") + ".trace"
            self.info(f"debug trace: {trace}")
            self.start_trace(trace)
        self.write_curl_configs()
        self.write_client_config()

    def run_logs(self):
        """Run logs in LOG_DIR, newest first."""
        try:
            names = os.listdir(self.cfg.LOG_DIR)
        except OSError:
            return []
        paths = [os.path.join(self.cfg.LOG_DIR, name) for name in names
                 if name.endswith(".log") and "-" in name and not os.path.islink(os.path.join(self.cfg.LOG_DIR, name))]
        return sorted(paths, key=lambda path: os.path.getmtime(path), reverse=True)

    def start_trace(self, path):
        """-d: every call of a function of this script, with its arguments,
        goes to PATH."""
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        os.chmod(path, 0o600)
        stream = os.fdopen(descriptor, "a", buffering=1)
        short = reprlib.Repr()
        short.maxstring = short.maxother = 120
        filename = __file__

        def tracer(frame, event, arg):
            code = frame.f_code
            if event == "call" and code.co_filename == filename:
                names = code.co_varnames[:code.co_argcount + code.co_kwonlyargcount]
                args = ", ".join(f"{name}={short.repr(frame.f_locals.get(name))}"
                                 for name in names if name != "self")
                stream.write(f"+ {time.time():.6f} {frame.f_lineno} {code.co_name}({args})\n")
            return None

        sys.settrace(tracer)

    def lock(self):
        """One install or removal at a time."""
        if self.lock_stream:
            return
        path = "/run/lock/opentaxii-ctl.lock" if os.path.isdir("/run/lock") else "/tmp/opentaxii-ctl.lock"
        stream = open(path, "w")
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self.die(f"another opentaxii-ctl run holds {path}",
                     "wait for it, or check: ps aux | grep opentaxii-ctl")
        self.lock_stream = stream

    def confirm(self, message, word):
        """Ask the user to type WORD (skipped with --yes)."""
        if self.assume_yes:
            return
        if not sys.stdin.isatty():
            self.die("confirmation needed but there is no terminal", "rerun with --yes")
        print(f"{message}\nType {word} to continue: ", end="", file=sys.stderr, flush=True)
        try:
            answer = input()
        except EOFError:
            answer = ""
        if answer != word:
            self.die("cancelled")

    def try_run(self, *cmd):
        """Run an external command, output to the log (and the terminal with
        -v). Returns its exit code; its output is in self.run_out."""
        self.detail("$ " + shlex.join(cmd))
        lines = []
        try:
            proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                    stderr=subprocess.STDOUT, text=True, errors="replace")
        except OSError as error:
            lines.append(f"{cmd[0]}: {error.strerror}\n")
            rc = 127
        else:
            with proc:
                for line in proc.stdout:
                    lines.append(line)
                    if self.verbose:
                        sys.stderr.write(line)
                        sys.stderr.flush()
            rc = proc.returncode if proc.returncode >= 0 else 128 - proc.returncode
        self.run_out = "".join(lines)
        self.detail_text(self.run_out)
        self.detail(f"exit code {rc}")
        return rc

    def run(self, description, *cmd):
        """Like try_run, but stop with the end of the command output when it
        fails."""
        self.info(description)
        rc = self.try_run(*cmd)
        if rc:
            caller = sys._getframe(1)
            self.err(f"{description}: {cmd[0]} exited with code {rc} "
                     f"({caller.f_code.co_name}:{caller.f_lineno}); end of its output:")
            self.print_indented(last_lines(self.run_out, 25))
            raise SystemExit(1)

    def safe_rm(self, path):
        """rm -rf, refusing paths that cannot be ours."""
        target = path.removesuffix("/")
        if (target in ("", "/", "/etc", "/var", "/var/lib", "/var/log", "/opt", "/usr", "/root", "/home",
                       "/bin", "/sbin", "/boot", "/srv", "/tmp")
                or target.startswith("/usr/") or target.startswith("/lib")):
            self.die(f"refusing to delete '{path}': check the paths in {self.config_path}")
        if not re.fullmatch(r"/.*/.*", target):
            self.die(f"refusing to delete '{path}': not deep enough")
        if os.path.exists(target):
            if os.path.isdir(target) and not os.path.islink(target):
                shutil.rmtree(target)
            else:
                os.remove(target)
            self.ok(f"deleted {target}")

    def install_file(self, content, target, owner, group, mode):
        """Install CONTENT as TARGET when different, back up the previous
        version, log the diff."""
        old = None
        if os.path.isfile(target):
            with open(target) as stream:
                old = stream.read()
        if old == content:
            self.ok(f"{target} unchanged")
        else:
            if old is not None:
                backup = f"{target}.bak-{stamp_now()}"
                shutil.copy2(target, backup)
                diff = difflib.unified_diff(old.splitlines(keepends=True), content.splitlines(keepends=True),
                                            backup, target)
                self.detail(f"changes in {target}:")
                self.detail_text("".join(diff))
                self.ok(f"{target} updated (previous version: {backup})")
            else:
                self.ok(f"{target} created")
            new = f"{target}.tmp"
            descriptor = os.open(new, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(descriptor, "w") as stream:
                stream.write(content)
            shutil.chown(new, owner, group)
            os.chmod(new, mode)
            os.replace(new, target)
        shutil.chown(target, owner, group)
        os.chmod(target, mode)

    def show_journal(self, lines=40):
        name = self.cfg.SERVICE_NAME
        journal = output_of("journalctl", "-u", name, "-n", str(lines), "--no-pager", "-o", "short-iso",
                            stderr=True)
        self.detail(f"last {lines} lines of the {name} journal:")
        self.detail_text(journal)
        self.warn(f"last {lines} lines of the {name} journal:")
        self.print_indented(journal)

    def server_py(self, *args):
        """Run the "_server" helper; its output goes to self.server_out.
        Returns False after printing why it failed."""
        c = self.cfg
        python = f"{c.VENV}/bin/python"
        if not os.access(python, os.X_OK):
            self.err(f"OpenTAXII is not installed: {python} missing")
            self.hint(f"run: {self.me} install")
            return False
        if os.geteuid() != 0:
            self.err("server-side checks need root")
            return False
        self.detail(f"server helper: {' '.join(args)}")
        # The service user may not be able to read this script: its source
        # goes through standard input. The password goes through the
        # environment, not the command line.
        env = dict(os.environ, OPENTAXII_CONFIG=c.SERVER_YML, OTCTL_PASSWORD=c.LOCAL_PASSWORD)
        with open(self.script_path, "rb") as source:
            proc = subprocess.run(
                ["runuser", "-u", c.SERVICE_USER, "--", python, "-I", "-", "_server", *args],
                stdin=source, stdout=subprocess.PIPE, stderr=subprocess.PIPE, cwd="/", env=env,
                text=True, errors="replace")
        self.server_out = proc.stdout
        self.detail_text(proc.stdout)
        self.detail_text(proc.stderr)
        if proc.returncode != 0:
            self.err(f"server-side helper '{args[0]}' failed (exit {proc.returncode}); end of its output:")
            self.print_indented(last_lines(proc.stderr, 15))
            return False
        return True

    # -- HTTP with curl ------------------------------------------------------

    def write_private(self, name, text):
        """A file in the temporary directory, readable by its owner only."""
        path = f"{self.tmp}/{name}"
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(descriptor, "w") as stream:
            stream.write(text)
        return path

    def write_curl_configs(self):
        """One curl config per side keeps credentials out of the process list
        and the logs."""
        c = self.cfg
        anonymous = f"cacert = {curl_quote(c.TLS_CERT)}\n" if c.LOCAL_URL.startswith("https://") else ""
        local = anonymous + f"user = {curl_quote(c.LOCAL_USER + ':' + c.LOCAL_PASSWORD)}\n"
        remote = ""
        if c.REMOTE_AUTH == "bearer":
            remote += f"header = {curl_quote('Authorization: Bearer ' + c.REMOTE_TOKEN)}\n"
        elif c.REMOTE_AUTH == "basic":
            remote += f"user = {curl_quote(c.REMOTE_USER + ':' + c.REMOTE_PASSWORD)}\n"
        if c.REMOTE_CA:
            remote += f"cacert = {curl_quote(c.REMOTE_CA)}\n"
        if is_yes(c.REMOTE_INSECURE):
            remote += "insecure\n"
        self.write_private("local-anon.curlrc", anonymous)
        self.write_private("local.curlrc", local)
        self.write_private("remote.curlrc", remote)

    def http(self, side, method, url, body=None, query=()):
        """One request with curl. SIDE: local, local-anon (no credentials) or
        remote. BODY: bytes to send. QUERY: NAME=VALUE parameters of a GET.
        The answer goes to self.last and self.body. Never fails: callers look
        at self.last.code."""
        c = self.cfg
        tmp = self.tmp
        args = ["curl", "--silent", "--show-error", "--config", f"{tmp}/{side}.curlrc",
                "--output", f"{tmp}/body",
                "--write-out", "%{http_code} %{time_total} %{size_upload} %{size_download}",
                "--connect-timeout", "20", "--max-time", c.HTTP_TIMEOUT, "--header", f"Accept: {TAXII_MT}"]
        if method == "GET":
            args.append("--get")
            for item in query:
                args += ["--data-urlencode", item]
        else:
            args += ["--request", method]
        if body is not None:
            with open(f"{tmp}/request.json", "wb") as stream:
                stream.write(body)
            args += ["--header", f"Content-Type: {TAXII_MT}", "--data-binary", f"@{tmp}/request.json"]
        args += ["--dump-header", f"{tmp}/headers", url]
        for name in ("body", "headers"):
            open(f"{tmp}/{name}", "wb").close()
        try:
            proc = subprocess.run(args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, text=True, errors="replace")
            rc, meta, error = proc.returncode, proc.stdout, proc.stderr
        except OSError as exc:
            rc, meta, error = 127, "", f"curl: {exc.strerror}"
        last = self.last = HttpResult()
        last.code, last.time, last.up, last.down = (meta.split() + ["", "", "", ""])[:4]
        last.err = error.splitlines()[0] if error.strip() else ""
        if rc != 0:
            last.code = "000"
            last.err = f"{last.err or f'curl exit code {rc}'} (curl exit {rc})"
        last.code = last.code or "000"
        with open(f"{tmp}/body", "rb") as stream:
            self.body = stream.read()
        with open(f"{tmp}/headers", "rb") as stream:
            last.headers = stream.read().decode("latin-1")
        last.ctype = last.header("Content-Type")
        shown = f" [{' '.join(query)}]" if query else ""
        self.detail(f"curl: {method} {url}{shown} -> HTTP {last.code} in {last.time or '?'}s "
                    f"(sent {human_size(last.up)}, received {human_size(last.down)})"
                    + (f", curl: {last.err}" if last.err else ""))
        if self.debug:
            self.detail("response headers:")
            self.detail_text(last.headers)
            self.detail("response body (first 2000 bytes):")
            self.detail_text(self.body[:2000])

    def side_label(self, side):
        if side.startswith("local"):
            return f"local OpenTAXII ({self.cfg.LOCAL_URL})"
        return f"remote TAXII server ({self.cfg.REMOTE_URL.split('/taxii')[0]})"

    def http_hint(self, side):
        """A likely cause for the last HTTP failure, or ""."""
        c, me = self.cfg, self.me
        side = side.removesuffix("-anon")
        code, error = self.last.code, self.last.err
        if code == "000":
            if "resolve host" in error:
                return "the host name does not resolve from this machine: check the URL and DNS (/etc/resolv.conf)"
            if any(text in error for text in ("onnection refused", "onnect to server", "ailed to connect")):
                if side == "local":
                    return f"nothing listens on {c.LOCAL_URL}: see '{me} status' and '{me} logs'"
                return "the remote port is closed or filtered"
            if any(text in error for text in ("wrong version number", "packet length too long",
                                              "record layer failure")):
                return ("the server answers plain HTTP to an HTTPS request: use http://, or for the local "
                        f"server check TLS in {self.config_path} and run '{me} install'")
            if "mpty reply" in error or "reset by peer" in error:
                return ("the server expects HTTPS: use https://, or for the local server check TLS in "
                        f"{self.config_path} and run '{me} install'")
            if any(text in error for text in ("certificate", "SSL", "subject name", "issuer")):
                if side == "local":
                    return (f"TLS check failed: {c.TLS_CERT} must be the server certificate and cover the "
                            f"host in {c.LOCAL_URL}")
                return ("TLS check failed: set REMOTE_CA to the CA certificate of the remote server "
                        "(REMOTE_INSECURE=yes skips the check, for tests only)")
            if "imed out" in error or "imeout" in error:
                return ("no answer in time: the server needs too long for this page (ask for smaller pages "
                        "with --limit, or raise HTTP_TIMEOUT), or a firewall or proxy in between")
            if "roxy" in error:
                return "proxy problem: check the https_proxy and no_proxy environment variables"
            return ""
        if code == "400":
            return "the server rejected the request: one invalid STIX object rejects the whole page on OpenTAXII"
        if code == "401":
            if side == "local":
                return (f"wrong LOCAL_USER or LOCAL_PASSWORD: '{me} check local' compares the password with the "
                        f"server database, '{me} setup' stores the config password")
            if c.REMOTE_AUTH == "bearer":
                return "the remote server refused REMOTE_TOKEN (OpenCTI: profile > API access shows the token)"
            if c.REMOTE_AUTH == "basic":
                return ("the remote server refused REMOTE_USER/REMOTE_PASSWORD (OpenCTI only accepts basic "
                        "auth when enabled, and prefers REMOTE_AUTH=bearer)")
            return "the remote server wants credentials: set REMOTE_AUTH"
        if code == "403":
            return "authenticated, but this account may not use this collection or API root"
        if code == "404":
            return f"not found: check the API root URL and the collection ID for the {side} side"
        if code == "406":
            return (f"the server refused 'Accept: {TAXII_MT}': not a TAXII 2.1 endpoint, or a proxy "
                    "changes the headers")
        if code == "413":
            return ("request too big: lower PUSH_BATCH or PAGE_LIMIT (--limit), or raise MAX_CONTENT_LENGTH "
                    "and the proxy body size limit")
        if code == "415":
            return f"the server refused 'Content-Type: {TAXII_MT}'"
        if code == "422":
            return "the server could not process the objects: see the message above"
        if code in ("502", "503", "504"):
            if side == "local":
                return (f"a proxy in front of the local server gave up waiting (HTTP {code}): '{me} logs' shows "
                        "whether gunicorn hit TIMEOUT; smaller pages (--limit, --batch for push) help")
            return (f"a proxy in front of the remote TAXII server gave up waiting for it (HTTP {code}): ask for "
                    "smaller pages with --limit (--batch for push), or retry later")
        if len(code) == 3 and code.startswith("5"):
            if side == "local":
                return f"server error: '{me} logs' shows the Python traceback"
            return "remote server error: retry later, or ask for smaller pages with --limit"
        return ""

    def http_problem(self, side, what):
        """One line describing the last failed request."""
        if self.last.code == "000":
            return f"{what}: no answer from the {self.side_label(side)}: {self.last.err}"
        return f"{what}: {self.side_label(side)} answered HTTP {self.last.code}: {error_message(self.body)}"

    def http_fail(self, side, what):
        """Print the last failed request and a hint."""
        self.err(self.http_problem(side, what))
        text = self.http_hint(side)
        if text:
            self.hint(text)

    # -- TAXII client (misp-cabby), with curl to explain its failures --------

    def write_client_config(self):
        """Configuration of the "_client" helper."""
        c = self.cfg
        local_ca = c.TLS_CERT if c.LOCAL_URL.startswith("https://") else None
        remote = {"discovery": c.REMOTE_URL, "ca": c.REMOTE_CA or None, "insecure": is_yes(c.REMOTE_INSECURE)}
        if c.REMOTE_AUTH == "bearer":
            remote["headers"] = {"Authorization": "Bearer " + c.REMOTE_TOKEN}
        elif c.REMOTE_AUTH == "basic":
            remote["username"] = c.REMOTE_USER
            remote["password"] = c.REMOTE_PASSWORD
        config = {
            "timeout": int(c.HTTP_TIMEOUT),
            "error_file": f"{self.tmp}/client-error.json",
            "sides": {
                "local": {"discovery": c.LOCAL_URL + "/taxii2/", "username": c.LOCAL_USER,
                          "password": c.LOCAL_PASSWORD, "ca": local_ca},
                "local-anon": {"discovery": c.LOCAL_URL + "/taxii2/", "ca": local_ca},
                "remote": remote,
            },
        }
        self.write_private("client.json", json.dumps(config))

    def client_cmd(self, *args):
        return [f"{self.cfg.CLIENT_VENV}/bin/python", "-I", self.script_path, "_client",
                f"{self.tmp}/client.json", *args]

    def client_installed(self):
        python = f"{self.cfg.CLIENT_VENV}/bin/python"
        return os.access(python, os.X_OK) and succeeds(python, "-c", "import cabby.client21")

    def client_version(self):
        return output_of(f"{self.cfg.CLIENT_VENV}/bin/python", "-c",
                         "from importlib.metadata import version; print(version('misp-cabby'))") or "?"

    def need_client(self):
        """The TAXII client is installed, or stop with what to do."""
        if self.client_ok:
            return
        if self.client_installed():
            self.client_ok = self.client_version()
            self.detail(f"TAXII client: misp-cabby {self.client_ok} in {self.cfg.CLIENT_VENV}")
            return
        self.die(f"the TAXII client (misp-cabby) is not installed in {self.cfg.CLIENT_VENV}",
                 f"install it with: {self.me} install-client (install does it too)",
                 f"or use curl: add --curl to the command, or set TAXII_CLIENT=curl in {self.config_path}")

    def use_client(self, side, quiet=False):
        """The TAXII client handles requests to SIDE."""
        side = side.removesuffix("-anon")
        if self.client_mode != "cabby":
            return False
        url = self.cfg.LOCAL_URL if side == "local" else self.cfg.REMOTE_URL
        if not url.startswith("https://"):
            if not quiet and side not in self.client_http_warned:
                self.warn(f"misp-cabby only speaks HTTPS: curl handles the {side} side ({url})")
                self.client_http_warned.add(side)
            return False
        self.need_client()
        return True

    def transport(self, side):
        if self.use_client(side, quiet=True):
            return f"TAXII client misp-cabby {self.client_ok}"
        return "curl"

    def resource_url(self, side, kind, collection_id=""):
        root = self.root_url.get(side.removesuffix("-anon"), "")
        if kind == "discovery":
            return f"{self.cfg.LOCAL_URL}/taxii2/"
        if kind == "apiroot":
            return root
        if kind == "collections":
            return f"{root}collections/"
        if kind == "collection":
            return f"{root}collections/{collection_id}/"
        return f"{root}collections/{collection_id}/objects/"

    def fetch(self, side, kind, collection_id=""):
        """One TAXII resource into self.body. KIND: discovery, apiroot,
        collections, collection, objects1 (first object). Returns False on
        failure; fetch_fail then explains it."""
        if self.use_client(side):
            self.fetch_via = "client"
            self.remove_client_error()
            root = self.root_url.get(side.removesuffix("-anon"), "")
            proc = subprocess.run(self.client_cmd("get", side, kind, root, collection_id),
                                  stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            self.body = proc.stdout
            self.client_err = proc.stderr.decode("utf-8", "replace")
            self.detail_text(self.client_err)
            return proc.returncode == 0
        self.fetch_via = "curl"
        self.http(side, "GET", self.resource_url(side, kind, collection_id),
                  query=["limit=1"] if kind == "objects1" else ())
        return self.last.code == "200"

    def fetch_fail(self, side, what, as_fail=False):
        """Explain the last failed fetch. With as_fail, the first line counts
        as a failed check."""
        if self.fetch_via == "client":
            self.client_failure(side, what, as_fail)
        elif as_fail:
            self.fail(self.http_problem(side, what), self.http_hint(side))
        else:
            self.http_fail(side, what)

    def parsed(self, parser, *args):
        """PARSER(self.body, *ARGS), or None after saying why the answer
        cannot be read."""
        try:
            return parser(self.body, *args)
        except (TaxiiError, ValueError, TypeError, AttributeError) as error:
            self.err(str(error))
            return None

    def remove_client_error(self):
        self.client_err = ""
        path = f"{self.tmp}/client-error.json"
        if os.path.exists(path):
            os.remove(path)

    def client_hint(self, message):
        """A likely cause for a TAXII client error, or ""."""
        if "Expected a TAXII 2.1 JSON response" in message:
            return (f"the answer is not '{TAXII_MT}' (the server sent Content-Type: {self.last.ctype or 'none'}): "
                    "not a TAXII 2.1 endpoint, or a login page or proxy in between")
        if "Expected HTTP 202" in message or "Expected HTTP 200" in message:
            return "the server answered with another success code than TAXII 2.1 requires; --curl accepts any 2xx"
        if "absolute HTTPS endpoint" in message:
            return "misp-cabby only accepts https:// URLs without user, query or fragment"
        if "another origin" in message:
            return "the API root is on another host or port than the discovery URL"
        if any(text in message for text in ("no continuation", "did not advance", "pagination metadata")):
            return "the server breaks the TAXII 2.1 paging rules; --curl stops at that page instead of failing"
        if "added_after" in message or "isoformat" in message:
            return "--added-after needs a timestamp such as 2026-01-31T00:00:00Z"
        return ""

    def client_failure(self, side, what, as_fail=False):
        """What the TAXII client reported, then the same request through curl
        for the transport details, then hints."""
        report = self.fail if as_fail else self.err
        try:
            with open(f"{self.tmp}/client-error.json") as stream:
                record = json.load(stream)
        except (OSError, ValueError):
            record = None
        if not isinstance(record, dict):
            report(f"{what}: the TAXII client stopped unexpectedly")
            self.print_indented(last_lines(self.client_err, 15))
            return

        def field(key):
            value = record.get(key)
            return clean(value) if value not in (None, "") else "-"

        side = field("side")
        what = what or field("op")
        status, method = field("status"), field("method")
        report(f"{what}: TAXII client: {field('exception')}: {field('message')}")
        if status != "-":
            self.info(f"  the server answered HTTP {status} (Content-Type: {field('content_type')}): "
                      f"{field('server_message')}")
        url = field("url")
        if status != "-":
            # The server answered: its status says what went wrong, and curl
            # would only wait for the same answer again. The hints read it.
            self.last = HttpResult()
            self.last.code = status
            self.last.ctype = field("content_type").removeprefix("-")
            url = "-"
        elif field("exception") == "ReadTimeout":
            # No answer in time: curl would wait just as long for nothing.
            self.last = HttpResult()
            self.last.err = f"read timed out after {self.cfg.HTTP_TIMEOUT}s"
            self.info(f"  no answer within {self.cfg.HTTP_TIMEOUT}s (HTTP_TIMEOUT): "
                      "not repeating the request with curl")
            url = "-"
        elif method != "GET":
            # Do not send objects twice: a GET of the collection shows the same
            # connection, TLS, credential and permission problems.
            url = field("collection_url")
            self.info(f"  curl: checking with a GET of the collection instead of repeating the {method}")
        if url != "-":
            self.http(side, "GET", url)
            if self.last.code == "000":
                self.info(f"  curl: no answer: {self.last.err}")
            else:
                self.info(f"  curl: HTTP {self.last.code} in {secs(self.last.time)}, Content-Type: "
                          f"{self.last.ctype or 'none'}: {error_message(self.body)}")
        first = self.client_hint(field("message"))
        second = self.http_hint(side)
        if first:
            self.hint(first)
        if second and second != first:
            self.hint(second)

    def client_transfer(self, prefix, args, out_fd=None):
        """Run "_client transfer ARGS", turn its events into log lines, stop
        with the curl diagnosis on failure. PREFIX: the command that resumes."""
        self.remove_client_error()
        ended = failed = False
        error_path = f"{self.tmp}/client.err"
        with open(error_path, "wb") as errors:
            proc = subprocess.Popen(self.client_cmd("transfer", *args), stdin=subprocess.DEVNULL,
                                    stdout=subprocess.PIPE, stderr=errors, text=True, errors="replace",
                                    pass_fds=() if out_fd is None else (out_fd,))
            try:
                for line in proc.stdout:
                    try:
                        event = json.loads(line)
                    except ValueError:
                        self.detail(f"client: {line.strip()}")
                        continue
                    kind, fields = event[0], event[1:] + [""] * 7
                    first, second = fields[0], fields[1]
                    if kind == "INFO":
                        self.info(first)
                    elif kind == "OK":
                        self.ok(first)
                    elif kind == "WARN":
                        self.warn(first)
                    elif kind == "DETAIL":
                        self.detail(first)
                    elif kind == "RESUME":
                        self.resume_hint = f"{prefix} {first}" if first else ""
                    elif kind == "CONTINUE":
                        self.info(f"continue with: {prefix} {first}")
                    elif kind == "TOTALS":
                        t = self.totals
                        (t.pages, t.read, t.ok, t.failed, t.pending, t.skipped,
                         t.present) = (int(value or 0) for value in fields[:7])
                    elif kind == "WATERMARK":
                        self.pull_complete = True
                        self.wm_stamps = [] if first == "-" else [first]
                        self.wm_date = "" if second == "-" else second
                    elif kind == "REJECTS":
                        self.rejects = first
                    elif kind == "ERROR":
                        failed = True
                    elif kind == "END":
                        ended = True
                    else:
                        self.detail(f"client: {kind} {first}")
            except BaseException:
                proc.kill()
                raise
            finally:
                proc.wait()
        with open(error_path, "rb") as stream:
            self.client_err = stream.read().decode("utf-8", "replace")
        self.detail_text(self.client_err)
        if failed:
            self.client_failure("", "")
            raise SystemExit(1)
        if not ended:
            self.err("the TAXII client stopped unexpectedly; end of its output:")
            self.print_indented(last_lines(self.client_err, 20))
            raise SystemExit(1)

    # -- API roots and collections -------------------------------------------

    def resolve_root(self, side):
        """Set self.root_url[SIDE]. Returns False after printing why not."""
        c = self.cfg
        if self.root_url.get(side):
            return True
        if side == "remote":
            self.root_url["remote"] = c.REMOTE_URL
            return True
        if c.LOCAL_ROOT_ID:
            self.root_url["local"] = f"{c.LOCAL_URL}/taxii2/{c.LOCAL_ROOT_ID}/"
            return True
        if not self.fetch("local-anon", "discovery"):
            self.fetch_fail("local-anon", "discovery")
            return False
        discovery = self.parsed(parse_discovery)
        if discovery is None:
            self.err("cannot read the discovery answer")
            return False
        if discovery[0] == "-":
            self.err("the local server has no default API root")
            self.hint(f"set LOCAL_ROOT_ID in {self.config_path}, or run: {self.me} setup")
            return False
        self.root_url["local"] = c.LOCAL_URL + discovery[0]
        self.detail(f"local API root (discovery default): {self.root_url['local']}")
        return True

    def resolve_collection(self, side):
        """Set self.collection_id[SIDE] and self.collection_url[SIDE]."""
        c = self.cfg
        if self.collection_url.get(side):
            return True
        if not self.resolve_root(side):
            return False
        if side == "local":
            collection_id, title, var = c.LOCAL_COLLECTION_ID, c.LOCAL_COLLECTION_TITLE, "LOCAL"
        else:
            collection_id, title, var = c.REMOTE_COLLECTION_ID, c.REMOTE_COLLECTION_TITLE, "REMOTE"
        if not collection_id:
            if not title:
                self.err(f"no {side} collection configured")
                self.hint(f"set {var}_COLLECTION_ID (or {var}_COLLECTION_TITLE) in {self.config_path}")
                return False
            if not self.fetch(side, "collections"):
                self.fetch_fail(side, f"list {side} collections")
                return False
            ids = self.parsed(find_collection, title)
            if ids is None:
                return False
            if not ids:
                self.err(f"no {side} collection titled '{title}'")
                self.hint(f"'{self.me} collections {side}' lists them; set {var}_COLLECTION_ID or "
                          f"{var}_COLLECTION_TITLE")
                return False
            if len(ids) > 1:
                self.err(f"{len(ids)} {side} collections are titled '{title}'")
                self.hint(f"set {var}_COLLECTION_ID to the one to use")
                return False
            collection_id = ids[0]
            self.info(f"{side} collection '{title}' has ID {collection_id} "
                      f"(set {var}_COLLECTION_ID={collection_id} to skip this lookup)")
        self.collection_id[side] = collection_id
        self.collection_url[side] = f"{self.root_url[side]}collections/{collection_id}/"
        return True

    def collection_access(self, side, mode):
        """The account may read (MODE read) or write (MODE write) the SIDE
        collection."""
        collection_id = self.collection_id[side]
        if not self.fetch(side, "collection", collection_id):
            self.fetch_fail(side, f"{side} collection {collection_id}")
            return False
        line = self.parsed(parse_collection)
        if line is None:
            return False
        found_id, can_read, can_write, title = line
        self.info(f"{side} collection '{title}' ({found_id}): read {can_read}, write {can_write}")
        if mode == "read" and can_read != "yes":
            self.err(f"the {side} account may not read collection {found_id}")
            return False
        if mode == "write" and can_write != "yes":
            self.err(f"the {side} account may not write to collection {found_id}")
            if side == "local":
                self.hint(f"LOCAL_USER must be an admin: run '{self.me} setup'")
            return False
        return True

    # -- Checks --------------------------------------------------------------

    def check_local(self):
        c, me = self.cfg, self.me
        self.step("check local")
        problem = self.side_config_problem("local")
        if problem:
            self.fail(f"config: {problem}")

        if not os.path.isfile(c.UNIT_FILE):
            self.fail(f"service {c.SERVICE_NAME} is not installed ({c.UNIT_FILE} missing)", f"run: {me} install")
            return
        state = output_of("systemctl", "is-active", c.SERVICE_NAME)
        if state == "active":
            since = output_of("systemctl", "show", "-p", "ActiveEnterTimestamp", "--value", c.SERVICE_NAME)
            self.passed(f"service {c.SERVICE_NAME}: active since {since}")
        else:
            self.fail(f"service {c.SERVICE_NAME}: {state or 'unknown'}",
                      f"start it with '{me} start'; why it stopped: '{me} logs'")
            return

        listeners = output_of("ss", "-Hltn", f"sport = :{c.LISTEN_PORT}")
        if listeners:
            addresses = [line.split()[3] for line in listeners.splitlines() if len(line.split()) > 3]
            self.passed(f"listening on port {c.LISTEN_PORT}: {' '.join(addresses)}")
        else:
            self.fail(f"nothing listens on port {c.LISTEN_PORT}", f"'{me} logs' shows why gunicorn did not bind")

        self.http("local-anon", "GET", f"{c.LOCAL_URL}/management/health")
        if self.last.code == "200":
            self.passed(f"health {c.LOCAL_URL}/management/health: HTTP 200 in {secs(self.last.time)}")
        else:
            self.fail(self.http_problem("local-anon", "health"), self.http_hint("local-anon"))
            return

        self.info(f"TAXII requests through: {self.transport('local')}")
        discovery = self.parsed(parse_discovery) if self.fetch("local-anon", "discovery") else None
        if discovery is not None:
            default, roots = discovery
            self.passed(f"discovery: API roots {' '.join(roots) or 'none'}, "
                        f"default {'none' if default == '-' else default}")
            if c.LOCAL_ROOT_ID and not any(f"/taxii2/{c.LOCAL_ROOT_ID}/" in root for root in roots):
                self.fail(f"LOCAL_ROOT_ID {c.LOCAL_ROOT_ID} is not an API root of the server",
                          f"run '{me} setup' to create it")
            if not c.LOCAL_ROOT_ID and default == "-":
                self.fail("no default API root and no LOCAL_ROOT_ID", f"run '{me} setup'")
        elif not is_yes(c.PUBLIC_DISCOVERY):
            self.info("discovery needs credentials (PUBLIC_DISCOVERY=no)")
        else:
            self.fetch_fail("local-anon", "discovery", as_fail=True)

        if os.geteuid() == 0 and self.server_py("auth-check", c.LOCAL_USER):
            accounts = password = ""
            for line in self.server_out.splitlines():
                if line.startswith("accounts "):
                    accounts = line[len("accounts "):]
                elif line.startswith("password "):
                    password = line[len("password "):]
            if password == "ok":
                self.passed(f"account {c.LOCAL_USER} exists, LOCAL_PASSWORD matches the server database")
            elif password == "wrong":
                self.fail(f"account {c.LOCAL_USER} exists, but LOCAL_PASSWORD does not match the server database "
                          f"({describe_secret(c.LOCAL_PASSWORD)})",
                          f"'{me} setup' stores LOCAL_PASSWORD on the server")
            else:
                self.fail(f"no account {c.LOCAL_USER} on the server (accounts: {accounts})", f"'{me} setup' creates it")
        elif os.geteuid() != 0:
            self.info("account check against the server database skipped (needs root)")
        else:
            self.fail("cannot check the account in the server database", "see the error above")
        if os.path.exists("/tmp/auth.db") or os.path.exists("/tmp/data.db"):
            self.warn("found /tmp/auth.db or /tmp/data.db: OpenTAXII's built-in defaults, written when an "
                      "opentaxii-* command ran without OPENTAXII_CONFIG. The service does not use them.")

        if not self.resolve_root("local"):
            self.fail("cannot find the local API root")
            return
        listing = self.parsed(parse_collections) if self.fetch("local", "collections") else None
        if listing is not None:
            self.passed(f"authenticated as {c.LOCAL_USER}: {len(listing)} collections in {self.root_url['local']}")
        else:
            self.fetch_fail("local", f"authenticated request as {c.LOCAL_USER}", as_fail=True)
            return

        if not c.LOCAL_COLLECTION_ID and not c.LOCAL_COLLECTION_TITLE:
            self.info("no LOCAL_COLLECTION_ID or LOCAL_COLLECTION_TITLE configured: collection checks skipped")
            return
        if not self.resolve_collection("local"):
            self.fail("local collection not found", f"'{me} setup' creates the configured collection")
            return
        self.check_collection("local")

    def check_remote(self):
        c = self.cfg
        self.step("check remote")
        problem = self.side_config_problem("remote")
        if problem:
            self.fail(f"config: {problem}")
            return
        host = urllib.parse.urlsplit(c.REMOTE_URL).hostname or ""
        if re.fullmatch(r"[0-9.]+", host) or ":" in host:
            self.info(f"DNS: {host} is an IP address")
        else:
            try:
                addresses = sorted({entry[4][0] for entry in socket.getaddrinfo(host, None)})
            except (OSError, UnicodeError):
                addresses = []
            if addresses:
                self.passed(f"DNS: {host} is {' '.join(addresses)}")
            else:
                self.fail(f"DNS: {host} does not resolve from this machine",
                          "check the name in REMOTE_URL and /etc/resolv.conf")
                return
        for var in ("https_proxy", "HTTPS_PROXY", "http_proxy", "no_proxy"):
            if os.environ.get(var):
                self.info(f"{var} is set: {self.redact(os.environ[var])}")

        self.info(f"TAXII requests through: {self.transport('remote')}")
        self.resolve_root("remote")
        apiroot = self.parsed(parse_apiroot) if self.fetch("remote", "apiroot") else None
        if apiroot is not None:
            self.passed(f"API root {c.REMOTE_URL}: '{apiroot[1]}', max_content_length {apiroot[0]}")
        else:
            self.fetch_fail("remote", f"API root {c.REMOTE_URL}", as_fail=True)
            if self.last.code in ("000", "401", "403"):
                return

        listing = self.parsed(parse_collections) if self.fetch("remote", "collections") else None
        if listing is not None:
            self.passed(f"collections: {len(listing)} visible to this account")
            self.detail_text("\n".join(" ".join(row) for row in listing))
        else:
            self.fetch_fail("remote", "list collections", as_fail=True)
            return

        if not self.resolve_collection("remote"):
            self.fail("remote collection not found")
            return
        self.check_collection("remote")

    def check_collection(self, side):
        """Collection information and a one-object read."""
        collection_id = self.collection_id[side]
        line = self.parsed(parse_collection) if self.fetch(side, "collection", collection_id) else None
        if line is not None:
            found_id, can_read, can_write, title = line
            if can_read == "yes":
                self.passed(f"{side} collection '{title}' ({found_id}): read {can_read}, write {can_write}")
            else:
                self.fail(f"{side} collection '{title}' ({found_id}): this account may not read it")
            if side == "local" and can_write != "yes":
                self.fail(f"{side} collection: this account may not write to it",
                          f"LOCAL_USER must be an admin: run '{self.me} setup'")
        else:
            self.fetch_fail(side, f"{side} collection {collection_id}", as_fail=True)
            return
        page = self.parsed(parse_page) if self.fetch(side, "objects1", collection_id) else None
        if page is not None:
            objects, more, _ = page
            if not objects:
                self.passed(f"{side} objects: readable, collection empty")
            else:
                self.passed(f"{side} objects: readable (first object: {type_summary(objects) or '-'}, "
                            f"more: {yes_no(more)})")
        else:
            self.fetch_fail(side, f"{side} objects", as_fail=True)

    def cmd_check(self, args):
        what = args.what
        if what == "local":
            self.check_local()
        elif what == "remote":
            self.check_remote()
        else:
            self.check_local()
            if self.cfg.REMOTE_URL:
                self.check_remote()
            else:
                self.info("REMOTE_URL not set: remote checks skipped")
        self.step("summary")
        if self.check_failed:
            self.die(f"{self.check_failed} check(s) failed")
        self.ok("all checks passed")

    # -- Installation --------------------------------------------------------

    def must_output(self, *cmd):
        """Standard output of CMD; stop when it fails."""
        try:
            proc = subprocess.run(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, text=True, errors="replace")
        except OSError as error:
            self.die(f"cannot run {cmd[0]}: {error.strerror}")
        if proc.returncode != 0:
            self.err(f"{shlex.join(cmd)} exited with code {proc.returncode}; end of its output:")
            self.print_indented(last_lines(proc.stderr, 15))
            raise SystemExit(1)
        return proc.stdout.rstrip("\n")

    def python_version(self, python):
        return self.must_output(python, "-c", 'import sys; print("%d.%d.%d" % sys.version_info[:3])')

    def curl_error(self, *args):
        """None when curl ARGS succeeds, else its error message."""
        try:
            proc = subprocess.run(["curl", *args], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                  stderr=subprocess.PIPE, text=True, errors="replace")
        except OSError as error:
            return f"curl: {error.strerror}"
        if proc.returncode == 0:
            return None
        return re.sub(r"\n+", " ", proc.stderr).strip() or f"curl exit code {proc.returncode}"

    def preflight(self):
        c = self.cfg
        self.step("preflight")
        if not os.path.isdir("/run/systemd/system"):
            self.die(f"systemd is not running here (PID 1 is {output_of('ps', '-p', '1', '-o', 'comm=') or 'unknown'})",
                     "this script needs a machine or container managed by systemd")
        if os.access("/etc/os-release", os.R_OK):
            release = os_release()
            name = release.get("PRETTY_NAME", "")
            if release.get("ID") in ("debian", "ubuntu") or "debian" in release.get("ID_LIKE", ""):
                self.ok(f"system: {name}")
            else:
                self.warn(f"system: {name}: only Debian and Ubuntu are tested (apt-get is used)")
        if not shutil.which("apt-get"):
            self.die("apt-get not found", "install python3-venv, curl, openssl and ca-certificates by hand, then rerun")

        listeners = output_of("ss", "-Hltnp", f"sport = :{c.LISTEN_PORT}")
        if listeners:
            if succeeds("systemctl", "is-active", "--quiet", c.SERVICE_NAME):
                self.ok(f"port {c.LISTEN_PORT} is used by {c.SERVICE_NAME} (will be restarted)")
            else:
                used = []
                for line in listeners.splitlines():
                    fields = line.split() + ["", "", "", "", "", ""]
                    used.append(f"{fields[3]} {fields[5]}".strip())
                self.die(f"port {c.LISTEN_PORT} is already used: {' '.join(used)}",
                         f"set LISTEN_PORT to a free port in {self.config_path}")
        else:
            self.ok(f"port {c.LISTEN_PORT} is free")

        parent = os.path.dirname(c.INSTALL_DIR)
        os.makedirs(parent, exist_ok=True)
        available = shutil.disk_usage(parent).free // 1048576
        if available < 300:
            self.warn(f"only {available} MB free under {parent}: the virtualenv needs about 150 MB")
        else:
            self.ok(f"disk: {available} MB free under {parent}")

        package = c.OPENTAXII_PACKAGE
        if "://" in package:
            error = self.curl_error("-sSfL", "--range", "0-0", "-o", "/dev/null", "--max-time", "30", package)
            if error is None:
                self.ok(f"package reachable: {package}")
            else:
                self.die(f"cannot download {package}: {error}",
                         "no internet access? Set https_proxy, or put the .whl next to the script and set "
                         "OPENTAXII_PACKAGE to its file name")
        elif not os.path.isfile(package):
            self.die(f"OPENTAXII_PACKAGE file not found: {package}")
        else:
            self.ok(f"package file: {package}")
        error = self.curl_error("-sSf", "-o", "/dev/null", "--max-time", "30", "https://pypi.org/simple/pip/")
        if error is None:
            self.ok("PyPI reachable (dependencies)")
        elif os.access(f"{c.VENV}/bin/python", os.X_OK):
            self.warn(f"PyPI not reachable: {error} - fine if nothing new must be installed")
        else:
            self.die(f"PyPI not reachable: {error}",
                     "pip downloads the dependencies from pypi.org: set https_proxy or PIP_INDEX_URL")

    def install_packages(self):
        self.step("system packages")
        missing = [package for package in ("python3", "python3-venv", "curl", "openssl", "ca-certificates")
                   if output_of("dpkg-query", "-W", "-f=${Status}", package) != "install ok installed"]
        if not missing:
            self.ok("python3, python3-venv, curl, openssl and ca-certificates already installed")
            return
        os.environ["DEBIAN_FRONTEND"] = "noninteractive"
        self.run("apt-get update", "apt-get", "update", "-q")
        self.run(f"apt-get install {' '.join(missing)}",
                 "apt-get", "install", "-y", "-q", "--no-install-recommends", *missing)
        self.ok(f"installed {' '.join(missing)}")

    def create_user_and_dirs(self):
        c = self.cfg
        user = c.SERVICE_USER
        self.step("user and directories")
        if user_exists(user):
            self.ok(f"user {user} exists")
        else:
            self.run(f"create system user {user}", "useradd", "--system", "--user-group", "--home-dir", c.DATA_DIR,
                     "--no-create-home", "--shell", "/usr/sbin/nologin", user)
        make_dir(c.DATA_DIR, user, user, 0o750)
        # Files left by a previous installation may belong to an older uid.
        account = pwd.getpwnam(user)
        for top, directories, files in os.walk(c.DATA_DIR):
            for name in directories + files:
                os.chown(os.path.join(top, name), account.pw_uid, account.pw_gid, follow_symlinks=False)
        make_dir(c.CONF_DIR, "root", user, 0o750)
        make_dir(c.INSTALL_DIR, mode=0o755)
        self.ok(f"{c.INSTALL_DIR}, {c.CONF_DIR} and {c.DATA_DIR} ready")

    def install_venv(self, force):
        c = self.cfg
        packages = [c.OPENTAXII_PACKAGE, c.GUNICORN_PACKAGE]
        python, pip = f"{c.VENV}/bin/python", f"{c.VENV}/bin/pip"
        self.step("python environment")
        system_python = self.python_version("python3")
        venv_python = ""
        if os.access(python, os.X_OK):
            venv_python = output_of(python, "-c", 'import sys; print("%d.%d.%d" % sys.version_info[:3])') or "broken"
            if venv_python.rsplit(".", 1)[0] != system_python.rsplit(".", 1)[0]:
                self.warn(f"{c.VENV} uses Python {venv_python}, the system has {system_python}: recreating it")
                self.safe_rm(c.VENV)
        if not os.access(python, os.X_OK):
            self.run(f"create virtualenv {c.VENV} (Python {system_python})", "python3", "-m", "venv", c.VENV)
        else:
            self.ok(f"virtualenv {c.VENV} exists (Python {venv_python})")
        self.run("upgrade pip", pip, "install", "--disable-pip-version-check", "-q", "-U", "pip")
        databases = f"{c.AUTH_DB_URL} {c.DATA_DB_URL}"
        if "mysql+pymysql" in databases:
            packages.append("PyMySQL")
        if "postgresql" in databases:
            packages.append("psycopg2-binary")
        packages += c.EXTRA_PIP_PACKAGES.split()
        names = " ".join(package.rsplit("/", 1)[-1] for package in packages)
        self.run(f"pip install {names}", pip, "install", "--disable-pip-version-check", "-q", *packages)
        if force:
            self.run(f"reinstall {os.path.basename(c.OPENTAXII_PACKAGE)} (--force)", pip, "install",
                     "--disable-pip-version-check", "-q", "--force-reinstall", "--no-deps", c.OPENTAXII_PACKAGE)
        versions = self.must_output(
            python, "-c", 'from importlib.metadata import version as v; print(v("misp-opentaxii"), v("gunicorn"))')
        opentaxii, gunicorn = read_fields(versions, 2)
        self.ok(f"installed misp-opentaxii {opentaxii}, gunicorn {gunicorn}")
        if opentaxii != c.OPENTAXII_VERSION:
            self.warn(f"OPENTAXII_VERSION is {c.OPENTAXII_VERSION} but misp-opentaxii {opentaxii} is installed")

    def install_tls(self):
        c = self.cfg
        cert, key, user = c.TLS_CERT, c.TLS_KEY, c.SERVICE_USER
        self.step("TLS")
        if not is_yes(c.TLS):
            self.info(f"TLS=no: the server speaks plain HTTP on {c.LOCAL_URL}")
            return
        if os.path.isfile(cert) and os.path.isfile(key):
            if not succeeds("openssl", "x509", "-noout", "-in", cert):
                self.die(f"{cert} is not a PEM certificate")
            if (output_of("openssl", "x509", "-noout", "-pubkey", "-in", cert)
                    != output_of("openssl", "pkey", "-pubout", "-in", key)):
                self.die(f"{key} does not match {cert}", "delete both to get a new self-signed certificate")
            if not succeeds("openssl", "x509", "-noout", "-checkend", "0", "-in", cert):
                self.die(f"{cert} has expired", f"delete {cert} and {key} to get a new self-signed certificate")
            if not succeeds("openssl", "x509", "-noout", "-checkend", "2592000", "-in", cert):
                self.warn(f"{cert} expires within 30 days")
            about = " ".join(output_of("openssl", "x509", "-noout", "-subject", "-enddate", "-in", cert).splitlines())
            self.ok(f"using {cert} ({about})")
        elif os.path.exists(cert) or os.path.exists(key):
            self.die(f"only one of {cert} and {key} exists",
                     "provide both, or delete the one left to get a new self-signed pair")
        else:
            for directory in (os.path.dirname(cert), os.path.dirname(key)):
                make_dir(directory, "root", user, 0o750)
            san = f"DNS:{c.DOMAIN},DNS:localhost,IP:127.0.0.1"
            if re.fullmatch(r"[0-9.]+", c.LISTEN_ADDRESS) and c.LISTEN_ADDRESS not in ("0.0.0.0", "127.0.0.1"):
                san += f",IP:{c.LISTEN_ADDRESS}"
            self.run(f"create a self-signed certificate for {san}, valid {c.TLS_DAYS} days",
                     "openssl", "req", "-x509", "-newkey", "rsa:3072", "-sha256", "-nodes", "-days", c.TLS_DAYS,
                     "-subj", f"/CN={c.DOMAIN}", "-addext", f"subjectAltName={san}", "-keyout", key, "-out", cert)
            for path in (cert, key):
                shutil.chown(path, "root", user)
            os.chmod(cert, 0o644)
            os.chmod(key, 0o640)
        if not succeeds("runuser", "-u", user, "--", "test", "-r", key):
            self.die(f"user {user} cannot read {key}", f"fix with: chgrp {user} {key} && chmod 0640 {key}")

    def install_client(self):
        c = self.cfg
        python, pip = f"{c.CLIENT_VENV}/bin/python", f"{c.CLIENT_VENV}/bin/pip"
        self.step("TAXII client")
        if c.TAXII_CLIENT != "cabby":
            self.info(f"TAXII_CLIENT={c.TAXII_CLIENT}: no TAXII client to install, curl does the requests")
            return
        system_python = self.python_version("python3")
        if os.access(python, os.X_OK) and not succeeds(python, "-c", "import sys"):
            self.warn(f"{c.CLIENT_VENV} is broken: recreating it")
            self.safe_rm(c.CLIENT_VENV)
        if not os.access(python, os.X_OK):
            self.run(f"create virtualenv {c.CLIENT_VENV} (Python {system_python})",
                     "python3", "-m", "venv", c.CLIENT_VENV)
        self.run("upgrade pip", pip, "install", "--disable-pip-version-check", "-q", "-U", "pip")
        self.info(f"pip install {c.CABBY_PACKAGE}")
        if self.try_run(pip, "install", "--disable-pip-version-check", "-q", c.CABBY_PACKAGE):
            self.err(f"cannot install {c.CABBY_PACKAGE}; end of the pip output:")
            self.print_indented(last_lines(self.run_out, 15))
            self.die("TAXII client not installed",
                     f"misp-cabby 1.0.0 needs Python 3.11 or 3.12 (this system: {system_python})",
                     f"to work without it, set TAXII_CLIENT=curl in {self.config_path}")
        self.client_ok = ""
        self.need_client()
        self.ok(f"TAXII client misp-cabby {self.client_ok} in {c.CLIENT_VENV}")

    def cmd_install_client(self, args):
        self.lock()
        self.install_packages()
        self.install_client()

    def render_server_yml(self, secret):
        c = self.cfg
        return f"""---
# Generated by {GENERATOR} from {self.config_path}.
# Edit that file and run "{GENERATOR} install" instead of editing this one.
# OpenTAXII merges this file over its built-in opentaxii/defaults.yml.

domain: {yaml_quote(c.DOMAIN)}

support_basic_auth: yes
return_server_error_details: no

auth_api:
  class: opentaxii.auth.sqldb.SQLDatabaseAPI
  parameters:
    db_connection: {yaml_quote(c.AUTH_DB_URL)}
    create_tables: yes
    secret: {yaml_quote(secret)}
    token_ttl_secs: {c.TOKEN_TTL}

# TAXII 2.1 only.
taxii1: null

taxii2:
  persistence_api:
    class: opentaxii.persistence.sqldb.Taxii2SQLDatabaseAPI
    parameters:
      db_connection: {yaml_quote(c.DATA_DB_URL)}
      create_tables: yes
  title: {yaml_quote(c.SERVER_TITLE)}
  public_discovery: {"true" if is_yes(c.PUBLIC_DISCOVERY) else "false"}
  max_content_length: {c.MAX_CONTENT_LENGTH}

logging:
  opentaxii: info
  root: info
"""

    def write_server_config(self):
        c = self.cfg
        secret = c.AUTH_SECRET
        self.step("server configuration")
        if not secret and os.path.isfile(c.SERVER_YML):
            with open(c.SERVER_YML) as stream:
                for line in stream:
                    match = re.fullmatch(r'\s*secret:\s*"?([^"]*)"?\s*', line.rstrip("\n"))
                    if match:
                        secret = match.group(1)
                        break
            if secret and secret != "__AUTH_SECRET__":
                self.info(f"keeping the token signing secret of {c.SERVER_YML}")
        if not secret or secret == "__AUTH_SECRET__":
            secret = os.urandom(32).hex()
            self.info("generated a new token signing secret")
        self.secrets.append(secret)
        self.install_file(self.render_server_yml(secret), c.SERVER_YML, "root", c.SERVICE_USER, 0o640)

    def render_unit(self):
        c = self.cfg
        if ":" in c.LISTEN_ADDRESS:
            bind = f"[{c.LISTEN_ADDRESS}]:{c.LISTEN_PORT}"
        else:
            bind = f"{c.LISTEN_ADDRESS}:{c.LISTEN_PORT}"
        tls_args = ""
        if is_yes(c.TLS):
            tls_args = f" \\\n    --certfile {c.TLS_CERT} \\\n    --keyfile {c.TLS_KEY}"
        after = "network.target"
        databases = f"{c.AUTH_DB_URL} {c.DATA_DB_URL}"
        if "mysql" in databases:
            after += " mariadb.service mysql.service"
        elif "postgresql" in databases:
            after += " postgresql.service"
        return f"""# Generated by {GENERATOR} from {self.config_path}.
# Edit that file and run "{GENERATOR} install" instead of editing this one.
[Unit]
Description=OpenTAXII TAXII 2.1 server
Documentation=https://github.com/MISP/OpenTAXII
After={after}

[Service]
User={c.SERVICE_USER}
Group={c.SERVICE_USER}
Environment=OPENTAXII_CONFIG={c.SERVER_YML}
WorkingDirectory={c.DATA_DIR}
ExecStart={c.VENV}/bin/gunicorn opentaxii.http:app \\
    --workers {c.WORKERS} \\
    --timeout {c.TIMEOUT} \\
    --bind {bind} \\
    --config python:opentaxii.http \\
    --log-level info \\
    --log-file -{tls_args}
Restart=on-failure
RestartSec=5

[Install]
WantedBy=multi-user.target
"""

    def write_unit(self):
        c = self.cfg
        self.step("systemd service")
        self.install_file(self.render_unit(), c.UNIT_FILE, "root", "root", 0o644)
        self.run("systemctl daemon-reload", "systemctl", "daemon-reload")
        self.run(f"enable {c.SERVICE_NAME} at boot", "systemctl", "enable", c.SERVICE_NAME)

    def wait_healthy(self):
        c = self.cfg
        state = ""
        for attempt in range(1, 31):
            self.http("local-anon", "GET", f"{c.LOCAL_URL}/management/health")
            if self.last.code == "200":
                self.ok(f"{c.SERVICE_NAME} answers on {c.LOCAL_URL} (after {attempt}s)")
                return
            state = output_of("systemctl", "is-active", c.SERVICE_NAME)
            if state in ("failed", "inactive"):
                break
            time.sleep(1)
        self.err(f"{c.SERVICE_NAME} is {state or 'unknown'} and does not answer on {c.LOCAL_URL}")
        self.http_fail("local-anon", "health check")
        self.show_journal(40)
        raise SystemExit(1)

    def restart_service(self):
        self.step("start")
        self.run(f"restart {self.cfg.SERVICE_NAME}", "systemctl", "restart", self.cfg.SERVICE_NAME)
        self.wait_healthy()

    def do_setup(self):
        """Account, API root and collection from the configuration."""
        c = self.cfg
        self.need_side("local")
        self.step("account")
        if not self.server_py("account-ensure", c.LOCAL_USER):
            raise SystemExit(1)
        result = self.server_out.strip()
        if result == "created":
            self.ok(f"admin account {c.LOCAL_USER} created")
        elif result.startswith("updated"):
            self.ok(f"account {c.LOCAL_USER} updated: {result.removeprefix('updated ')}")
        else:
            self.ok(f"account {c.LOCAL_USER} already matches the config")

        self.step("API root")
        if not self.server_py("root-ensure", c.LOCAL_ROOT_ID, c.LOCAL_ROOT_TITLE, c.LOCAL_ROOT_DESCRIPTION,
                              c.LOCAL_ROOT_PUBLIC):
            raise SystemExit(1)
        root_id, state, default = read_fields(self.server_out, 3)
        self.ok(f"API root {root_id} {state} (default: {default})")
        if not c.LOCAL_ROOT_ID:
            self.info(f"set LOCAL_ROOT_ID={root_id} in {self.config_path} to pin it")

        self.step("collection")
        if not c.LOCAL_COLLECTION_ID and not c.LOCAL_COLLECTION_TITLE:
            self.info(f"no LOCAL_COLLECTION_ID or LOCAL_COLLECTION_TITLE: no collection created "
                      f"(later: {self.me} collection-add TITLE)")
            self.setup_collection = ""
        else:
            if not self.server_py("collection-ensure", root_id, c.LOCAL_COLLECTION_ID, c.LOCAL_COLLECTION_TITLE,
                                  c.LOCAL_COLLECTION_DESCRIPTION, c.LOCAL_COLLECTION_ALIAS,
                                  c.LOCAL_COLLECTION_PUBLIC, c.LOCAL_COLLECTION_PUBLIC_WRITE):
                raise SystemExit(1)
            collection_id, state, _ = read_fields(self.server_out, 3)
            self.ok(f"collection {collection_id} {state}")
            if not c.LOCAL_COLLECTION_ID:
                self.info(f"set LOCAL_COLLECTION_ID={collection_id} in {self.config_path} to pin it")
            self.setup_collection = collection_id
        self.setup_root = root_id

    def setup_summary(self):
        c = self.cfg
        self.step("summary")
        self.info(f"discovery:   {c.LOCAL_URL}/taxii2/")
        self.info(f"API root:    {c.LOCAL_URL}/taxii2/{self.setup_root}/")
        if self.setup_collection:
            self.info(f"objects:     {c.LOCAL_URL}/taxii2/{self.setup_root}/collections/"
                      f"{self.setup_collection}/objects/")
        self.info(f"account:     {c.LOCAL_USER} (password: LOCAL_PASSWORD)")
        if is_yes(c.TLS):
            self.info(f"certificate: {c.TLS_CERT} (curl --cacert {c.TLS_CERT} ...)")

    def install(self, force):
        self.lock()
        self.need_side("local")
        self.preflight()
        self.install_packages()
        self.create_user_and_dirs()
        self.install_venv(force)
        self.install_client()
        self.install_tls()
        self.write_server_config()
        self.write_unit()
        self.restart_service()
        self.do_setup()
        self.check_local()
        if self.check_failed:
            self.die(f"installed, but {self.check_failed} check(s) failed")
        self.setup_summary()

    def cmd_install(self, args):
        self.install(args.force)

    def cmd_setup(self, args):
        c = self.cfg
        self.lock()
        if not os.path.isfile(c.SERVER_YML) or not os.access(f"{c.VENV}/bin/python", os.X_OK):
            self.die("OpenTAXII is not installed", f"run: {self.me} install")
        self.do_setup()
        self.check_local()
        if self.check_failed:
            self.die(f"{self.check_failed} check(s) failed")
        self.setup_summary()

    def local_root_id(self):
        """LOCAL_ROOT_ID, else the default root from the database ("" when
        there is none). None after printing why it cannot be read."""
        if self.cfg.LOCAL_ROOT_ID:
            return self.cfg.LOCAL_ROOT_ID
        if not self.server_py("roots"):
            return None
        for line in self.server_out.splitlines():
            fields = line.split()
            if len(fields) > 1 and fields[1] == "yes":
                return fields[0]
        return ""

    def cmd_collection_add(self, args):
        c = self.cfg
        title = args.title or c.LOCAL_COLLECTION_TITLE
        description = args.description or c.LOCAL_COLLECTION_DESCRIPTION
        public = "yes" if args.public else c.LOCAL_COLLECTION_PUBLIC
        public_write = "yes" if args.public_write else c.LOCAL_COLLECTION_PUBLIC_WRITE
        if not title:
            self.usage_error("collection-add needs a TITLE")
        if args.id and not is_uuid(args.id):
            self.usage_error("--id must be a UUID")
        self.lock()
        self.step("collection")
        root_id = self.local_root_id()
        if root_id is None:
            raise SystemExit(1)
        if not root_id:
            self.die("no API root", f"run: {self.me} setup")
        if not self.server_py("collection-add", root_id, args.id or "", title, description, args.alias or "",
                              public, public_write):
            raise SystemExit(1)
        collection_id = read_fields(self.server_out, 2)[0]
        self.ok(f"collection '{title}' created: {collection_id}")
        self.info(f"objects URL: {c.LOCAL_URL}/taxii2/{root_id}/collections/{collection_id}/objects/")
        self.info(f"to use it with copy/pull/push, set LOCAL_COLLECTION_ID={collection_id} in {self.config_path}")

    # -- Moving objects ------------------------------------------------------

    def set_pull_options(self, args):
        """Options of sync, copy and pull, checked."""
        p = self.pull
        p.limit = self.cfg.PAGE_LIMIT if args.limit is None else args.limit
        p.next = args.next or ""
        p.max_pages = args.max_pages
        p.match = list(args.match)
        p.strict = args.strict
        p.full = getattr(args, "full", False)
        p.precheck = getattr(args, "precheck", False)
        refused = getattr(args, "refused", None)
        if refused:
            self.cfg.SKIP_REFUSED = "yes" if refused == "--skip-refused" else "no"
            p.skip_refused_option = refused
        if p.limit and not POSITIVE.fullmatch(p.limit):
            self.usage_error("--limit must be a positive number")
        if not re.fullmatch(r"[0-9]+", p.max_pages):
            self.usage_error("--max-pages must be a number")
        p.max_pages = int(p.max_pages)
        for match in p.match:
            if "=" not in match:
                self.usage_error("--match needs FIELD=VALUE, e.g. type=indicator")
        if args.added_after:
            stamp = parse_stamp(args.added_after)
            if stamp is None:
                self.usage_error("--added-after needs a timestamp such as 2026-01-31T00:00:00Z")
            p.added_after = format_stamp(stamp)
        if p.full and p.added_after:
            self.usage_error("--full and --added-after exclude each other")

    def rejects_file(self):
        return self.log_path.removesuffix(".log") + "-rejected.jsonl"

    def client_pull_args(self):
        """Options of this copy or pull for the "_client" helper."""
        p = self.pull
        args = []
        if p.limit:
            args += ["--limit", p.limit]
        if p.added_after:
            args += ["--added-after", p.added_after]
        if p.next:
            args += ["--next", p.next]
        if p.max_pages > 0:
            args += ["--max-pages", str(p.max_pages)]
        for match in p.match:
            args += ["--match", match]
        if p.strict:
            args.append("--strict")
        args += ["--rejects", self.rejects_file()]
        if self.refused_index:
            args += ["--refused", self.refused_index]
        if self.skip_known:
            args.append("--skip-refused")
        if p.precheck:
            args.append("--precheck")
        return args

    def pull_option_args(self):
        """The options of this run, for the resume command."""
        p = self.pull
        text = ""
        if p.limit and p.limit != self.cfg.PAGE_LIMIT:
            text += f" --limit {p.limit}"
        if p.added_after:
            text += f" --added-after {shlex.quote(p.added_after)}"
        for match in p.match:
            text += f" --match {shlex.quote(match)}"
        if p.full:
            text += " --full"
        if p.skip_refused_option:
            text += f" {p.skip_refused_option}"
        if p.precheck:
            text += " --precheck"
        return text

    def open_state(self):
        """STATE_DIR exists and is writable; when it cannot be, use one in
        the home directory of the user."""
        c = self.cfg
        if self.state_ok:
            return
        try:
            os.makedirs(c.STATE_DIR, exist_ok=True)
            writable = os.access(c.STATE_DIR, os.W_OK)
        except OSError:
            writable = False
        if not writable:
            state_home = os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state")
            fallback = f"{state_home}/opentaxii-ctl/state"
            self.warn(f"cannot write to {c.STATE_DIR}: transfer state goes to {fallback}")
            c.STATE_DIR = fallback
            os.makedirs(c.STATE_DIR, exist_ok=True)
        os.chmod(c.STATE_DIR, 0o700)
        self.state_ok = True

    def state_file(self, kind, key):
        """Path of the KIND state file for KEY in STATE_DIR."""
        return f"{self.cfg.STATE_DIR}/{kind}-{hashlib.sha256(key.encode()).hexdigest()[:16]}"

    def collection_empty(self, side):
        """The SIDE collection holds no object. False when it holds some or
        cannot be read."""
        if not self.fetch(side, "objects1", self.collection_id[side]):
            self.detail(f"cannot read the {side} collection to see whether it is empty")
            return False
        try:
            return first_id(parse_page(self.body)[0]) == "-"
        except (TaxiiError, ValueError, TypeError, AttributeError):
            return False

    def plan_watermark(self, src, dst):
        """Where this copy starts (pull.added_after) and whether its end may
        move the watermark. One watermark per source collection, destination
        collection and set of --match filters."""
        p = self.pull
        key = f"source={self.collection_url[src]}\ndestination={self.collection_url[dst]}"
        for match in sorted(p.match):
            if match:
                key += f"\nmatch={match}"
        self.wm_key = key
        self.wm_file = self.state_file("watermark", key)
        self.wm_saved = ""
        if os.path.isfile(self.wm_file):
            with open(self.wm_file) as stream:
                for line in stream:
                    if line.startswith("added_after="):
                        self.wm_saved = line.rstrip("\n").removeprefix("added_after=")
        saved = self.wm_saved
        self.wm_base = saved
        self.wm_save = True
        self.detail(f"watermark file: {self.wm_file} ({saved or 'empty'})")
        if p.full:
            self.wm_base = ""
            self.info("--full: reading every object" + (f" (ignoring the watermark {saved})" if saved else ""))
        elif p.added_after:
            if saved and p.added_after > saved:
                self.wm_save = False
                self.info(f"--added-after is later than the watermark ({saved}): this run leaves it as it is")
        elif not saved:
            self.info("first copy of this collection: reading every object")
        elif self.collection_empty(dst):
            self.warn(f"the {dst} collection is empty, yet objects up to {saved} were copied before "
                      "(purged or recreated?): reading every object")
            self.wm_base = ""
        else:
            p.added_after = saved
            self.info(f"incremental: objects added to {src} after {saved} (--full reads every object)")

    def save_watermark(self):
        """After a copy that read every page, remember where the next one
        starts."""
        if not self.wm_save:
            return
        if not self.pull_complete:
            self.info("watermark unchanged: this run did not read every page")
            return
        new = next_watermark(self.wm_base, self.totals.read, self.wm_date, self.wm_stamps)
        if not new or new == self.wm_saved:
            self.detail(f"watermark unchanged ({self.wm_saved or 'none'})")
            return
        with open(f"{self.wm_file}.tmp", "w") as stream:
            stream.write("# opentaxii-ctl watermark: sync and copy read objects added after added_after.\n"
                         "# Delete this file, or run with --full, to read every object again.\n"
                         f"{self.wm_key}\nadded_after={new}\n"
                         f"saved={time.strftime('%Y-%m-%d %H:%M:%S %z')} by {self.command}\n")
        os.replace(f"{self.wm_file}.tmp", self.wm_file)
        self.wm_moved = True
        self.ok(f"watermark: the next sync reads objects added after {new}")

    def pull_pages(self, src, resume, callback):
        """GET every page of the SRC collection with curl; call
        CALLBACK(objects, label) for each non-empty page."""
        p, t = self.pull, self.totals
        url = f"{self.collection_url[src]}objects/"
        page = 0
        token = p.next
        while True:
            page += 1
            self.resume_hint = resume + (f" --next {shlex.quote(token)}" if token else "")
            query = []
            if p.limit:
                query.append(f"limit={p.limit}")
            if p.added_after:
                query.append(f"added_after={p.added_after}")
            for match in p.match:
                field, _, value = match.partition("=")
                query.append(f"match[{field}]={value}")
            if token:
                query.append(f"next={token}")
            self.http(src, "GET", url, query=query)
            if self.last.code != "200":
                self.http_fail(src, f"page {page}: pull from {src}")
                raise SystemExit(1)
            stamp = self.last.header("X-TAXII-Date-Added-Last")
            if stamp:
                self.wm_stamps.append(stamp)
            if not self.wm_date:
                self.wm_date = self.last.header("Date")
            try:
                objects, more, new_token = parse_page(self.body)
            except TaxiiError as error:
                self.err(str(error))
                self.err(f"page {page}: cannot read the answer of the {src} server")
                raise SystemExit(1)
            t.pages = page
            t.read += len(objects)
            summary = type_summary(objects)
            self.info(f"page {page}: {len(objects)} objects from {src} in {secs(self.last.time)} "
                      f"({human_size(self.last.down)})" + (f": {summary}" if summary else ""))
            self.detail(f"page {page}: more={yes_no(more)} next={new_token or '-'}")
            if objects:
                callback(objects, f"page {page}")
            if not more:
                self.pull_complete = True
                break
            if not new_token:
                self.warn(f"the {src} server says there are more objects but sent no 'next' token: stopping")
                break
            if new_token == token:
                self.warn(f"the {src} server sent the same 'next' token twice: stopping")
                break
            token = new_token
            if p.max_pages > 0 and page >= p.max_pages:
                self.info(f"stopping after {page} pages (--max-pages)")
                self.info(f"continue with: {resume} --next {shlex.quote(token)}")
                break
        self.resume_hint = ""

    def read_status(self):
        """The TAXII status in self.body, added to the totals; None when the
        answer is not a TAXII status."""
        try:
            status = parse_status(self.body)
        except (TaxiiError, ValueError, TypeError, AttributeError):
            return None
        self.totals.ok += status["ok"]
        self.totals.failed += status["failed"]
        self.totals.pending += status["pending"]
        return status

    def record_refused(self, label, objects, answer):
        try:
            Refused(self.refused_index).record(objects, answer)
        except OSError:
            self.warn(f"{label}: cannot update the list of refused objects {self.refused_index}")

    def push_envelope(self, dst, objects, label):
        """POST one envelope with curl, report the status. With skip_known,
        objects refused in earlier runs are left out first."""
        index = self.refused_index
        if self.skip_known and nonempty(index):
            objects, known = Refused(index).split(objects)
            if known:
                self.totals.skipped += len(known)
                self.info(f"{label}: skipped {len(known)} objects {dst} refused in an earlier run")
                if not objects:
                    return
        self.http(dst, "POST", f"{self.collection_url[dst]}objects/", body=json.dumps({"objects": objects}).encode())
        code = self.last.code
        if code in ("400", "422"):
            if self.pull.strict:
                self.http_fail(dst, f"{label}: push to {dst}")
                self.hint("without --strict, the script retries the page object by object and skips the invalid ones")
                raise SystemExit(1)
            self.warn(self.http_problem(dst, f"{label}: push to {dst}"))
            self.isolate_rejected(dst, objects, label)
            return
        if code not in ("200", "201", "202"):
            self.http_fail(dst, f"{label}: push to {dst}")
            raise SystemExit(1)
        status = self.read_status()
        if status is None:
            self.warn(f"{label}: the {dst} server accepted the request (HTTP {code}) "
                      "but its answer is not a TAXII status")
            return
        if index and (nonempty(index) or status["failed"] > 0):
            self.record_refused(label, objects, status["answer"])
        line = f"(status {status['status']}, {secs(self.last.time)})"
        if status["failed"] > 0:
            self.warn(f"{label}: {dst} accepted {status['ok']}, refused {status['failed']}, "
                      f"pending {status['pending']} {line}")
            for object_id, message in status["failures"]:
                self.warn(f"  refused {object_id}: {message}")
        else:
            self.ok(f"{label}: {dst} accepted {status['ok']}, pending {status['pending']} {line}")
        self.detail(f"{label}: status id {status['id']}")

    def isolate_rejected(self, dst, objects, label):
        """The server refused the whole envelope: push its objects one at a
        time, keep the refused ones in self.rejects."""
        url = f"{self.collection_url[dst]}objects/"
        index = self.refused_index
        accepted = refused = 0
        pushed = []
        self.rejects = self.rejects or self.rejects_file()
        self.warn(f"{label}: retrying its {len(objects)} objects one by one to find the invalid ones")
        for obj in objects:
            envelope = json.dumps({"objects": [obj]})
            self.http(dst, "POST", url, body=envelope.encode())
            code = self.last.code
            if code in ("200", "201", "202"):
                status = self.read_status()
                pushed.append(obj)
                accepted += status["ok"] if status else 0
            elif code in ("400", "422"):
                object_id = first_id([obj])
                message = error_message(self.body)
                self.warn(f"  refused {object_id}: {message}")
                with open(self.rejects, "a") as stream:
                    stream.write(envelope + "\n")
                if index:
                    try:
                        Refused(index).add(obj, message)
                    except OSError:
                        self.warn(f"  cannot add {object_id} to the list of refused objects {index}")
                refused += 1
                self.totals.failed += 1
            else:
                self.http_fail(dst, f"{label}: push of one object to {dst}")
                raise SystemExit(1)
        if nonempty(index) and pushed:
            self.record_refused(label, pushed, {})
        self.warn(f"{label}: {dst} accepted {accepted}, refused {refused} (saved to {self.rejects})")

    def transfer_summary(self, kind, unit="pages"):
        t = self.totals
        self.step("summary")
        self.info(f"{t.pages} {unit}, {t.read} objects read")
        if kind != "push":
            return
        if t.present > 0:
            self.info(f"{t.present} already in the destination (--precheck): not sent")
        if t.skipped > 0:
            self.info(f"{t.skipped} skipped: refused in an earlier run (--retry-refused sends them again)")
        if t.failed > 0:
            self.warn(f"{t.ok} accepted, {t.failed} refused, {t.pending} pending")
            if self.rejects:
                self.info(f"refused objects: {self.rejects} (after fixing them: {self.me} push DST {self.rejects})")
            if self.wm_moved:
                self.info("the next sync starts after them: to try them again, push that file or use --full")
            self.die("some objects were refused: see the WARN lines above")
        self.ok(f"{t.ok} accepted, {t.pending} pending")

    def side_args(self, role, side):
        """--src/--dst options of the "_client" helper for SIDE."""
        return [f"--{role}", side, f"--{role}-root", self.root_url[side],
                f"--{role}-collection", self.collection_id[side]]

    def cmd_copy(self, args, src=None, dst=None):
        c, p = self.cfg, self.pull
        src, dst = src or args.src, dst or args.dst
        self.set_pull_options(args)
        if src == dst:
            self.usage_error("SRC and DST must differ")
        self.need_side(src)
        self.need_side(dst)
        self.step("collections")
        if not self.resolve_collection(src) or not self.resolve_collection(dst):
            raise SystemExit(1)
        if not self.collection_access(src, "read") or not self.collection_access(dst, "write"):
            raise SystemExit(1)
        self.step(f"copy {src} to {dst}")
        self.open_state()
        self.plan_watermark(src, dst)
        self.refused_index = self.state_file(f"refused-{self.collection_id[dst]}", self.collection_url[dst])
        if is_yes(c.SKIP_REFUSED):
            self.skip_known = True
        prefix = f"{self.me} copy {src} {dst}{self.pull_option_args()}"
        if self.use_client(src) and self.use_client(dst):
            self.info(f"TAXII requests through: TAXII client misp-cabby {self.client_ok}")
            self.client_transfer(prefix, self.client_pull_args() + self.side_args("src", src)
                                 + self.side_args("dst", dst))
        else:
            self.info("TAXII requests through: curl")
            if p.precheck:
                self.warn("--precheck works with the TAXII client only: ignored")
            self.pull_pages(src, prefix, lambda objects, label: self.push_envelope(dst, objects, label))
        self.save_watermark()
        self.transfer_summary("push")

    def cmd_sync(self, args):
        self.cmd_copy(args, "remote", "local")

    def cmd_pull(self, args):
        src, out = args.src, args.file or "-"
        self.set_pull_options(args)
        self.need_side(src)
        to_stdout = out == "-"
        if not to_stdout:
            if not self.pull.next:
                open(out, "w").close()
            else:
                self.info(f"--next given: appending to {out}")
        self.step("collection")
        if not self.resolve_collection(src) or not self.collection_access(src, "read"):
            raise SystemExit(1)
        self.step(f"pull from {src}")
        prefix = f"{self.me} pull {src} {shlex.quote(args.file) if args.file else ''}{self.pull_option_args()}"
        if self.use_client(src):
            self.info(f"TAXII requests through: TAXII client misp-cabby {self.client_ok}")
            extra = self.client_pull_args()
            out_fd = None
            if to_stdout:
                # The helper's standard output carries its progress events:
                # give it ours as another file descriptor.
                sys.stdout.flush()
                out_fd = os.dup(sys.stdout.fileno())
                extra += ["--out-fd", str(out_fd)]
            else:
                extra += ["--out", out]
            try:
                self.client_transfer(prefix, extra + self.side_args("src", src), out_fd)
            finally:
                if out_fd is not None:
                    os.close(out_fd)
        else:
            self.info("TAXII requests through: curl")

            def save(objects, label):
                line = json.dumps({"objects": objects}) + "\n"
                if to_stdout:
                    sys.stdout.write(line)
                    sys.stdout.flush()
                else:
                    with open(out, "a") as stream:
                        stream.write(line)

            self.pull_pages(src, prefix, save)
        self.transfer_summary("pull")
        if not to_stdout:
            self.ok(f"saved to {out} (one envelope per line, {human_size(os.path.getsize(out))})")

    def cmd_push(self, args):
        c = self.cfg
        dst, path = args.dst, args.file
        batch = c.PUSH_BATCH if args.batch is None else args.batch
        start = args.start
        self.pull.strict = args.strict
        if not os.access(path, os.R_OK):
            self.usage_error(f"cannot read {path}")
        if not POSITIVE.fullmatch(batch):
            self.usage_error("--batch must be a positive number")
        if not POSITIVE.fullmatch(start):
            self.usage_error("--start must be a positive number")
        self.need_side(dst)
        self.step(f"read {path}")
        try:
            objects = read_objects(path)
        except (OSError, TaxiiError) as error:
            self.err(str(error))
            self.die(f"cannot read {path}")
        chunks = batches(objects, int(batch))
        self.info(f"{len(objects)} objects in {len(chunks)} batches of up to {batch}")
        self.step("collection")
        if not self.resolve_collection(dst) or not self.collection_access(dst, "write"):
            raise SystemExit(1)
        self.step(f"push to {dst}")
        self.open_state()
        self.refused_index = self.state_file(f"refused-{self.collection_id[dst]}", self.collection_url[dst])
        prefix = f"{self.me} push {dst} {shlex.quote(path)} --batch {batch}"
        if self.use_client(dst):
            self.info(f"TAXII requests through: TAXII client misp-cabby {self.client_ok}")
            self.client_transfer(prefix, ["--file", path, "--batch", batch, "--start", start]
                                 + (["--strict"] if args.strict else [])
                                 + ["--rejects", self.rejects_file(), "--refused", self.refused_index]
                                 + self.side_args("dst", dst))
        else:
            self.info("TAXII requests through: curl")
            for number, chunk in enumerate(chunks, 1):
                if number < int(start):
                    continue
                self.resume_hint = f"{prefix} --start {number}"
                self.totals.pages = number
                self.push_envelope(dst, chunk, f"batch {number}/{len(chunks)}")
            self.resume_hint = ""
        self.totals.read = len(objects)
        self.transfer_summary("push", "batches")

    def cmd_collections(self, args):
        c = self.cfg
        what = args.what
        if what in ("local", "all"):
            self.step("local collections")
            if os.geteuid() == 0 and os.access(f"{c.VENV}/bin/python", os.X_OK):
                root_id = self.local_root_id()
                if root_id is None:
                    raise SystemExit(1)
                if not root_id:
                    self.die("no API root", f"run: {self.me} setup")
                if not self.server_py("collections", root_id):
                    raise SystemExit(1)
                self.info(f"API root {c.LOCAL_URL}/taxii2/{root_id}/")
                print(f"{'ID':<36} {'OBJECTS':>8} {'PUBLIC':<6} {'PUBLIC-WRITE':<12} TITLE")
                for line in self.server_out.splitlines():
                    if line.strip():
                        collection_id, count, public, public_write, title = read_fields(line, 5)
                        print(f"{collection_id:<36} {count:>8} {public:<6} {public_write:<12} {title}")
                sys.stdout.flush()
            else:
                self.need_side("local")
                if not self.resolve_root("local"):
                    raise SystemExit(1)
                if not self.fetch("local", "collections"):
                    self.fetch_fail("local", "list local collections")
                    raise SystemExit(1)
                self.info(f"API root {self.root_url['local']}")
                self.print_collections()
        if what == "remote" or (what == "all" and c.REMOTE_URL):
            self.step("remote collections")
            self.need_side("remote")
            self.resolve_root("remote")
            if not self.fetch("remote", "collections"):
                self.fetch_fail("remote", "list remote collections")
                raise SystemExit(1)
            self.info(f"API root {c.REMOTE_URL}")
            self.print_collections()

    def print_collections(self):
        rows = self.parsed(parse_collections)
        if rows is None:
            raise SystemExit(1)
        print(f"{'ID':<36} {'READ':<4} {'WRITE':<5} TITLE")
        for collection_id, can_read, can_write, title in rows:
            print(f"{collection_id:<36} {can_read:<4} {can_write:<5} {title}")
        sys.stdout.flush()

    # -- Service and maintenance ---------------------------------------------

    def cmd_status(self, args):
        c, me = self.cfg, self.me
        name = c.SERVICE_NAME
        self.step("service")
        if not os.path.isfile(c.UNIT_FILE):
            self.warn(f"{name} is not installed ({c.UNIT_FILE} missing)")
            return
        state = output_of("systemctl", "is-active", name)
        enabled = output_of("systemctl", "is-enabled", name)
        since = output_of("systemctl", "show", "-p", "ActiveEnterTimestamp", "--value", name)
        pid = output_of("systemctl", "show", "-p", "MainPID", "--value", name)
        memory = output_of("systemctl", "show", "-p", "MemoryCurrent", "--value", name)
        if state == "active":
            self.ok(f"{name}: active since {since}, PID {pid}, "
                    f"memory {human_size(memory if memory.isdigit() else 0)}, {enabled} at boot")
        else:
            self.warn(f"{name}: {state}, {enabled} at boot")
        python = f"{c.VENV}/bin/python"
        if os.access(python, os.X_OK):
            versions = output_of(python, "-c", "import sys; from importlib.metadata import version as v; "
                                 'print(v("misp-opentaxii"), v("gunicorn"), "%d.%d.%d" % sys.version_info[:3])')
            opentaxii, gunicorn, version = read_fields(versions or "? ? ?", 3)
            self.info(f"misp-opentaxii {opentaxii}, gunicorn {gunicorn}, Python {version}, script {CTL_VERSION}")
        if self.client_mode == "curl":
            self.info(f"TAXII requests: curl (TAXII_CLIENT={c.TAXII_CLIENT})")
        elif self.client_installed():
            self.info(f"TAXII client: misp-cabby {self.client_version()} in {c.CLIENT_VENV}")
        else:
            self.warn(f"TAXII client: not installed in {c.CLIENT_VENV} ('{me} install-client')")
        if is_yes(c.TLS) and os.path.isfile(c.TLS_CERT):
            end = output_of("openssl", "x509", "-noout", "-enddate", "-in", c.TLS_CERT)
            self.info(f"TLS certificate {c.TLS_CERT}: {end.replace('notAfter=', 'valid until ')}")
        self.http("local-anon", "GET", f"{c.LOCAL_URL}/management/health")
        if self.last.code == "200":
            self.ok(f"health {c.LOCAL_URL}: HTTP 200 in {secs(self.last.time)}")
        else:
            self.http_fail("local-anon", "health")
        if os.path.isdir(c.DATA_DIR):
            self.info(f"data: {(output_of('du', '-sh', c.DATA_DIR).split() or ['?'])[0]} in {c.DATA_DIR}")

        self.step("content")
        if not self.server_py("roots"):
            raise SystemExit(1)
        roots = self.server_out
        if not roots.strip():
            self.warn(f"no API root: run {me} setup")
            return
        for line in roots.splitlines():
            if not line.strip():
                continue
            root_id, default, public, title = read_fields(line, 4)
            self.info(f"API root {root_id} '{title}' (default: {default}, public: {public})")
            if not self.server_py("collections", root_id):
                raise SystemExit(1)
            for row in self.server_out.splitlines():
                if row.strip():
                    collection_id, count, public, public_write, title = read_fields(row, 5)
                    self.info(f"  collection {collection_id} '{title}': {count} objects "
                              f"(public: {public}, public write: {public_write})")

    def cmd_logs(self, args):
        lines = args.lines or "100"
        if not lines[:1].isdigit():
            self.usage_error(f"logs: unknown argument {lines}")
        command = ["journalctl", "-u", self.cfg.SERVICE_NAME, "-n", lines, "--no-pager", "-o", "short-iso"]
        if args.follow:
            command.append("-f")
        sys.stdout.flush()
        sys.stderr.flush()
        os.execvp(command[0], command)

    def cmd_start(self, args):
        self.lock()
        self.restart_service()

    def cmd_restart(self, args):
        self.lock()
        self.restart_service()

    def cmd_stop(self, args):
        name = self.cfg.SERVICE_NAME
        self.lock()
        self.step("stop")
        self.run(f"stop {name}", "systemctl", "stop", name)
        self.ok(f"{name} stopped (it starts again at boot; '{self.me} uninstall' removes it)")

    def make_backup(self):
        c = self.cfg
        self.step("backup")
        base = f"opentaxii-backup-{stamp_now()}"
        stage = f"{self.tmp}/backup/{base}"
        out = f"{c.BACKUP_DIR}/{base}.tar.gz"
        os.makedirs(f"{stage}/data", exist_ok=True)
        os.makedirs(c.BACKUP_DIR, exist_ok=True)
        # (path, name in the archive, with its content)
        entries = [(stage, base, False)]
        if os.path.isdir(c.CONF_DIR):
            entries.append((c.CONF_DIR, f"{base}/conf", True))
        entries.append((self.config_path, f"{base}/opentaxii-ctl.conf", True))
        if os.path.isdir(c.STATE_DIR):
            entries.append((c.STATE_DIR, f"{base}/state", True))
        entries.append((f"{stage}/data", f"{base}/data", False))
        if os.path.isdir(c.DATA_DIR):
            for name in sorted(os.listdir(c.DATA_DIR)):
                path = os.path.join(c.DATA_DIR, name)
                if name.endswith(".db"):
                    # Consistent copy even while the server writes.
                    copy = f"{stage}/data/{name}"
                    try:
                        sqlite_backup(path, copy)
                    except Exception as error:
                        self.die(f"cannot back up {path}: {error}")
                    entries.append((copy, f"{base}/data/{name}", True))
                else:
                    entries.append((path, f"{base}/data/{name}", True))
        if not c.AUTH_DB_URL.startswith("sqlite") or not c.DATA_DB_URL.startswith("sqlite"):
            self.warn("the databases are not SQLite files: back them up with the database tools (mysqldump, pg_dump)")
        descriptor = os.open(out, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(descriptor, "wb") as stream, tarfile.open(fileobj=stream, mode="w:gz") as tar:
            for path, name, recursive in entries:
                tar.add(path, arcname=name, recursive=recursive)
        os.chmod(out, 0o600)
        self.ok(f"backup: {out} ({human_size(os.path.getsize(out))})")
        self.info(f"restore: tar -xzf {out}, then copy conf/ to {c.CONF_DIR}, data/ to {c.DATA_DIR} "
                  f"and state/ to {c.STATE_DIR}")

    def cmd_backup(self, args):
        self.lock()
        self.make_backup()

    def remove_service(self):
        c = self.cfg
        name = c.SERVICE_NAME
        self.step("remove service")
        if os.path.isfile(c.UNIT_FILE) or succeeds("systemctl", "cat", name):
            if self.try_run("systemctl", "disable", "--now", name):
                self.warn(f"could not stop {name} cleanly (see the log)")
            if os.path.lexists(c.UNIT_FILE):
                os.remove(c.UNIT_FILE)
            self.run("systemctl daemon-reload", "systemctl", "daemon-reload")
            succeeds("systemctl", "reset-failed", name)
            self.ok(f"service {name} stopped and removed")
        else:
            self.ok(f"no {name} service")

    def cmd_uninstall(self, args):
        c = self.cfg
        self.lock()
        self.remove_service()
        self.step("remove files")
        self.safe_rm(c.INSTALL_DIR)
        self.info(f"kept: {c.CONF_DIR} (configuration, TLS), {c.DATA_DIR} (data), user {c.SERVICE_USER}")
        if not c.CLIENT_VENV.startswith(c.INSTALL_DIR + "/"):
            self.info(f"kept the TAXII client {c.CLIENT_VENV} (outside {c.INSTALL_DIR})")
        self.info(f"'{self.me} install' reinstalls with the same data; '{self.me} purge' removes everything")

    def purge(self, backup):
        c = self.cfg
        self.lock()
        self.warn(f"purge deletes: service {c.SERVICE_NAME}, {c.INSTALL_DIR}, {c.CONF_DIR} (configuration and "
                  f"TLS key), {c.DATA_DIR} (all accounts, collections and objects), {c.STATE_DIR} "
                  f"(sync watermarks), user {c.SERVICE_USER}")
        if not backup:
            self.warn("--no-backup: nothing will be kept")
        self.confirm("This cannot be undone.", "purge")
        if backup and (os.path.isdir(c.DATA_DIR) or os.path.isdir(c.CONF_DIR)):
            self.make_backup()
        self.remove_service()
        self.step("remove files")
        for path in (c.INSTALL_DIR, c.CONF_DIR, c.DATA_DIR, c.STATE_DIR):
            self.safe_rm(path)
        if user_exists(c.SERVICE_USER):
            self.run(f"delete user {c.SERVICE_USER}", "userdel", c.SERVICE_USER)
        if not c.AUTH_DB_URL.startswith("sqlite") or not c.DATA_DB_URL.startswith("sqlite"):
            self.warn(f"the external databases were not dropped: {self.redact(f'{c.AUTH_DB_URL} {c.DATA_DB_URL}')}")
        if os.path.exists("/tmp/auth.db") or os.path.exists("/tmp/data.db"):
            self.info("/tmp/auth.db and /tmp/data.db are OpenTAXII defaults from commands run without "
                      "OPENTAXII_CONFIG; delete them by hand if unused")
        self.info(f"kept: the run logs in {c.LOG_DIR} and {self.config_path}")
        if not c.CLIENT_VENV.startswith(c.INSTALL_DIR + "/") and os.path.isdir(c.CLIENT_VENV):
            self.info(f"kept the TAXII client {c.CLIENT_VENV} (outside {c.INSTALL_DIR}): delete it by hand if unused")

    def cmd_purge(self, args):
        self.purge(backup=not args.no_backup)

    def cmd_reinstall(self, args):
        self.lock()
        self.need_side("local")
        if args.purge:
            self.purge(backup=not args.no_backup)
        else:
            self.remove_service()
            self.step("remove files")
            self.safe_rm(self.cfg.INSTALL_DIR)
        self.install(args.force)

    def cmd_config(self, args):
        print("\n".join(self.config_lines()))

    # -- Support report ------------------------------------------------------

    def cmd_report(self, args):
        c = self.cfg
        out = f"{c.LOG_DIR}/report-{stamp_now()}.txt"
        self.step("report")
        self.info("running a full check for the report")
        check = subprocess.run([sys.executable, self.script_path, "-c", self.config_path, "check", "all"],
                               stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                               text=True, errors="replace").stdout
        parts = []

        def add(text):
            parts.append(text if text.endswith("\n") else text + "\n")

        def section(title):
            add(f"\n===== {title} =====")

        def capture(*cmd):
            """Output and exit code of CMD, never fails."""
            add(f"$ {' '.join(cmd)}")
            try:
                proc = subprocess.run(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                      stderr=subprocess.STDOUT, text=True, errors="replace")
                text, rc = proc.stdout, proc.returncode
            except OSError as error:
                text, rc = f"{cmd[0]}: {error.strerror}", 127
            if text:
                add(text)
            if rc:
                add(f"(exit code {rc})")

        def read(path):
            try:
                with open(path, errors="replace") as stream:
                    return stream.read()
            except OSError as error:
                return f"{path}: {error.strerror}"

        section("opentaxii-ctl report")
        add(f"date: {datetime.datetime.now().astimezone().isoformat(timespec='seconds')}")
        add(f"script: {self.script_path}, version {CTL_VERSION}, sha256 {file_sha256(self.script_path)[:16]}")
        add(f"config: {self.config_path}")

        section("system")
        capture("cat", "/etc/os-release")
        capture("uname", "-a")
        capture("systemd-detect-virt")
        capture("nproc")
        capture("free", "-m")
        capture("df", "-h", os.path.dirname(c.INSTALL_DIR), os.path.dirname(c.DATA_DIR), "/tmp")
        capture("python3", "--version")
        capture("curl", "--version")
        capture("openssl", "version")
        add(f"python {sys.version.split()[0]} ({sys.executable}) runs this script")
        capture("ss", "-ltnp")
        proxies = [f"{key}={value}" for key, value in sorted(os.environ.items())
                   if re.fullmatch(r"(https?|no)_proxy", key, re.IGNORECASE)]
        add("\n".join(proxies) or "(no proxy variables)")

        section("effective configuration")
        add("\n".join(self.config_lines()))

        section(f"configuration file {self.config_path}")
        add(read(self.config_path))

        section("installation")
        capture("ls", "-la", c.INSTALL_DIR, c.CONF_DIR, f"{c.CONF_DIR}/tls", c.DATA_DIR)
        capture("id", c.SERVICE_USER)
        if os.access(f"{c.VENV}/bin/pip", os.X_OK):
            capture(f"{c.VENV}/bin/python", "--version")
            capture(f"{c.VENV}/bin/pip", "list", "--disable-pip-version-check")
        section(f"TAXII client (TAXII_CLIENT={c.TAXII_CLIENT}, this run: {self.client_mode})")
        if os.access(f"{c.CLIENT_VENV}/bin/pip", os.X_OK):
            capture(f"{c.CLIENT_VENV}/bin/python", "--version")
            capture(f"{c.CLIENT_VENV}/bin/pip", "list", "--disable-pip-version-check")
        else:
            add(f"no virtualenv in {c.CLIENT_VENV}")
        section(c.UNIT_FILE)
        capture("cat", c.UNIT_FILE)
        section(c.SERVER_YML)
        capture("cat", c.SERVER_YML)
        section("TLS certificate")
        if os.path.isfile(c.TLS_CERT):
            capture("openssl", "x509", "-noout", "-subject", "-issuer", "-dates", "-ext", "subjectAltName",
                    "-in", c.TLS_CERT)
        else:
            add(f"no {c.TLS_CERT}")
        capture("ls", "-la", "/tmp/auth.db", "/tmp/data.db")

        section(f"transfer state ({c.STATE_DIR})")
        capture("ls", "-la", c.STATE_DIR)
        for path in sorted(glob.glob(f"{c.STATE_DIR}/watermark-*")):
            if os.path.isfile(path):
                add(f"--- {path}")
                add(read(path))
        for path in sorted(glob.glob(f"{c.STATE_DIR}/refused-*")):
            if os.path.isfile(path):
                add(f"--- {path}: {len(read(path).splitlines())} refused objects")

        section("service")
        capture("systemctl", "status", "--no-pager", "-l", "-n", "0", c.SERVICE_NAME)
        capture("systemctl", "show", "-p", "ActiveState,SubState,Result,ExecMainStatus,NRestarts,ActiveEnterTimestamp",
                c.SERVICE_NAME)
        section("journal (last 300 lines)")
        capture("journalctl", "-u", c.SERVICE_NAME, "-n", "300", "--no-pager", "-o", "short-iso")

        section("live check")
        add(check)

        section("recent runs")
        logs = [path for path in self.run_logs() if not path.endswith("-report.log")][:6]
        for path in logs:
            add(f"\n----- {path} -----")
            add(last_lines(read(path), 600))
            trace = path.removesuffix(".log") + ".trace"
            if os.path.isfile(trace):
                add(f"\n----- {trace} (last 400 lines) -----")
                add(last_lines(read(trace), 400))

        report = self.redact_stream("".join(parts)) + "\n"
        descriptor = os.open(out, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(descriptor, "w") as stream:
            stream.write(report)
        self.ok(f"report: {out} ({human_size(len(report.encode()))})")
        self.info("secrets from the config are replaced by ***; skim it before sending")

    # -- Main ----------------------------------------------------------------

    def main(self, options):
        """Run the command of OPTIONS. Returns the exit code."""
        def terminated(signum, frame):
            raise SystemExit(143)

        signal.signal(signal.SIGTERM, terminated)
        rc = 0
        try:
            self.load_config()
            if self.command not in ("config", "logs"):
                self.init_run()
            getattr(self, "cmd_" + self.command.replace("-", "_"))(options)
        except SystemExit as exc:
            rc = exit_code(exc.code)
        except KeyboardInterrupt:
            rc = 130
        except Exception as exc:
            self.on_error(exc)
            rc = 1
        self.finish(rc)
        return rc


def nonempty(path):
    return bool(path) and os.path.isfile(path) and os.path.getsize(path) > 0


def read_fields(text, count):
    """Like the shell's read: COUNT fields of the first line of TEXT, the
    last one taking the rest of the line; "" for missing fields."""
    line = text.split("\n", 1)[0]
    fields = line.split(None, count - 1)
    if fields:
        fields[-1] = fields[-1].strip()
    return fields + [""] * (count - len(fields))


def sqlite_backup(source, target):
    import sqlite3

    src = sqlite3.connect(f"file:{source}?mode=ro", uri=True)
    try:
        dst = sqlite3.connect(target)
        try:
            src.backup(dst)
        finally:
            dst.close()
    finally:
        src.close()


def exit_code(code):
    """SystemExit.code -> exit status."""
    if code is None:
        return 0
    if isinstance(code, int):
        return code
    print(code, file=sys.stderr)
    return 1


# ---------------------------------------------------------------------------
# Command line
# ---------------------------------------------------------------------------

USAGE = """\
opentaxii-ctl {version} - install, check and feed an OpenTAXII (TAXII 2.1) server

Usage: {prog} [options] COMMAND [arguments]
       {prog} COMMAND -h       options of one command

Options (before or after the command):
  -c, --config FILE   configuration (default: opentaxii-ctl.conf next to the
                      script, or $OPENTAXII_CTL_CONFIG)
  -v, --verbose       show the output of apt, pip, systemctl and HTTP details
  -d, --debug         also write a call trace and HTTP headers next to the log
  -y, --yes           do not ask for confirmation
      --curl          send TAXII requests with curl instead of the TAXII client
  -h, --help          this help

Install and set up:
  install [--force]        packages, virtualenv, TLS, server config, systemd
                           service, then account, API root and collection from
                           the config. Rerun it after changing the config.
                           --force reinstalls the OpenTAXII package.
  install-client           only the TAXII client (misp-cabby) in CLIENT_VENV
  setup                    only (re)create the account, API root and collection;
                           stores LOCAL_PASSWORD on the server
  collection-add [TITLE] [DESCRIPTION] [--id UUID] [--alias A] [--public] [--public-write]
                           add a local collection (defaults: LOCAL_COLLECTION_*)

Check and inspect:
  check [local|remote|all]        service, TLS, credentials and collection access
  status                          service, versions, collections, object counts
  collections [local|remote|all]  list collections
  config                          effective configuration, secrets hidden
  logs [LINES] [-f]               server journal

Move objects (SRC and DST are local or remote):
  sync [OPTIONS]                  copy remote local
  copy SRC DST [OPTIONS]          read SRC page by page, push each page to DST
  pull SRC [FILE] [OPTIONS]       save SRC as JSON lines, one envelope per page
                                  (FILE omitted or -: standard output)
  push DST FILE [--batch N] [--start N] [--strict]
                                  push a JSON file (envelope, bundle, object
                                  list) or JSON lines, N objects per request
  OPTIONS for sync, copy and pull:
    --limit N            objects per page (default: PAGE_LIMIT, else the server's)
    --added-after TIME   only objects added after TIME (2026-01-31T00:00:00Z)
    --match FIELD=VALUE  TAXII filter, repeatable: --match type=indicator
    --next TOKEN         start at this page (failed runs print the command)
    --max-pages N        stop after N pages
  OPTIONS for sync and copy only:
    --full               read every object, not only those added since the
                         last complete run
    --skip-refused       leave out objects the destination refused in an
                         earlier run (default: SKIP_REFUSED in the config)
    --retry-refused      send them again
    --precheck           ask the destination which objects it already has
                         (manifest) and send only the others; TAXII client only
  sync and copy are incremental: after a run that read every page, they save
  the latest date_added seen (watermark, in STATE_DIR) and the next run asks
  only for objects added after it. One watermark per source collection,
  destination collection and set of --match filters.
  When a server refuses a page because of invalid objects, sync, copy and
  push retry that page object by object, keep the refused objects in a
  -rejected.jsonl file next to the run log, and go on. --strict stops instead.

Service and removal:
  start | stop | restart
  backup                   configuration and databases to BACKUP_DIR
  uninstall                remove service and virtualenv; keep config, data, user
  reinstall [--purge] [--no-backup] [--force]
                           uninstall + install; --purge starts from scratch
  purge [--no-backup]      remove service, virtualenv, config, TLS, data and
                           user (backup first unless --no-backup)

Support:
  report                   bundle system info, config, service state, journal,
                           a live check and the recent run logs into one file,
                           secrets redacted

TAXII requests go through the TAXII client misp-cabby (TAXII_CLIENT=cabby).
When it fails without an answer from the server, the script repeats the
request with curl and shows what curl sees (TLS or connection error). curl
handles the requests itself with --curl, TAXII_CLIENT=curl, and for http://
URLs, which misp-cabby refuses.

Each run logs to LOG_DIR (default /var/log/opentaxii-ctl; latest.log is the
last run). On failure the script prints the failed step and command.
"""

ROOT_COMMANDS = ("install", "install-client", "setup", "uninstall", "purge", "reinstall", "start", "stop",
                 "restart", "backup", "collection-add", "status", "report", "logs")
GLOBAL_DEFAULTS = {"config": "", "verbose": False, "debug": False, "yes": False, "curl": False}
SIDES = ("local", "remote")


def build_parser(prog):
    # The global options are accepted before and after the command: the
    # top-level parser and every command parser know them. SUPPRESS keeps a
    # command parser from resetting what the top-level parser read.
    common = argparse.ArgumentParser(add_help=False)
    group = common.add_argument_group("global options")
    group.add_argument("-c", "--config", metavar="FILE", default=argparse.SUPPRESS,
                       help="configuration file (default: opentaxii-ctl.conf next to the script, "
                            "or $OPENTAXII_CTL_CONFIG)")
    group.add_argument("-v", "--verbose", action="store_true", default=argparse.SUPPRESS,
                       help="show the output of apt, pip, systemctl and HTTP details")
    group.add_argument("-d", "--debug", action="store_true", default=argparse.SUPPRESS,
                       help="also write a call trace and HTTP headers next to the log")
    group.add_argument("-y", "--yes", action="store_true", default=argparse.SUPPRESS,
                       help="do not ask for confirmation")
    group.add_argument("--curl", action="store_true", default=argparse.SUPPRESS,
                       help="send TAXII requests with curl instead of the TAXII client")

    pull = argparse.ArgumentParser(add_help=False)
    group = pull.add_argument_group("options for sync, copy and pull")
    group.add_argument("--limit", metavar="N", help="objects per page (default: PAGE_LIMIT, else the server's)")
    group.add_argument("--added-after", metavar="TIME", help="only objects added after TIME (2026-01-31T00:00:00Z)")
    group.add_argument("--match", metavar="FIELD=VALUE", action="append", default=[],
                       help="TAXII filter, repeatable: --match type=indicator")
    group.add_argument("--next", metavar="TOKEN", help="start at this page (failed runs print the command)")
    group.add_argument("--max-pages", metavar="N", default="0", help="stop after N pages")
    group.add_argument("--strict", action="store_true",
                       help="stop at the first page the destination refuses, instead of retrying it "
                            "object by object")

    copy = argparse.ArgumentParser(add_help=False)
    group = copy.add_argument_group("options for sync and copy only")
    group.add_argument("--full", action="store_true",
                       help="read every object, not only those added since the last complete run")
    group.add_argument("--skip-refused", dest="refused", action="store_const", const="--skip-refused",
                       help="leave out objects the destination refused in an earlier run "
                            "(default: SKIP_REFUSED in the config)")
    group.add_argument("--retry-refused", dest="refused", action="store_const", const="--retry-refused",
                       help="send them again")
    group.add_argument("--precheck", action="store_true",
                       help="ask the destination which objects it already has (manifest) and send only "
                            "the others; TAXII client only")

    parser = argparse.ArgumentParser(prog=prog, usage="%(prog)s [options] COMMAND [arguments]",
                                     add_help=False, parents=[common])
    parser.add_argument("-h", "--help", action="store_true")
    commands = parser.add_subparsers(dest="command", metavar="COMMAND")

    def command(name, description, parents=()):
        return commands.add_parser(name, prog=f"{prog} {name}", description=description, help=description,
                                   parents=[common, *parents])

    command("help", "this help")
    command("version", "version of the script")
    sub = command("install", "packages, virtualenv, TLS, server config, systemd service, then account, API root "
                             "and collection from the config; rerun it after changing the config")
    sub.add_argument("--force", action="store_true", help="reinstall the OpenTAXII package")
    command("install-client", "only the TAXII client (misp-cabby) in CLIENT_VENV")
    command("setup", "only (re)create the account, API root and collection; stores LOCAL_PASSWORD on the server")
    sub = command("collection-add", "add a local collection (defaults: LOCAL_COLLECTION_*)")
    sub.add_argument("title", nargs="?", metavar="TITLE")
    sub.add_argument("description", nargs="?", metavar="DESCRIPTION")
    sub.add_argument("--id", metavar="UUID", help="collection ID (default: random)")
    sub.add_argument("--alias", metavar="ALIAS")
    sub.add_argument("--public", action="store_true", help="anyone may read it")
    sub.add_argument("--public-write", action="store_true", help="anyone may write to it")

    sub = command("check", "service, TLS, credentials and collection access")
    sub.add_argument("what", nargs="?", choices=("local", "remote", "all"), default="all")
    command("status", "service, versions, collections, object counts")
    sub = command("collections", "list collections")
    sub.add_argument("what", nargs="?", choices=("local", "remote", "all"), default="all")
    command("config", "effective configuration, secrets hidden")
    sub = command("logs", "server journal")
    sub.add_argument("lines", nargs="?", metavar="LINES", help="number of lines (default: 100)")
    sub.add_argument("-f", "--follow", action="store_true", help="follow the journal")

    command("sync", "copy remote local", (pull, copy))
    sub = command("copy", "read SRC page by page, push each page to DST", (pull, copy))
    sub.add_argument("src", choices=SIDES, metavar="SRC", help="local or remote")
    sub.add_argument("dst", choices=SIDES, metavar="DST", help="local or remote")
    sub = command("pull", "save SRC as JSON lines, one envelope per page", (pull,))
    sub.add_argument("src", choices=SIDES, metavar="SRC", help="local or remote")
    sub.add_argument("file", nargs="?", metavar="FILE", help="output file (omitted or -: standard output)")
    sub = command("push", "push a JSON file (envelope, bundle, object list) or JSON lines")
    sub.add_argument("dst", choices=SIDES, metavar="DST", help="local or remote")
    sub.add_argument("file", metavar="FILE")
    sub.add_argument("--batch", metavar="N", help="objects per request (default: PUSH_BATCH)")
    sub.add_argument("--start", metavar="N", default="1", help="start at this batch")
    sub.add_argument("--strict", action="store_true",
                     help="stop at the first batch the destination refuses, instead of retrying it "
                          "object by object")

    command("start", "start the service")
    command("stop", "stop the service")
    command("restart", "restart the service")
    command("backup", "configuration and databases to BACKUP_DIR")
    command("uninstall", "remove service and virtualenv; keep config, data, user")
    sub = command("reinstall", "uninstall + install")
    sub.add_argument("--purge", action="store_true", help="start from scratch: purge first")
    sub.add_argument("--no-backup", action="store_true", help="with --purge: no backup first")
    sub.add_argument("--force", action="store_true", help="reinstall the OpenTAXII package")
    sub = command("purge", "remove service, virtualenv, config, TLS, data and user")
    sub.add_argument("--no-backup", action="store_true", help="do not back up first")
    command("report", "bundle system info, config, service state, journal, a live check and the recent run "
                      "logs into one file, secrets redacted")
    return parser


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["_client"]:
        client_main(argv[1:])
        return 0
    if argv[:1] == ["_server"]:
        server_main(argv[1:])
        return 0
    prog = os.path.basename(sys.argv[0])
    options = build_parser(prog).parse_args(argv)
    for name, default in GLOBAL_DEFAULTS.items():
        if not hasattr(options, name):
            setattr(options, name, default)
    if options.help or options.command in (None, "help"):
        print(USAGE.format(version=CTL_VERSION, prog=prog), end="")
        return 0
    if options.command == "version":
        print(f"opentaxii-ctl {CTL_VERSION}")
        return 0
    ctl = Ctl(options)
    if options.command in ROOT_COMMANDS and os.geteuid() != 0:
        ctl.usage_error(f"'{options.command}' must run as root")
    return ctl.main(options)


if __name__ == "__main__":
    sys.exit(main())
