#!/usr/bin/env python3
"""opentaxii-ctl - install, check, feed and remove an OpenTAXII (TAXII 2.1)
server on one Debian/Ubuntu machine running systemd (LXC container or VM).

Settings come from a configuration file: opentaxii-ctl.conf next to this
script, $OPENTAXII_CTL_CONFIG, or -c FILE. Run "opentaxii-ctl.py help".

Every run writes a log file in LOG_DIR. When something fails, the script
prints the step and the command that failed, and a hint when the cause is
recognised. "opentaxii-ctl.py report" bundles logs and diagnostics with
secrets redacted.

Standard library only, Python 3.11 or later. setup-env.sh sets up the one
Python environment of the server and the script, INSTALL_DIR/venv, with uv;
venv/ next to this script links to it, and the script runs with its Python
when it exists. The same file also runs as two helpers, which the script
starts itself, both with that environment:
- "_client": TAXII 2.1 requests made with misp-cabby;
- "_server": account, API root and collection changes made with OpenTAXII,
  as the service user.

Adding a command: write a cmd_NAME method of Ctl (dashes in NAME become
underscores) and add its parser to build_parser(), which also writes the
"help" text.
"""

import argparse
import builtins
import collections
import dataclasses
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
import textwrap
import time
import traceback
import typing
import urllib.parse
import uuid

CTL_VERSION = "0.1.0"
# The link next to the script to the Python environment setup-env.sh makes
# (INSTALL_DIR/venv): its Python runs the script, and its misp-cabby makes the
# TAXII requests ("_client").
ENV_NAME = "venv"
SETUP_ENV = "setup-env.sh"
# The packages of a Python environment, for "report": the environments of uv
# have no pip.
LIST_PACKAGES = ("import sys, importlib.metadata as m; print(sys.executable, 'Python', sys.version.split()[0]); "
                 "print(*sorted(f\"{d.metadata['Name']} {d.version}\" for d in m.distributions()), sep='\\n')")
TAXII_MT = "application/taxii+json;version=2.1"
GENERATOR = "opentaxii-ctl.py"
POSITIVE = re.compile(r"[1-9][0-9]*")

if sys.stderr.isatty() and not os.environ.get("NO_COLOR"):
    C_RED, C_GREEN, C_YELLOW = "\033[31m", "\033[32m", "\033[33m"
    C_BOLD, C_DIM, C_OFF = "\033[1m", "\033[2m", "\033[0m"
else:
    C_RED = C_GREEN = C_YELLOW = C_BOLD = C_DIM = C_OFF = ""


class UsageError(Exception):
    """A wrong command line: the run stops with exit code 2."""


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
# Resources below an API root URL. "discovery" is below the server URL.
RESOURCE_PATHS = {
    "apiroot": "",
    "collections": "collections/",
    "collection": "collections/{collection_id}/",
    "objects1": "collections/{collection_id}/objects/",  # with limit=1
}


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


def resource_url(root_url, kind, collection_id=""):
    """URL of the KIND resource (see RESOURCE_PATHS) of an API root."""
    return root_url + RESOURCE_PATHS[kind].format(collection_id=collection_id)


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


class CollectionInfo(typing.NamedTuple):
    """A collection resource: what the account may do with it."""

    id: str
    can_read: bool
    can_write: bool
    title: str

    @classmethod
    def from_resource(cls, item):
        return cls(
            str(item.get("id") or "-"),
            bool(item.get("can_read")),
            bool(item.get("can_write")),
            str(item.get("title") or ""),
        )

    def row(self):
        """(id, yes or no, yes or no, title): the columns the script prints."""
        return self.id, yes_no(self.can_read), yes_no(self.can_write), self.title


def parse_discovery(raw):
    """(default API root or "-", API roots) of a discovery answer."""
    data = load_object(raw)
    return str(data.get("default") or "-"), [str(root) for root in data.get("api_roots") or []]


def parse_apiroot(raw):
    """(max_content_length or "-", title) of an API root answer."""
    data = load_object(raw)
    return str(data.get("max_content_length") or "-"), str(data.get("title") or "")


def parse_collections(raw):
    return [CollectionInfo.from_resource(item) for item in load_object(raw).get("collections") or []]


def parse_collection(raw):
    return CollectionInfo.from_resource(load_object(raw))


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


@dataclasses.dataclass
class TaxiiStatus:
    """A TAXII status resource: what the server did with one envelope."""

    status: str
    ok: int
    failed: int
    pending: int
    id: str
    failures: dict  # object ID -> the server's message

    @classmethod
    def from_resource(cls, data):
        """Raises ValueError or TypeError when DATA is not a status."""
        failures = {}
        for failure in data.get("failures") or []:
            if isinstance(failure, dict):
                failures[str(failure.get("id") or "-")] = clean(failure.get("message") or "")
        return cls(
            status=str(data.get("status") or "-"),
            ok=int(data.get("success_count") or 0),
            failed=int(data.get("failure_count") or 0),
            pending=int(data.get("pending_count") or 0),
            id=str(data.get("id") or "-"),
            failures=failures,
        )


def parse_status(raw):
    """A TAXII status resource. Raises TaxiiError, ValueError or TypeError
    when RAW is not one."""
    return TaxiiStatus.from_resource(load_object(raw))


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
    refused object is not in the index: it is pushed again. Without a PATH,
    nothing is kept."""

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
        # An id may hold characters UTF-8 cannot encode: a JSON escape like
        # \ud800 decodes to a lone surrogate.
        with open(self.path, "a", errors="backslashreplace") as stream:
            stream.write("\t".join(key + (self.entries[key],)) + "\n")

    def record(self, objects, status):
        """After a 2xx answer: the objects the TaxiiStatus lists as failures
        join the index, the others leave it."""
        for obj in objects:
            if str(obj.get("id")) in status.failures:
                self.add(obj, status.failures[str(obj.get("id"))])
        self.forget([obj for obj in objects if str(obj.get("id")) not in status.failures])

    def forget(self, objects):
        """Accepted objects leave the index. Returns how many did."""
        gone = {key for key in map(object_key, objects) if key in self.entries}
        if not gone:
            return 0
        for key in gone:
            del self.entries[key]
        with open(self.path + ".tmp", "w", errors="backslashreplace") as stream:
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
# Moving objects (used by the script with curl, and by the "_client" helper
# with misp-cabby)
#
# A transfer (TransferJob) reads the pages of a source collection and pushes
# each one to a destination collection (copy, sync) or writes it to a file
# (pull), or pushes the objects of a file (push). run_transfer() does it the
# same way over both transports. Each transport gives a collection endpoint:
#   name                          local or remote
#   pages(options, report)        its pages of objects (Page), one request
#                                 per page; a failed request ends the run
#   add(objects, what, refusable) POST one envelope -> TaxiiStatus, or None
#                                 when the answer is not a status; raises
#                                 Refusal for HTTP 400 or 422 if REFUSABLE,
#                                 else ends the run, like other failures
#   present(objects, what)        (id, version) pairs the collection already
#                                 holds (--precheck); raises Refusal
# The report receives the progress: info, ok, warn and detail (messages),
# resume and continue_with (arguments to add to the command that goes on),
# rejects (the file of refused objects) and totals (TransferStats).
# ---------------------------------------------------------------------------


class Page(typing.NamedTuple):
    """One page of objects as a source served it."""

    objects: list
    more: bool
    next: str  # "" when the server sent no next token
    seconds: float
    size: int
    date_added_last: str  # X-TAXII-Date-Added-Last, "" when missing
    date: str  # the server's Date header


@dataclasses.dataclass
class TransferStats:
    """Counts of one transfer, and what the next watermark needs."""

    pages: int = 0
    read: int = 0
    ok: int = 0
    failed: int = 0
    pending: int = 0
    skipped: int = 0
    present: int = 0
    complete: bool = False  # the last page was read
    newest: str = ""  # latest X-TAXII-Date-Added-Last
    first_date: str = ""  # Date header of the first page

    def page_read(self, page):
        self.pages += 1
        self.read += len(page.objects)
        stamp = parse_stamp(page.date_added_last)
        if stamp and (not self.newest or stamp > parse_stamp(self.newest)):
            self.newest = format_stamp(stamp)
        if not self.first_date:
            self.first_date = page.date


class Refusal(Exception):
    """The server refused a request with HTTP 400 or 422: for an envelope,
    because of an invalid object."""

    def __init__(self, code, message):
        super().__init__(f"HTTP {code}: {message}")
        self.code = code
        self.message = message


class CollectionRef(typing.NamedTuple):
    """Where a collection is: side (local or remote), API root URL and ID."""

    side: str
    root_url: str
    collection_id: str

    @property
    def url(self):
        return resource_url(self.root_url, "collection", self.collection_id)


@dataclasses.dataclass
class PullOptions:
    """Options of sync, copy and pull, checked (push uses strict only)."""

    limit: str = ""
    added_after: str = ""
    next: str = ""
    max_pages: int = 0
    match: list = dataclasses.field(default_factory=list)
    strict: bool = False
    full: bool = False
    precheck: bool = False
    refused: str = ""  # --skip-refused, --retry-refused, or "": SKIP_REFUSED

    @classmethod
    def from_args(cls, args, page_limit):
        """The options of ARGS (argparse); PAGE_LIMIT when there is no
        --limit. Raises UsageError."""
        options = cls(
            limit=page_limit if args.limit is None else args.limit,
            next=decode_token(args.next or ""),
            match=list(args.match),
            strict=args.strict,
            full=getattr(args, "full", False),
            precheck=getattr(args, "precheck", False),
            refused=getattr(args, "refused", None) or "",
        )
        if options.limit and not POSITIVE.fullmatch(options.limit):
            raise UsageError("--limit must be a positive number")
        if not re.fullmatch(r"[0-9]+", args.max_pages):
            raise UsageError("--max-pages must be a number")
        options.max_pages = int(args.max_pages)
        for match in options.match:
            if "=" not in match:
                raise UsageError("--match needs FIELD=VALUE, e.g. type=indicator")
        if args.added_after:
            stamp = parse_stamp(args.added_after)
            if stamp is None:
                raise UsageError("--added-after needs a timestamp such as 2026-01-31T00:00:00Z")
            options.added_after = format_stamp(stamp)
        if options.full and options.added_after:
            raise UsageError("--full and --added-after exclude each other")
        return options

    def skip_refused(self, setting):
        """Leave out the objects refused before: --skip-refused or
        --retry-refused, else SETTING (SKIP_REFUSED)."""
        if self.refused:
            return self.refused == "--skip-refused"
        return is_yes(setting)

    def filters(self):
        """--match as {field: [values]}."""
        filters = {}
        for match in self.match:
            field, _, value = match.partition("=")
            filters.setdefault(field, []).append(value)
        return filters

    def query(self, token, limit=None):
        """NAME=VALUE parameters of the request for the page after TOKEN, with
        LIMIT objects instead of --limit when given (a page retry)."""
        query = []
        limit = limit or self.limit
        if limit:
            query.append(f"limit={limit}")
        if self.added_after:
            query.append(f"added_after={self.added_after}")
        for match in self.match:
            field, _, value = match.partition("=")
            query.append(f"match[{field}]={value}")
        if token:
            query.append(f"next={token}")
        return query

    def resume_args(self, page_limit):
        """These options on the command line that resumes the run."""
        text = ""
        if self.limit and self.limit != page_limit:
            text += f" --limit {self.limit}"
        if self.added_after:
            text += f" --added-after {shlex.quote(self.added_after)}"
        for match in self.match:
            text += f" --match {shlex.quote(match)}"
        if self.full:
            text += " --full"
        if self.refused:
            text += f" {self.refused}"
        if self.precheck:
            text += " --precheck"
        return text


@dataclasses.dataclass
class TransferJob:
    """One transfer, as the script runs it with curl or hands it to the
    "_client" helper (as JSON)."""

    options: PullOptions
    source: typing.Optional[CollectionRef] = None  # None: push FILE
    destination: typing.Optional[CollectionRef] = None  # None: pull
    file: str = ""
    batch: int = 500
    start: int = 1
    out: str = ""  # pull: append to this file,
    out_fd: int = -1  # or write to this file descriptor
    rejects: str = ""  # the objects the destination refused go there
    refused: str = ""  # index of refused objects (Refused)
    skip_refused: bool = False

    def to_json(self):
        return json.dumps(dataclasses.asdict(self))

    @classmethod
    def from_json(cls, text):
        data = json.loads(text)
        data["options"] = PullOptions(**data["options"])
        for key in ("source", "destination"):
            if data[key]:
                data[key] = CollectionRef(*data[key])
        return cls(**data)


# A page with no answer within HTTP_TIMEOUT, or HTTP 502, 503 or 504 from a
# proxy, is asked for again (same 'next' token) up to PAGE_RETRIES times. These
# failures come and go: a server failing for a moment or restarting, a page
# the server was too slow to load, or a kept-alive connection a firewall
# dropped. The pause (seconds) before each retry depends on the failure:
# - HTTP 502 and 503, the server is down: SERVER_DOWN_PAUSES, about 15 minutes
#   in all, time for the server to restart;
# - HTTP 504 and no answer in time, the page was too slow: SLOW_PAGE_PAUSES.
#   The failed request itself waited minutes, so the retry can follow at once.
# Each retry also asks for 20% fewer objects (retry_limit), in case the page
# was too slow to load; the next page goes back to the full limit.
PROXY_ERRORS = {502: "bad gateway", 503: "service unavailable", 504: "gateway timeout"}
SERVER_DOWN_PAUSES = (30, 60, 120, 240, 480)
SLOW_PAGE_PAUSES = (0, 2, 4, 8, 16)
PAGE_RETRIES = len(SERVER_DOWN_PAUSES)


def proxy_retry(code):
    """retry_reason for a page answered with HTTP CODE, in PROXY_ERRORS."""
    return f"HTTP {code} ({PROXY_ERRORS[code]})", SLOW_PAGE_PAUSES if code == 504 else SERVER_DOWN_PAUSES


def retry_limit(limit, retry):
    """The page size for RETRY (0: first try) of a page of LIMIT objects: LIMIT
    less 20% of it (rounded up) per retry, never under 10% of it (rounded up,
    so at least 1): 100 gives 80, 60, 40, 20, 10. LIMIT as given (int or
    str); "" or None (the server's default) stays as is."""
    if not limit:
        return limit
    limit = int(limit)
    return max((limit + 9) // 10, limit - retry * ((limit + 4) // 5))


def page_retry_warning(number, source, why, retry, limit, pause):
    """RETRY: 1 for the first time the page is asked for again, with LIMIT
    objects (retry_limit), after PAUSE seconds."""
    when = f"in {pause}s" if pause else "now"
    smaller = f" with limit {limit}" if limit else ""
    return f"page {number}: {why} from {source}: asking again {when}{smaller} ({retry}/{PAGE_RETRIES})"


def decode_token(token):
    """TOKEN without percent-encoding. A token copied from a request URL has
    = as %3D, or as %253D when that URL already held an encoded token: the
    request would encode it once more. OpenTAXII and OpenCTI send base64
    tokens, which never hold %."""
    while (decoded := urllib.parse.unquote(token)) != token:
        token = decoded
    return token


def resume_next(token):
    """The option that resumes a transfer at the page of TOKEN."""
    return f"--next {shlex.quote(token)}" if token else ""


def read_pages(pages, source, options, stats, report, deliver):
    """DELIVER(objects, label) each page of PAGES, read from the SOURCE
    collection, until the last one or --max-pages."""
    token = options.next
    report.resume(resume_next(token))
    for number, page in enumerate(pages, 1):
        stats.page_read(page)
        summary = type_summary(page.objects)
        report.info(f"page {number}: {len(page.objects)} objects from {source} in {secs(page.seconds)} "
                    f"({human_size(page.size)})" + (f": {summary}" if summary else ""))
        report.detail(f"page {number}: more={yes_no(page.more)} next={page.next or '-'}")
        if page.objects:
            deliver(page.objects, f"page {number}")
        report.totals(stats)
        if not page.more:
            stats.complete = True
            break
        token = page.next
        if options.max_pages and number >= options.max_pages:
            report.info(f"stopping after {number} pages (--max-pages)")
            if token:
                report.continue_with(resume_next(token))
            break
        report.resume(resume_next(token))
    report.resume("")


def push_batches(objects, job, pusher, stats, report):
    """Push OBJECTS in batches of job.batch, from batch job.start on."""
    chunks = batches(objects, job.batch)
    for number, chunk in enumerate(chunks, 1):
        if number < job.start:
            continue
        report.resume(f"--start {number}")
        stats.pages = number
        stats.read += len(chunk)
        pusher.push(chunk, f"batch {number}/{len(chunks)}")
        report.totals(stats)
    report.resume("")


class Pusher:
    """Pushes envelopes to a destination collection endpoint. Leaves out the
    objects it refused in earlier runs (--skip-refused) and those it already
    holds (--precheck). When it refuses a whole envelope, pushes the objects
    one by one to find the invalid ones (unless --strict), and keeps those in
    the rejects file and the index of refused objects."""

    def __init__(self, destination, job, stats, report):
        self.destination = destination
        self.name = destination.name
        self.stats = stats
        self.report = report
        self.strict = job.options.strict
        self.precheck = job.options.precheck
        self.skip_refused = job.skip_refused
        self.rejects = job.rejects
        self.refused = Refused(job.refused)

    def push(self, objects, label):
        if self.skip_refused:
            objects, known = self.refused.split(objects)
            if known:
                self.stats.skipped += len(known)
                self.report.info(f"{label}: skipped {len(known)} objects {self.name} refused in an earlier run")
        if self.precheck and objects:
            objects = self.drop_present(objects, label)
        if not objects:
            return
        started = time.monotonic()
        try:
            status = self.destination.add(objects, f"{label}: push to {self.name}", refusable=not self.strict)
        except Refusal as refusal:
            self.report.warn(f"{label}: {self.name} refused the page with HTTP {refusal.code}: {refusal.message}")
            self.isolate(objects, label)
            return
        if status is not None:
            self.record(label, objects, status)
            self.count(status, label, time.monotonic() - started)

    def drop_present(self, objects, label):
        """Leave out the (id, version) pairs the manifest of the destination
        already lists."""
        started = time.monotonic()
        try:
            present = self.destination.present(objects, f"{label}: pre-check on {self.name}")
        except Refusal as refusal:
            self.report.warn(f"{label}: pre-check: {self.name} answered HTTP {refusal.code} to the manifest "
                             "request: pushing without pre-check from now on")
            self.precheck = False
            return objects
        push = [obj for obj in objects if object_key(obj) not in present]
        self.stats.present += len(objects) - len(push)
        self.report.info(f"{label}: pre-check: {len(objects) - len(push)} of {len(objects)} objects already in "
                         f"{self.name} ({secs(time.monotonic() - started)})")
        return push

    def record(self, label, objects, status):
        """The objects STATUS lists as refused join the index of refused
        objects, the others leave it."""
        try:
            self.refused.record(objects, status)
        except OSError:
            self.report.warn(f"{label}: cannot update the list of refused objects {self.refused.path}")

    def count(self, status, label, seconds):
        stats = self.stats
        stats.ok += status.ok
        stats.failed += status.failed
        stats.pending += status.pending
        line = (f"{label}: {self.name} accepted {status.ok}, refused {status.failed}, pending {status.pending} "
                f"(status {status.status}, {secs(seconds)})")
        if status.failed:
            self.report.warn(line)
            for object_id, message in list(status.failures.items())[:20]:
                self.report.warn(f"  refused {object_id}: {message[:300]}")
        else:
            self.report.ok(line)
        self.report.detail(f"{label}: status id {status.id}")

    def isolate(self, objects, label):
        """The destination refused the whole envelope: push its objects one
        at a time, keep the refused ones."""
        self.report.warn(f"{label}: retrying its {len(objects)} objects one by one to find the invalid ones")
        accepted = refused = 0
        for obj in objects:
            try:
                status = self.destination.add([obj], f"{label}: push of one object to {self.name}", refusable=True)
            except Refusal as refusal:
                refused += 1
                self.stats.failed += 1
                self.keep_rejected(obj, refusal.message)
                continue
            if status is not None:
                self.record(label, [obj], status)
                accepted += status.ok
                self.stats.ok += status.ok
                self.stats.pending += status.pending
        self.report.warn(f"{label}: {self.name} accepted {accepted}, refused {refused} (saved to {self.rejects})")

    def keep_rejected(self, obj, message):
        """OBJ goes to the rejects file and the index of refused objects."""
        object_id = first_id([obj])
        self.report.warn(f"  refused {object_id}: {message}")
        with open(self.rejects, "a") as stream:
            stream.write(json.dumps({"objects": [obj]}) + "\n")
        self.report.rejects(self.rejects)
        try:
            self.refused.add(obj, message)
        except OSError:
            self.report.warn(f"  cannot add {object_id} to the list of refused objects {self.refused.path}")


def run_transfer(job, endpoint, stats, report):
    """Run JOB. ENDPOINT(CollectionRef) gives the endpoint of a collection;
    STATS and REPORT get the progress."""
    pusher = Pusher(endpoint(job.destination), job, stats, report) if job.destination else None
    if job.file:
        push_batches(read_objects(job.file), job, pusher, stats, report)
        return
    source = endpoint(job.source)
    pages = source.pages(job.options, report)
    if pusher is not None:
        read_pages(pages, source.name, job.options, stats, report, pusher.push)
        return
    if job.out_fd >= 0:
        stream = os.fdopen(job.out_fd, "w", closefd=False)
    else:
        stream = open(job.out, "a")
    with stream:
        def save(objects, label):
            stream.write(json.dumps({"objects": objects}) + "\n")
            stream.flush()

        read_pages(pages, source.name, job.options, stats, report, save)


# ---------------------------------------------------------------------------
# "_client" helper: TAXII 2.1 requests made with misp-cabby (cabby.client21),
# run with the Python environment of setup-env.sh.
#
#   _client CONFIG get PROFILE KIND ROOT_URL [COLLECTION_ID]
#       One resource as JSON on stdout. PROFILE: a side of CONFIG (local,
#       local-anon without credentials, remote). KIND: discovery, or one of
#       RESOURCE_PATHS (objects1: first page of one object).
#   _client CONFIG transfer JOB
#       Run the TransferJob in the file JOB. The progress goes to stdout as
#       events, one JSON list per line: [method of the report, arguments...],
#       then ["end"]; ["error"] when a request failed.
#
# When a request fails, the failed request is described as JSON in the
# config's error_file and the exit code is 3: the script explains it, and
# replays it with curl for the transport details when the server did not
# answer.
# ---------------------------------------------------------------------------

# Characters of match[id] values per manifest request: gunicorn refuses
# request lines over 4094 bytes.
PRECHECK_URL_BUDGET = 3000
# The report methods the events of the "_client" helper may call (totals
# gets a dict, the others text).
REPORT_EVENTS = ("info", "ok", "warn", "detail", "resume", "continue_with", "rejects", "totals")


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


class Events:
    """The report of the "_client" helper. During a transfer, every call is
    one JSON event on standard output, which the script replays onto its own
    report; otherwise messages go to standard error."""

    def __init__(self, as_json):
        self.as_json = as_json

    def send(self, name, *fields):
        if self.as_json:
            print(json.dumps([name, *fields]), flush=True)
        elif name in ("info", "ok", "warn", "detail"):
            print(fields[0], file=sys.stderr)

    def info(self, message):
        self.send("info", clean(message))

    def ok(self, message):
        self.send("ok", clean(message))

    def warn(self, message):
        self.send("warn", clean(message))

    def detail(self, message):
        self.send("detail", clean(message))

    def resume(self, args):
        self.send("resume", args)

    def continue_with(self, args):
        self.send("continue_with", args)

    def rejects(self, path):
        self.send("rejects", path)

    def totals(self, stats):
        self.send("totals", dataclasses.asdict(stats))


class ClientHelper:
    """The "_client" helper: a misp-cabby client per side of the
    configuration, and the description of a failed request for the script.
    Imports misp-cabby: only runs in the environment of setup-env.sh."""

    def __init__(self, config):
        import requests
        from cabby.client21 import Client21
        from cabby.exceptions import InvalidResponseError

        self.http_error = requests.HTTPError
        self.read_timeout = requests.ReadTimeout
        self.client_class = Client21
        self.invalid_response = InvalidResponseError
        self.failures = (requests.RequestException, InvalidResponseError, ValueError, OSError)
        self.config = config
        self.events = Events(as_json=False)
        self.last = {}
        self.sessions = []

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
        self.events.detail(f"cabby: {request.method} {url} -> HTTP {response.status_code} "
                           f"in {secs(response.elapsed.total_seconds())} ({human_size(self.last['size'])})")

    def retry_reason(self, exc):
        """What makes EXC a failure worth asking again for, and the pauses
        before the retries (SERVER_DOWN_PAUSES or SLOW_PAGE_PAUSES); "" if not."""
        if isinstance(exc, self.read_timeout):
            return f"no answer within {self.config['timeout']}s", SLOW_PAGE_PAUSES
        response = getattr(exc, "response", None)
        if isinstance(exc, self.http_error) and response is not None and response.status_code in PROXY_ERRORS:
            return proxy_retry(response.status_code)
        return "", ()

    def drop_connections(self):
        """Close the kept-alive connections: the next requests open new ones."""
        for session in self.sessions:
            session.close()

    def fail(self, exc, profile, op, method, url, collection_url=None):
        """Describe the failed request for the script, then exit 3."""
        response = getattr(exc, "response", None)
        request = getattr(exc, "request", None)
        record = {
            "side": profile,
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
        self.events.send("error", op)
        sys.exit(3)

    def client_for(self, profile):
        conf = self.config["sides"][profile]
        client = self.client_class(conf["discovery"], headers=conf.get("headers") or None,
                                   timeout=self.config["timeout"])
        client.set_auth(username=conf.get("username"), password=conf.get("password"),
                        ca_cert=conf.get("ca") or None)
        if conf.get("insecure"):
            import urllib3

            urllib3.disable_warnings()
            client.session.verify = False
        client.session.hooks["response"].append(self.remember)
        self.sessions.append(client.session)
        return client

    def api_root(self, profile, root_url, op):
        try:
            return self.client_for(profile).api_root(root_url)
        except self.failures as exc:
            self.fail(exc, profile, op, "GET", root_url)

    def get(self, profile, kind, root_url="", collection_id=""):
        if kind != "discovery" and kind not in RESOURCE_PATHS:
            sys.exit(f"unknown resource {kind}")
        url = root_url
        try:
            if kind == "discovery":
                client = self.client_for(profile)
                url = client.discovery_url
                data = client.discover()
            else:
                url = resource_url(root_url, kind, collection_id)
                root = self.client_for(profile).api_root(root_url)
                read = {
                    "apiroot": root.info,
                    "collections": root.get_collections,
                    "collection": lambda: root.get_collection(collection_id),
                    "objects1": lambda: next(iter(root.object_pages(collection_id, limit=1))),
                }
                data = read[kind]()
        except self.failures as exc:
            self.fail(exc, profile, f"get {kind}", "GET", url)
        json.dump(data, sys.stdout)

    def transfer(self, job_path):
        self.events = Events(as_json=True)
        with open(job_path) as stream:
            job = TransferJob.from_json(stream.read())
        stats = TransferStats()
        try:
            run_transfer(job, lambda ref: CabbyCollection(self, ref), stats, self.events)
        except TaxiiError as error:
            sys.exit(str(error))
        self.events.totals(stats)
        self.events.send("end")


class CabbyCollection:
    """A collection endpoint (see "Moving objects") reached with misp-cabby."""

    def __init__(self, helper, ref):
        self.helper = helper
        self.ref = ref
        self.name = ref.side
        self.root = helper.api_root(ref.side, ref.root_url, f"connect to {ref.side}")

    def fail(self, exc, what, method="POST", url=None):
        self.helper.fail(exc, self.ref.side, what, method, url or self.ref.url + "objects/", self.ref.url)

    def object_pages(self, options, token, limit=None):
        """misp-cabby's pages, from the page of TOKEN on, with LIMIT objects
        each instead of --limit when given (a page retry)."""
        limit = limit or options.limit
        return self.root.object_pages(
            self.ref.collection_id,
            limit=int(limit) if limit else None,
            match=options.filters() or None,
            next_token=token or None,
            # The script passes --added-after normalised by format_stamp: the
            # exact form misp-cabby accepts.
            added_after=options.added_after or None,
        )

    def pages(self, options, report):
        token = options.next
        pages = self.object_pages(options, token)
        number = retries = 0
        warned = False
        while True:
            started = time.monotonic()
            try:
                page = next(pages)
            except StopIteration:
                return
            except self.helper.failures as exc:
                why, pauses = self.helper.retry_reason(exc)
                # Without a 'next' token, only the first page can be asked for again.
                if why and retries < PAGE_RETRIES and (token or not number):
                    retries += 1
                    limit = retry_limit(options.limit, retries)
                    pause = pauses[retries - 1]
                    report.warn(page_retry_warning(number + 1, self.name, why, retries, limit, pause))
                    time.sleep(pause)
                    # On new connections: the timeout may come from a dead kept-alive one.
                    self.helper.drop_connections()
                    pages = self.object_pages(options, token, limit)
                    continue
                self.fail(exc, f"page {number + 1}: read from {self.name}", "GET")
            number += 1
            last = self.helper.last
            headers = last.get("headers") or {}
            more, token = bool(page.get("more")), page.get("next") or ""
            if retries and more and token:
                # misp-cabby keeps the retry's smaller limit for the pages after:
                # go on from this page's token with the full limit. (A server
                # paging without 'next' keeps it: only its first page is retried.)
                pages = self.object_pages(options, token)
            retries = 0
            yield Page(page.get("objects") or [], more, token, time.monotonic() - started, last.get("size", 0),
                       headers.get("X-TAXII-Date-Added-Last") or "", headers.get("Date") or "")
            if more and not token and not warned:
                warned = True
                report.warn(f"the {self.name} server pages with X-TAXII-Date-Added-Last instead of 'next': "
                            "an interrupted run cannot resume from the failed page")

    def add(self, objects, what, refusable):
        try:
            answer = self.root.add_objects(self.ref.collection_id, {"objects": objects})
            return TaxiiStatus.from_resource(answer)
        except self.helper.http_error as exc:
            code = exc.response.status_code if exc.response is not None else None
            if refusable and code in (400, 422):
                raise Refusal(code, error_message(exc.response.content)) from None
            self.fail(exc, what)
        except self.helper.failures as exc:
            self.fail(exc, what)

    def present(self, objects, what):
        present = set()
        try:
            for batch in id_batches(sorted({str(obj.get("id")) for obj in objects})):
                for page in self.root.manifest_pages(self.ref.collection_id, match={"id": batch, "version": "all"}):
                    for entry in page.get("objects") or []:
                        present.add((entry.get("id"), version_key(entry.get("version"))))
        except self.helper.http_error as exc:
            code = exc.response.status_code if exc.response is not None else "?"
            raise Refusal(code, error_message(exc.response.content) if exc.response is not None else "") from None
        except self.helper.failures as exc:
            self.fail(exc, what, "GET", self.ref.url + "manifest/")
        return present


def client_main(argv):
    """Entry point of the "_client" helper: CONFIG get|transfer ARGS..."""
    with open(argv[0]) as stream:
        helper = ClientHelper(json.load(stream))
    command, args = argv[1], argv[2:]
    if command == "get":
        helper.get(*args)
    elif command == "transfer":
        helper.transfer(*args)
    else:
        sys.exit(f"unknown command {command}")


# ---------------------------------------------------------------------------
# "_server" helper: runs with the Python environment as the service user,
# with OPENTAXII_CONFIG set. Reads the password from OTCTL_PASSWORD.
# ---------------------------------------------------------------------------


def taxii2_api(server):
    """The TAXII 2.1 persistence API of OpenTAXII's SERVER."""
    if server.servers.taxii2 is None:
        sys.exit("TAXII 2 is disabled in the server configuration")
    return server.servers.taxii2.persistence.api


def object_counts(api):
    """Objects per collection ID."""
    from opentaxii.persistence.sqldb import taxii2models
    from sqlalchemy import func

    model = taxii2models.STIXObject
    query = api.db.session.query(model.collection_id, func.count()).group_by(model.collection_id)
    return {str(collection_id): count for collection_id, count in query.all()}


def add_collection_with_id(api, collection_id, root_uuid, **fields):
    """A collection with the ID COLLECTION_ID. OpenTAXII's add_collection
    only makes random IDs: this writes the row itself."""
    from opentaxii.persistence.sqldb import taxii2models

    model = taxii2models.Collection
    session = api.db.session
    other = session.query(model).filter(model.id == uuid.UUID(collection_id)).one_or_none()
    if other is not None:
        sys.exit(f"collection {collection_id} already exists in API root {other.api_root_id}")
    collection = model(id=uuid.UUID(collection_id), api_root_id=root_uuid, **fields)
    session.add(collection)
    session.commit()
    return collection


def server_main(argv):
    """Entry point of the "_server" helper: COMMAND ARGS..."""
    from opentaxii.cli import app

    command, args = argv[0], argv[1:]
    server = app.taxii_server
    api = taxii2_api(server)
    password = os.environ.get("OTCTL_PASSWORD", "")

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
            counts = object_counts(api)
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
            fields = {
                "title": title,
                "description": description or None,
                "alias": alias or None,
                "is_public": is_yes(public),
                "is_public_write": is_yes(public_write),
            }
            if collection_id:
                created = add_collection_with_id(api, collection_id, root_uuid, **fields)
            else:
                created = api.add_collection(api_root_id=root_uuid, **fields)
            print(created.id, "created", title)

        else:
            sys.exit(f"unknown helper command {command}")


# ---------------------------------------------------------------------------
# Configuration file: shell syntax, KEY=value
# ---------------------------------------------------------------------------

CONFIG_DEFAULTS = {
    "TAXII_CLIENT": "cabby",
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
# Settings of earlier versions, ignored: setup-env.sh installs OpenTAXII from
# the checkout, with the versions of its uv.lock.
OBSOLETE_KEYS = ("OPENTAXII_VERSION", "OPENTAXII_PACKAGE", "GUNICORN_PACKAGE", "EXTRA_PIP_PACKAGES")
SECRET_KEYS = ("AUTH_SECRET", "LOCAL_PASSWORD", "REMOTE_TOKEN", "REMOTE_PASSWORD")
YES_NO_KEYS = ("TLS", "PUBLIC_DISCOVERY", "LOCAL_ROOT_PUBLIC", "LOCAL_COLLECTION_PUBLIC",
               "LOCAL_COLLECTION_PUBLIC_WRITE", "REMOTE_INSECURE", "SKIP_REFUSED")
NUMBER_KEYS = ("LISTEN_PORT", "WORKERS", "TIMEOUT", "MAX_CONTENT_LENGTH", "TLS_DAYS", "TOKEN_TTL",
               "PUSH_BATCH", "HTTP_TIMEOUT", "LOG_KEEP")
PATH_KEYS = ("INSTALL_DIR", "CONF_DIR", "DATA_DIR", "STATE_DIR", "LOG_DIR", "BACKUP_DIR")
SHELL_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
SAFE_PATH = re.compile(r"/[A-Za-z0-9._/-]+")
TILDE = re.compile(r"~([A-Za-z0-9._-]*)(?=[/:\s]|$)")
# The value install writes in opentaxii.yml until it has a real secret.
SECRET_PLACEHOLDER = "__AUTH_SECRET__"


class RemoteAuth(typing.NamedTuple):
    """A value of REMOTE_AUTH."""

    needs: tuple  # the settings it needs
    refused: str  # likely cause when the remote server answers HTTP 401
    credentials: typing.Callable  # Config -> {"headers": {...}} or {"username": ..., "password": ...}


REMOTE_AUTHS = {
    "bearer": RemoteAuth(
        ("REMOTE_TOKEN",),
        "the remote server refused REMOTE_TOKEN (OpenCTI: profile > API access shows the token)",
        lambda cfg: {"headers": {"Authorization": "Bearer " + cfg.REMOTE_TOKEN}},
    ),
    "basic": RemoteAuth(
        ("REMOTE_USER", "REMOTE_PASSWORD"),
        "the remote server refused REMOTE_USER/REMOTE_PASSWORD (OpenCTI only accepts basic auth when enabled, "
        "and prefers REMOTE_AUTH=bearer)",
        lambda cfg: {"username": cfg.REMOTE_USER, "password": cfg.REMOTE_PASSWORD},
    ),
    "none": RemoteAuth((), "the remote server wants credentials: set REMOTE_AUTH", lambda cfg: {}),
}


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


def expand_tilde(text, pos):
    """~ or ~USER at TEXT[POS] -> (home directory, position after it); None
    when bash leaves it as it is (unknown user, quoted characters)."""
    match = TILDE.match(text, pos)
    if not match:
        return None
    home = os.path.expanduser(match.group())
    if home == match.group():
        return None
    return home, match.end()


def shell_word(text, values):
    """The shell word at the start of TEXT -> (value, rest of TEXT). Quotes,
    backslashes, $NAME and ~ work as in the value of a shell assignment."""
    out = []
    pos = 0
    # bash expands ~ at the start of the value and after an unquoted colon.
    tilde_here = True
    while pos < len(text):
        char = text[pos]
        if char in " \t":
            break
        tilde_allowed, tilde_here = tilde_here, False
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
        elif char == "~" and tilde_allowed and (expansion := expand_tilde(text, pos)):
            value, pos = expansion
            out.append(value)
        else:
            out.append(char)
            pos += 1
            tilde_here = char == ":"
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
    """Settings, as strings: the defaults, then the configuration file at
    PATH, then the derived values (VENV, SERVER_YML, UNIT_FILE)."""

    def __init__(self, values, path=""):
        self.__dict__.update(values)
        self.path = path

    @classmethod
    def parse(cls, text, path):
        """(Config of TEXT, the file at PATH; the settings in it the script
        does not know). Raises ConfigError."""
        values = dict(CONFIG_DEFAULTS)
        names = parse_config(text, values)
        return cls(values, path), [name for name in names if name not in CONFIG_DEFAULTS]

    def derive(self):
        """Fill in what the file leaves to the script."""
        self.VENV = f"{self.INSTALL_DIR}/venv"
        self.SERVER_YML = f"{self.CONF_DIR}/opentaxii.yml"
        self.UNIT_FILE = f"/etc/systemd/system/{self.SERVICE_NAME}.service"
        self.TLS_CERT = self.TLS_CERT or f"{self.CONF_DIR}/tls/cert.pem"
        self.TLS_KEY = self.TLS_KEY or f"{self.CONF_DIR}/tls/key.pem"
        self.AUTH_DB_URL = self.AUTH_DB_URL or f"sqlite:///{self.DATA_DIR}/auth.db"
        self.DATA_DB_URL = self.DATA_DB_URL or f"sqlite:///{self.DATA_DIR}/data.db"
        if not self.LOCAL_URL:
            scheme = "https" if is_yes(self.TLS) else "http"
            host = self.LISTEN_ADDRESS
            if host in ("0.0.0.0", "*", ""):
                host = "127.0.0.1"
            elif host in ("::", "[::]"):
                host = "[::1]"
            elif ":" in host:
                host = f"[{host}]"
            self.LOCAL_URL = f"{scheme}://{host}:{self.LISTEN_PORT}"
        self.LOCAL_URL = self.LOCAL_URL.removesuffix("/")
        if self.REMOTE_URL and not self.REMOTE_URL.endswith("/"):
            self.REMOTE_URL += "/"

    def problems(self):
        """What is wrong with the settings: one line each."""
        problems = []
        for key in YES_NO_KEYS:
            value = getattr(self, key)
            if value.lower() not in ("yes", "y", "true", "1", "on", "no", "n", "false", "0", "off"):
                problems.append(f"{key} must be yes or no, not '{value}'")
        for key in NUMBER_KEYS:
            if not POSITIVE.fullmatch(getattr(self, key)):
                problems.append(f"{key} must be a positive number, not '{getattr(self, key)}'")
        if self.PAGE_LIMIT and not POSITIVE.fullmatch(self.PAGE_LIMIT):
            problems.append(f"PAGE_LIMIT must be empty or a positive number, not '{self.PAGE_LIMIT}'")
        for key in ("LOCAL_ROOT_ID", "LOCAL_COLLECTION_ID"):
            value = getattr(self, key)
            if value and not is_uuid(value):
                problems.append(f"{key} must be a UUID like 0b2f4c7e-8d1a-4e59-9c3b-5f6a7d8e9f01, not '{value}'")
        if re.search(r"[\s/?#]", self.REMOTE_COLLECTION_ID):
            problems.append(f"REMOTE_COLLECTION_ID must be a bare collection ID, not '{self.REMOTE_COLLECTION_ID}'")
        for key in PATH_KEYS:
            if not SAFE_PATH.fullmatch(getattr(self, key)):
                problems.append(f"{key} must be an absolute path without spaces, not '{getattr(self, key)}'")
        for key in ("SERVICE_NAME", "SERVICE_USER"):
            if not re.fullmatch(r"[a-z_][a-z0-9_-]*", getattr(self, key)):
                problems.append(f"{key} must be lowercase letters, digits, - or _, not '{getattr(self, key)}'")
        if self.TAXII_CLIENT not in ("cabby", "curl"):
            problems.append(f"TAXII_CLIENT must be cabby or curl, not '{self.TAXII_CLIENT}'")
        if self.REMOTE_AUTH not in REMOTE_AUTHS:
            problems.append(f"REMOTE_AUTH must be {', '.join(list(REMOTE_AUTHS)[:-1])} or {list(REMOTE_AUTHS)[-1]}, "
                            f"not '{self.REMOTE_AUTH}'")
        if self.REMOTE_URL and not re.match(r"https?://", self.REMOTE_URL):
            problems.append(f"REMOTE_URL must start with https:// or http://, not '{self.REMOTE_URL}'")
        if self.REMOTE_CA and not os.access(self.REMOTE_CA, os.R_OK):
            problems.append(f"REMOTE_CA file not readable: {self.REMOTE_CA}")
        return problems

    def lines(self):
        """The settings as "KEY value" lines, secrets hidden."""
        lines = [f"{'config file':<30} {self.path}"]
        for key in CONFIG_DEFAULTS:
            value = getattr(self, key)
            if key in SECRET_KEYS:
                value = describe_secret(value)
            elif key.endswith("_DB_URL"):
                value = re.sub(r"(://[^/:@]+:)[^@/]+@", r"\1***@", value, count=1)
            lines.append(f"{key:<30} {value}")
        for key in ("VENV", "SERVER_YML", "UNIT_FILE"):
            lines.append(f"{'(derived) ' + key:<30} {getattr(self, key)}")
        return lines

    def server_secret(self):
        """The token signing secret in SERVER_YML; "" when it has none or
        cannot be read."""
        try:
            with open(self.SERVER_YML) as stream:
                for line in stream:
                    match = re.fullmatch(r'\s*secret:\s*"?([^"]*)"?\s*', line.rstrip("\n"))
                    if match:
                        return "" if match.group(1) == SECRET_PLACEHOLDER else match.group(1)
        except OSError:
            pass
        return ""

    def secrets(self):
        """Values no output may show: the secrets of the configuration, and
        the token signing secret install wrote in SERVER_YML."""
        values = [getattr(self, key) for key in SECRET_KEYS] + [self.server_secret()]
        return [value for value in values if value]

    def remote_credentials(self):
        """How requests to the remote server authenticate: {"headers": ...}
        or {"username": ..., "password": ...}, or {}."""
        return REMOTE_AUTHS[self.REMOTE_AUTH].credentials(self)

    @property
    def databases(self):
        return f"{self.AUTH_DB_URL} {self.DATA_DB_URL}"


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


def is_writable_dir(path):
    """PATH exists, or can be created, and this user may write to it."""
    try:
        os.makedirs(path, exist_ok=True)
    except OSError:
        return False
    return os.access(path, os.W_OK)


def user_state_dir(*names):
    """$XDG_STATE_HOME/opentaxii-ctl/NAMES (~/.local/state by default)."""
    home = os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state")
    return os.path.join(home, "opentaxii-ctl", *names)


def open_private(path, mode="w", **kwargs):
    """open(PATH, MODE) for a file only its owner may read: created with mode
    0600, and set to 0600 when it exists. MODE: w, a, wb or ab."""
    flags = os.O_WRONLY | os.O_CREAT | (os.O_APPEND if mode.startswith("a") else os.O_TRUNC)
    descriptor = os.open(path, flags, 0o600)
    os.fchmod(descriptor, 0o600)
    return os.fdopen(descriptor, mode, **kwargs)


def state_file(state_dir, kind, key):
    """Path of the KIND state file for KEY in STATE_DIR."""
    return f"{state_dir}/{kind}-{hashlib.sha256(key.encode()).hexdigest()[:16]}"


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


def print_usage_error(prog, message):
    print(f'{prog}: {message}\nRun "{prog} help" for usage.', file=sys.stderr)


class TraceRepr(reprlib.Repr):
    """Function arguments for the -d trace: short, with the secrets redacted
    before they are shortened (a shortened secret would no longer match)."""

    def __init__(self, redact):
        super().__init__()
        self.maxstring = self.maxother = 120
        self.redact = redact

    def repr_str(self, value, level):
        return super().repr_str(self.redact(value), level)

    def repr_instance(self, value, level):
        try:
            text = self.redact(builtins.repr(value))
        except Exception:
            return f"<{type(value).__name__} instance at {id(value):#x}>"
        if len(text) > self.maxother:
            head = (self.maxother - 3) // 2
            text = text[:head] + "..." + text[len(text) - (self.maxother - 3 - head):]
        return text


class HttpResult:
    """The last HTTP request made with curl, or what the TAXII client saw."""

    def __init__(self, code=None, error="", content_type=""):
        self.code = code  # None when no complete answer arrived
        self.seconds = None
        self.sent = 0
        self.received = 0
        self.error = error
        self.content_type = content_type
        self.headers = ""

    @property
    def answered(self):
        return self.code is not None

    def header(self, name):
        """A response header, or ""."""
        value = ""
        for line in self.headers.splitlines():
            key, sep, rest = line.partition(":")
            if sep and key.strip().lower() == name.lower():
                value = rest.strip()
        return value


# ---------------------------------------------------------------------------
# The two sides: the local OpenTAXII and the remote TAXII server
# ---------------------------------------------------------------------------

SIDES = ("local", "remote")


class Side:
    """One end of the TAXII requests: what the configuration says about it,
    what the run found out (API root, collection), and the likely causes of
    failures that depend on it. LocalSide and RemoteSide fill them in."""

    name = ""
    settings = ""  # prefix of its settings: LOCAL or REMOTE
    must_write = False  # check: the account must be able to write
    discovers_root = False  # without a configured API root, ask discovery

    def __init__(self, cfg, invoked_as):
        self.cfg = cfg
        self.invoked_as = invoked_as
        self.root_url = ""
        self.collection_id = ""

    def __str__(self):
        return self.name

    @property
    def collection_url(self):
        return resource_url(self.root_url, "collection", self.collection_id)

    def ref(self):
        return CollectionRef(self.name, self.root_url, self.collection_id)

    def profile(self, anonymous=False):
        """Name of the credentials of a request to this side, in the curl
        and client configurations."""
        return f"{self.name}-anon" if anonymous else self.name

    @property
    def configured_collection(self):
        """(ID, title) of the collection the configuration names."""
        cfg, prefix = self.cfg, self.settings
        return getattr(cfg, f"{prefix}_COLLECTION_ID"), getattr(cfg, f"{prefix}_COLLECTION_TITLE")


class LocalSide(Side):
    name = "local"
    settings = "LOCAL"
    must_write = True
    discovers_root = True

    def __init__(self, cfg, invoked_as):
        super().__init__(cfg, invoked_as)
        if cfg.LOCAL_ROOT_ID:
            self.root_url = f"{cfg.LOCAL_URL}/taxii2/{cfg.LOCAL_ROOT_ID}/"

    @property
    def url(self):
        return self.cfg.LOCAL_URL

    @property
    def discovery_url(self):
        return f"{self.cfg.LOCAL_URL}/taxii2/"

    @property
    def label(self):
        return f"local OpenTAXII ({self.cfg.LOCAL_URL})"

    def config_problem(self):
        """What stops the script from using this side; "" if nothing."""
        if not self.cfg.LOCAL_PASSWORD or self.cfg.LOCAL_PASSWORD == "change-me":
            return f"LOCAL_PASSWORD is not set in {self.cfg.path}"
        return ""

    def unreachable_hint(self):
        me = self.invoked_as
        return f"nothing listens on {self.cfg.LOCAL_URL}: see '{me} status' and '{me} logs'"

    def tls_hint(self):
        return (f"TLS check failed: {self.cfg.TLS_CERT} must be the server certificate and cover the host in "
                f"{self.cfg.LOCAL_URL}")

    def unauthorized_hint(self):
        me = self.invoked_as
        return (f"wrong LOCAL_USER or LOCAL_PASSWORD: '{me} check local' compares the password with the "
                f"server database, '{me} setup' stores the config password")

    def gateway_hint(self, code):
        return (f"a proxy in front of the local server gave up waiting (HTTP {code}): '{self.invoked_as} logs' "
                "shows whether gunicorn hit TIMEOUT; smaller pages (--limit, --batch for push) help")

    def server_error_hint(self):
        return f"server error: '{self.invoked_as} logs' shows the Python traceback"

    def write_hint(self):
        return f"LOCAL_USER must be an admin: run '{self.invoked_as} setup'"


class RemoteSide(Side):
    name = "remote"
    settings = "REMOTE"

    def __init__(self, cfg, invoked_as):
        super().__init__(cfg, invoked_as)
        self.root_url = cfg.REMOTE_URL

    @property
    def url(self):
        return self.cfg.REMOTE_URL

    @property
    def label(self):
        return f"remote TAXII server ({self.cfg.REMOTE_URL.split('/taxii')[0]})"

    def config_problem(self):
        """What stops the script from using this side; "" if nothing."""
        cfg = self.cfg
        if not cfg.REMOTE_URL:
            return f"REMOTE_URL is not set in {cfg.path}"
        if "example." in cfg.REMOTE_URL:
            return f"REMOTE_URL still has the example value in {cfg.path}"
        if not cfg.REMOTE_COLLECTION_ID and not cfg.REMOTE_COLLECTION_TITLE:
            return f"set REMOTE_COLLECTION_ID (or REMOTE_COLLECTION_TITLE) in {cfg.path}"
        missing = [key for key in REMOTE_AUTHS[cfg.REMOTE_AUTH].needs
                   if getattr(cfg, key) in ("", "change-me")]
        if missing:
            return f"REMOTE_AUTH={cfg.REMOTE_AUTH} but {' or '.join(missing)} is not set in {cfg.path}"
        return ""

    def unreachable_hint(self):
        return "the remote port is closed or filtered"

    def tls_hint(self):
        return ("TLS check failed: set REMOTE_CA to the CA certificate of the remote server "
                "(REMOTE_INSECURE=yes skips the check, for tests only)")

    def unauthorized_hint(self):
        return REMOTE_AUTHS[self.cfg.REMOTE_AUTH].refused

    def gateway_hint(self, code):
        return (f"a proxy in front of the remote TAXII server gave up waiting for it (HTTP {code}): ask for "
                "smaller pages with --limit (--batch for push), or retry later")

    def server_error_hint(self):
        return "remote server error: retry later, or ask for smaller pages with --limit"

    def write_hint(self):
        return ""


class Watermark:
    """Where sync and copy start reading: after the date_added of the last
    object a complete run read. One file per source collection, destination
    collection and set of --match filters, in STATE_DIR."""

    def __init__(self, state_dir, source_url, destination_url, matches):
        key = f"source={source_url}\ndestination={destination_url}"
        for match in sorted(matches):
            if match:
                key += f"\nmatch={match}"
        self.key = key
        self.path = state_file(state_dir, "watermark", key)
        self.saved = ""
        if os.path.isfile(self.path):
            with open(self.path) as stream:
                for line in stream:
                    if line.startswith("added_after="):
                        self.saved = line.rstrip("\n").removeprefix("added_after=")
        self.base = self.saved  # the next watermark is never earlier
        self.may_move = True
        self.moved = False

    def next(self, stats):
        """Where the run that made STATS says the next one starts."""
        return next_watermark(self.base, stats.read, stats.first_date, [stats.newest])

    def store(self, value, command):
        with open(f"{self.path}.tmp", "w") as stream:
            stream.write("# opentaxii-ctl watermark: sync and copy read objects added after added_after.\n"
                         "# Delete this file, or run with --full, to read every object again.\n"
                         f"{self.key}\nadded_after={value}\n"
                         f"saved={time.strftime('%Y-%m-%d %H:%M:%S %z')} by {command}\n")
        os.replace(f"{self.path}.tmp", self.path)
        self.moved = True


class TransferReport:
    """The report of a transfer (see "Moving objects") for a run: messages
    go to its output, the rest to its state. PREFIX: the command that goes
    on with the transfer."""

    def __init__(self, ctl, prefix):
        self.ctl = ctl
        self.prefix = prefix
        self.info = ctl.info
        self.ok = ctl.ok
        self.warn = ctl.warn
        self.detail = ctl.detail

    def resume(self, args):
        self.ctl.resume_hint = f"{self.prefix} {args}" if args else ""

    def continue_with(self, args):
        self.ctl.info(f"continue with: {self.prefix} {args}")

    def rejects(self, path):
        self.ctl.rejects = path

    def totals(self, stats):
        self.ctl.totals = stats


class CurlCollection:
    """A collection endpoint (see "Moving objects") reached with curl,
    through the HTTP requests of a run (Ctl.http)."""

    def __init__(self, ctl, side):
        self.ctl = ctl
        self.side = side
        self.name = side.name
        self.url = f"{side.collection_url}objects/"

    def retry_reason(self, result):
        """What makes RESULT a failure worth asking again for, and the pauses
        before the retries (SERVER_DOWN_PAUSES or SLOW_PAGE_PAUSES); "" if not."""
        if result.code in PROXY_ERRORS:
            return proxy_retry(result.code)
        if not result.answered and "Operation timed out" in result.error:
            return f"no answer within {self.ctl.cfg.HTTP_TIMEOUT}s", SLOW_PAGE_PAUSES
        return "", ()

    def pages(self, options, report):
        ctl, side = self.ctl, self.side
        token = options.next
        number = retries = 0
        limit = options.limit
        while True:
            result = ctl.http(side, "GET", self.url, query=options.query(token, limit))
            if result.code != 200:
                why, pauses = self.retry_reason(result)
                if why and retries < PAGE_RETRIES:
                    retries += 1
                    limit = retry_limit(options.limit, retries)
                    pause = pauses[retries - 1]
                    report.warn(page_retry_warning(number + 1, self.name, why, retries, limit, pause))
                    time.sleep(pause)
                    continue
                ctl.http_fail(side, f"page {number + 1}: pull from {side}")
                raise SystemExit(1)
            number += 1
            retries = 0
            limit = options.limit
            try:
                objects, more, new_token = parse_page(ctl.body)
            except TaxiiError as error:
                ctl.err(str(error))
                ctl.die(f"page {number}: cannot read the answer of the {side} server")
            yield Page(objects, more, new_token or "", result.seconds or 0.0, result.received,
                       result.header("X-TAXII-Date-Added-Last"), result.header("Date"))
            if not more:
                return
            if not new_token:
                report.warn(f"the {side} server says there are more objects but sent no 'next' token: stopping")
                return
            if new_token == token:
                report.warn(f"the {side} server sent the same 'next' token twice: stopping")
                return
            token = new_token

    def add(self, objects, what, refusable):
        ctl = self.ctl
        result = ctl.http(self.side, "POST", self.url, body=json.dumps({"objects": objects}).encode())
        if refusable and result.code in (400, 422):
            raise Refusal(result.code, error_message(ctl.body))
        if result.code not in (200, 201, 202):
            ctl.http_fail(self.side, what)
            if result.code in (400, 422):
                ctl.hint("without --strict, the script retries the page object by object and skips the invalid ones")
            raise SystemExit(1)
        try:
            return parse_status(ctl.body)
        except (TaxiiError, ValueError, TypeError, AttributeError):
            ctl.warn(f"{what}: the {self.side} server accepted the request (HTTP {result.code}) "
                     "but its answer is not a TAXII status")
            return None


# ---------------------------------------------------------------------------
# One run of the script. Ctl puts together the parts below, one per area;
# they share the state Ctl.__init__ sets up.
# ---------------------------------------------------------------------------

# Likely causes of HTTP errors that do not depend on the side.
HTTP_HINTS = {
    400: "the server rejected the request: one invalid STIX object rejects the whole page on OpenTAXII",
    403: "authenticated, but this account may not use this collection or API root",
    406: f"the server refused 'Accept: {TAXII_MT}': not a TAXII 2.1 endpoint, or a proxy changes the headers",
    413: ("request too big: lower PUSH_BATCH or PAGE_LIMIT (--limit), or raise MAX_CONTENT_LENGTH and the proxy "
          "body size limit"),
    415: f"the server refused 'Content-Type: {TAXII_MT}'",
    422: "the server could not process the objects: see the message above",
}


class Output:
    """Terminal, log file and -d trace, secrets redacted; steps, failed
    checks, and the end of a failed run."""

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
        raise UsageError(message)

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

    def start_trace(self, path):
        """-d: every call of a function of this script, with its arguments,
        secrets redacted, goes to PATH."""
        stream = open_private(path, "a", buffering=1)
        short = TraceRepr(self.redact)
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


class Processes:
    """External commands, the "_server" helper, files the script installs,
    the lock and confirmations."""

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
            with open_private(new) as stream:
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
        cfg = self.cfg
        python = f"{cfg.VENV}/bin/python"
        if not os.access(python, os.X_OK):
            self.err(f"OpenTAXII is not installed: {python} missing")
            self.hint(f"run: {self.invoked_as} install")
            return False
        if os.geteuid() != 0:
            self.err("server-side checks need root")
            return False
        self.detail(f"server helper: {' '.join(args)}")
        # The service user may not be able to read this script: its source
        # goes through standard input. The password goes through the
        # environment, not the command line.
        env = dict(os.environ, OPENTAXII_CONFIG=cfg.SERVER_YML, OTCTL_PASSWORD=cfg.LOCAL_PASSWORD)
        with open(self.script_path, "rb") as source:
            proc = subprocess.run(
                ["runuser", "-u", cfg.SERVICE_USER, "--", python, "-I", "-", "_server", *args],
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


class Http:
    """HTTP requests with curl, and the likely cause when one fails."""

    def write_private(self, name, text):
        """A file in the temporary directory, readable by its owner only."""
        path = f"{self.tmp}/{name}"
        with open_private(path) as stream:
            stream.write(text)
        return path

    def write_curl_configs(self):
        """One curl config per credentials profile (see Side.profile) keeps
        credentials out of the process list and the logs."""
        cfg = self.cfg
        local, remote = self.sides["local"], self.sides["remote"]
        anonymous = f"cacert = {curl_quote(cfg.TLS_CERT)}\n" if cfg.LOCAL_URL.startswith("https://") else ""
        credentials = cfg.remote_credentials()
        remote_config = "".join(f"header = {curl_quote(f'{name}: {value}')}\n"
                                for name, value in credentials.get("headers", {}).items())
        if "username" in credentials:
            remote_config += f"user = {curl_quote(credentials['username'] + ':' + credentials['password'])}\n"
        if cfg.REMOTE_CA:
            remote_config += f"cacert = {curl_quote(cfg.REMOTE_CA)}\n"
        if is_yes(cfg.REMOTE_INSECURE):
            remote_config += "insecure\n"
        configs = {
            local.profile(anonymous=True): anonymous,
            local.profile(): anonymous + f"user = {curl_quote(cfg.LOCAL_USER + ':' + cfg.LOCAL_PASSWORD)}\n",
            remote.profile(): remote_config,
        }
        for profile, text in configs.items():
            self.write_private(f"{profile}.curlrc", text)

    def http(self, side, method, url, body=None, query=(), anonymous=False):
        """One request with curl, with the credentials for SIDE (none when
        ANONYMOUS). BODY: bytes to send. QUERY: NAME=VALUE parameters of a
        GET. The answer goes to self.last, which it returns, and self.body.
        Never fails: callers look at the code."""
        tmp = self.tmp
        args = ["curl", "--silent", "--show-error", "--config", f"{tmp}/{side.profile(anonymous)}.curlrc",
                "--output", f"{tmp}/body",
                "--write-out", "%{http_code} %{time_total} %{size_upload} %{size_download}",
                "--connect-timeout", "20", "--max-time", self.cfg.HTTP_TIMEOUT, "--header", f"Accept: {TAXII_MT}"]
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
        last = self.last = HttpResult(error=error.splitlines()[0] if error.strip() else "")
        code, seconds, sent, received = (meta.split() + ["", "", "", ""])[:4]
        if rc != 0:
            last.error = f"{last.error or f'curl exit code {rc}'} (curl exit {rc})"
        elif code.isdigit() and int(code):
            last.code = int(code)
        try:
            last.seconds = float(seconds)
            last.sent, last.received = int(float(sent)), int(float(received))
        except ValueError:
            pass
        with open(f"{tmp}/body", "rb") as stream:
            self.body = stream.read()
        with open(f"{tmp}/headers", "rb") as stream:
            last.headers = stream.read().decode("latin-1")
        last.content_type = last.header("Content-Type")
        shown = f" [{' '.join(query)}]" if query else ""
        answer = f"HTTP {last.code}" if last.answered else "no answer"
        self.detail(f"curl: {method} {url}{shown} -> {answer} in {secs(last.seconds)} "
                    f"(sent {human_size(last.sent)}, received {human_size(last.received)})"
                    + (f", curl: {last.error}" if last.error else ""))
        if self.debug:
            self.detail("response headers:")
            self.detail_text(last.headers)
            self.detail("response body (first 2000 bytes):")
            self.detail_text(self.body[:2000])
        return last

    def http_hint(self, side):
        """A likely cause for the last HTTP failure on SIDE, or ""."""
        me = self.invoked_as
        code, error = self.last.code, self.last.error
        if not self.last.answered:
            if "resolve host" in error:
                return "the host name does not resolve from this machine: check the URL and DNS (/etc/resolv.conf)"
            if any(text in error for text in ("onnection refused", "onnect to server", "ailed to connect")):
                return side.unreachable_hint()
            if any(text in error for text in ("wrong version number", "packet length too long",
                                              "record layer failure")):
                return ("the server answers plain HTTP to an HTTPS request: use http://, or for the local "
                        f"server check TLS in {self.config_path} and run '{me} install'")
            if "mpty reply" in error or "reset by peer" in error:
                return ("the server expects HTTPS: use https://, or for the local server check TLS in "
                        f"{self.config_path} and run '{me} install'")
            if any(text in error for text in ("certificate", "SSL", "subject name", "issuer")):
                return side.tls_hint()
            if "imed out" in error or "imeout" in error:
                return ("no answer in time: the server needs too long for this page (ask for smaller pages "
                        "with --limit, or raise HTTP_TIMEOUT), or a firewall or proxy in between")
            if "roxy" in error:
                return "proxy problem: check the https_proxy and no_proxy environment variables"
            return ""
        if code == 401:
            return side.unauthorized_hint()
        if code == 404:
            return f"not found: check the API root URL and the collection ID for the {side} side"
        if code in (502, 503, 504):
            return side.gateway_hint(code)
        if 500 <= code < 600:
            return side.server_error_hint()
        return HTTP_HINTS.get(code, "")

    def http_problem(self, side, what):
        """One line describing the last failed request."""
        if not self.last.answered:
            return f"{what}: no answer from the {side.label}: {self.last.error}"
        return f"{what}: {side.label} answered HTTP {self.last.code}: {error_message(self.body)}"

    def http_fail(self, side, what):
        """Print the last failed request and a hint."""
        self.err(self.http_problem(side, what))
        text = self.http_hint(side)
        if text:
            self.hint(text)


class TaxiiRequests:
    """TAXII requests through the TAXII client (misp-cabby, in the "_client"
    helper) or curl; the API root and collection of each side."""

    def write_client_config(self):
        """Configuration of the "_client" helper."""
        cfg = self.cfg
        local, remote = self.sides["local"], self.sides["remote"]
        local_ca = cfg.TLS_CERT if cfg.LOCAL_URL.startswith("https://") else None
        config = {
            "timeout": int(cfg.HTTP_TIMEOUT),
            "error_file": f"{self.tmp}/client-error.json",
            "sides": {
                local.profile(): {"discovery": local.discovery_url, "username": cfg.LOCAL_USER,
                                  "password": cfg.LOCAL_PASSWORD, "ca": local_ca},
                local.profile(anonymous=True): {"discovery": local.discovery_url, "ca": local_ca},
                remote.profile(): {"discovery": cfg.REMOTE_URL, "ca": cfg.REMOTE_CA or None,
                                   "insecure": is_yes(cfg.REMOTE_INSECURE), **cfg.remote_credentials()},
            },
        }
        self.write_private("client.json", json.dumps(config))

    def client_cmd(self, *args):
        return [self.env_python, "-I", self.script_path, "_client",
                f"{self.tmp}/client.json", *args]

    def client_installed(self):
        python = self.env_python
        return os.access(python, os.X_OK) and succeeds(python, "-c", "import cabby.client21")

    def client_version(self):
        return output_of(self.env_python, "-c",
                         "from importlib.metadata import version; print(version('misp-cabby'))") or "?"

    def need_client(self):
        """The TAXII client is installed, or stop with what to do."""
        if self.client_ok:
            return
        if self.client_installed():
            self.client_ok = self.client_version()
            self.detail(f"TAXII client: misp-cabby {self.client_ok} in {self.env_dir}")
            return
        self.die(f"the TAXII client (misp-cabby) is not installed in {self.env_dir}",
                 f"set it up with: {self.setup_env}",
                 f"or use curl: add --curl to the command, or set TAXII_CLIENT=curl in {self.config_path}")

    def need_side(self, side):
        problem = side.config_problem()
        if problem:
            self.die(problem)

    def use_client(self, side, quiet=False):
        """The TAXII client handles requests to SIDE."""
        if self.client_mode != "cabby":
            return False
        if not side.url.startswith("https://"):
            if not quiet and side.name not in self.client_http_warned:
                self.warn(f"misp-cabby only speaks HTTPS: curl handles the {side} side ({side.url})")
                self.client_http_warned.add(side.name)
            return False
        self.need_client()
        return True

    def transport(self, side):
        if self.use_client(side, quiet=True):
            return f"TAXII client misp-cabby {self.client_ok}"
        return "curl"

    def fetch(self, side, kind, collection_id="", anonymous=False):
        """One TAXII resource of SIDE into self.body. KIND: discovery (local
        side), or one of RESOURCE_PATHS. Returns False on failure; fetch_fail
        then explains it."""
        if self.use_client(side):
            self.fetch_via = "client"
            self.remove_client_error()
            proc = subprocess.run(self.client_cmd("get", side.profile(anonymous), kind, side.root_url, collection_id),
                                  stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            self.body = proc.stdout
            self.client_err = proc.stderr.decode("utf-8", "replace")
            self.detail_text(self.client_err)
            return proc.returncode == 0
        self.fetch_via = "curl"
        if kind == "discovery":
            url = side.discovery_url
        else:
            url = resource_url(side.root_url, kind, collection_id)
        self.http(side, "GET", url, query=["limit=1"] if kind == "objects1" else (), anonymous=anonymous)
        return self.last.code == 200

    def fetch_fail(self, side, what, as_fail=False):
        """Explain the last failed fetch. With as_fail, the first line counts
        as a failed check."""
        if self.fetch_via == "client":
            self.client_failure(what, as_fail)
        elif as_fail:
            self.fail(self.http_problem(side, what), self.http_hint(side))
        else:
            self.http_fail(side, what)

    def parsed(self, parser, *args, as_fail=False):
        """PARSER(self.body, *ARGS), or None after saying why the answer
        cannot be read (as a failed check with AS_FAIL)."""
        try:
            return parser(self.body, *args)
        except (TaxiiError, ValueError, TypeError, AttributeError) as error:
            (self.fail if as_fail else self.err)(str(error))
            return None

    def remove_client_error(self):
        self.client_err = ""
        path = f"{self.tmp}/client-error.json"
        if os.path.exists(path):
            os.remove(path)

    def client_hint(self, message):
        """A likely cause for a TAXII client error, or ""."""
        if "Expected a TAXII 2.1 JSON response" in message:
            return (f"the answer is not '{TAXII_MT}' (the server sent Content-Type: "
                    f"{self.last.content_type or 'none'}): not a TAXII 2.1 endpoint, or a login page or proxy in "
                    "between")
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

    def client_failure(self, what, as_fail=False):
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

        profile = str(record.get("side") or "")
        side = self.sides.get(profile.removesuffix("-anon"))
        anonymous = profile.endswith("-anon")
        what = what or field("op")
        status, method = record.get("status"), field("method")
        report(f"{what}: TAXII client: {field('exception')}: {field('message')}")
        url = field("url")
        if status is not None:
            # The server answered: its status says what went wrong, and curl
            # would only wait for the same answer again. The hints read it.
            self.info(f"  the server answered HTTP {status} (Content-Type: {field('content_type')}): "
                      f"{field('server_message')}")
            self.last = HttpResult(code=int(status), content_type=field("content_type").removeprefix("-"))
            url = "-"
        elif field("exception") == "ReadTimeout":
            # No answer in time: curl would wait just as long for nothing.
            self.last = HttpResult(error=f"read timed out after {self.cfg.HTTP_TIMEOUT}s")
            self.info(f"  no answer within {self.cfg.HTTP_TIMEOUT}s (HTTP_TIMEOUT): "
                      "not repeating the request with curl")
            url = "-"
        elif method != "GET":
            # Do not send objects twice: a GET of the collection shows the same
            # connection, TLS, credential and permission problems.
            url = field("collection_url")
            self.info(f"  curl: checking with a GET of the collection instead of repeating the {method}")
        if url != "-" and side is not None:
            last = self.http(side, "GET", url, anonymous=anonymous)
            if not last.answered:
                self.info(f"  curl: no answer: {last.error}")
            else:
                self.info(f"  curl: HTTP {last.code} in {secs(last.seconds)}, Content-Type: "
                          f"{last.content_type or 'none'}: {error_message(self.body)}")
        first = self.client_hint(field("message"))
        second = self.http_hint(side) if side is not None else ""
        if first:
            self.hint(first)
        if second and second != first:
            self.hint(second)

    def client_transfer(self, job, report):
        """Run JOB with the "_client" helper, replay its events onto REPORT,
        stop with the curl diagnosis when it fails."""
        self.remove_client_error()
        job_path = self.write_private("job.json", job.to_json())
        ended = failed = False
        error_path = f"{self.tmp}/client.err"
        with open(error_path, "wb") as errors:
            proc = subprocess.Popen(self.client_cmd("transfer", job_path), stdin=subprocess.DEVNULL,
                                    stdout=subprocess.PIPE, stderr=errors, text=True, errors="replace",
                                    pass_fds=(job.out_fd,) if job.out_fd >= 0 else ())
            try:
                for line in proc.stdout:
                    try:
                        name, *fields = json.loads(line)
                    except (ValueError, TypeError):
                        self.detail(f"client: {line.strip()}")
                        continue
                    if name == "error":
                        failed = True
                    elif name == "end":
                        ended = True
                    elif name == "totals":
                        report.totals(TransferStats(**fields[0]))
                    elif name in REPORT_EVENTS:
                        getattr(report, name)(*fields)
                    else:
                        self.detail(f"client: {line.strip()}")
            except BaseException:
                proc.kill()
                raise
            finally:
                proc.wait()
        with open(error_path, "rb") as stream:
            self.client_err = stream.read().decode("utf-8", "replace")
        self.detail_text(self.client_err)
        if failed:
            self.client_failure("")
            raise SystemExit(1)
        if not ended:
            self.err("the TAXII client stopped unexpectedly; end of its output:")
            self.print_indented(last_lines(self.client_err, 20))
            raise SystemExit(1)

    def resolve_root(self, side):
        """Set side.root_url. Returns False after printing why not."""
        if side.root_url or not side.discovers_root:
            return True
        cfg = self.cfg
        if not self.fetch(side, "discovery", anonymous=True):
            self.fetch_fail(side, "discovery")
            return False
        discovery = self.parsed(parse_discovery)
        if discovery is None:
            self.err("cannot read the discovery answer")
            return False
        if discovery[0] == "-":
            self.err(f"the {side} server has no default API root")
            self.hint(f"set {side.settings}_ROOT_ID in {self.config_path}, or run: {self.invoked_as} setup")
            return False
        side.root_url = cfg.LOCAL_URL + discovery[0]
        self.detail(f"{side} API root (discovery default): {side.root_url}")
        return True

    def resolve_collection(self, side):
        """Set side.collection_id."""
        if side.collection_id:
            return True
        if not self.resolve_root(side):
            return False
        collection_id, title = side.configured_collection
        var = side.settings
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
                self.hint(f"'{self.invoked_as} collections {side}' lists them; set {var}_COLLECTION_ID or "
                          f"{var}_COLLECTION_TITLE")
                return False
            if len(ids) > 1:
                self.err(f"{len(ids)} {side} collections are titled '{title}'")
                self.hint(f"set {var}_COLLECTION_ID to the one to use")
                return False
            collection_id = ids[0]
            self.info(f"{side} collection '{title}' has ID {collection_id} "
                      f"(set {var}_COLLECTION_ID={collection_id} to skip this lookup)")
        side.collection_id = collection_id
        return True

    def read_collection(self, side, as_fail=False):
        """The CollectionInfo of the SIDE collection; None after saying why
        it cannot be read (as a failed check with AS_FAIL)."""
        if not self.fetch(side, "collection", side.collection_id):
            self.fetch_fail(side, f"{side} collection {side.collection_id}", as_fail)
            return None
        return self.parsed(parse_collection, as_fail=as_fail)

    def collection_problems(self, side, collection, modes):
        """(message, hint) for each of MODES (read, write) the account may
        not use on COLLECTION, a CollectionInfo of SIDE."""
        problems = []
        if "read" in modes and not collection.can_read:
            problems.append((f"the {side} account may not read collection {collection.id}", ""))
        if "write" in modes and not collection.can_write:
            problems.append((f"the {side} account may not write to collection {collection.id}", side.write_hint()))
        return problems

    def collection_access(self, side, mode):
        """The account may read (MODE read) or write (MODE write) the SIDE
        collection."""
        collection = self.read_collection(side)
        if collection is None:
            return False
        found_id, can_read, can_write, title = collection.row()
        self.info(f"{side} collection '{title}' ({found_id}): read {can_read}, write {can_write}")
        problems = self.collection_problems(side, collection, (mode,))
        for message, hint in problems:
            self.err(message)
            if hint:
                self.hint(hint)
        return not problems

    def print_collections(self):
        listing = self.parsed(parse_collections)
        if listing is None:
            raise SystemExit(1)
        print(f"{'ID':<36} {'READ':<4} {'WRITE':<5} TITLE")
        for collection in listing:
            collection_id, can_read, can_write, title = collection.row()
            print(f"{collection_id:<36} {can_read:<4} {can_write:<5} {title}")
        sys.stdout.flush()

    def cmd_collections(self, args):
        cfg = self.cfg
        what = args.what
        if what in ("local", "all"):
            self.step("local collections")
            local = self.sides["local"]
            if os.geteuid() == 0 and os.access(f"{cfg.VENV}/bin/python", os.X_OK):
                root_id = self.local_root_id()
                if root_id is None:
                    raise SystemExit(1)
                if not root_id:
                    self.die("no API root", f"run: {self.invoked_as} setup")
                if not self.server_py("collections", root_id):
                    raise SystemExit(1)
                self.info(f"API root {cfg.LOCAL_URL}/taxii2/{root_id}/")
                print(f"{'ID':<36} {'OBJECTS':>8} {'PUBLIC':<6} {'PUBLIC-WRITE':<12} TITLE")
                for line in self.server_out.splitlines():
                    if line.strip():
                        collection_id, count, public, public_write, title = read_fields(line, 5)
                        print(f"{collection_id:<36} {count:>8} {public:<6} {public_write:<12} {title}")
                sys.stdout.flush()
            else:
                self.need_side(local)
                if not self.resolve_root(local):
                    raise SystemExit(1)
                if not self.fetch(local, "collections"):
                    self.fetch_fail(local, "list local collections")
                    raise SystemExit(1)
                self.info(f"API root {local.root_url}")
                self.print_collections()
        if what == "remote" or (what == "all" and cfg.REMOTE_URL):
            self.step("remote collections")
            remote = self.sides["remote"]
            self.need_side(remote)
            if not self.fetch(remote, "collections"):
                self.fetch_fail(remote, "list remote collections")
                raise SystemExit(1)
            self.info(f"API root {remote.root_url}")
            self.print_collections()


class Checks:
    """check: the service, TLS, credentials and collection access."""

    def check_local(self):
        cfg, me = self.cfg, self.invoked_as
        local = self.sides["local"]
        self.step("check local")
        problem = local.config_problem()
        if problem:
            self.fail(f"config: {problem}")

        if not os.path.isfile(cfg.UNIT_FILE):
            self.fail(f"service {cfg.SERVICE_NAME} is not installed ({cfg.UNIT_FILE} missing)", f"run: {me} install")
            return
        state = output_of("systemctl", "is-active", cfg.SERVICE_NAME)
        if state == "active":
            since = output_of("systemctl", "show", "-p", "ActiveEnterTimestamp", "--value", cfg.SERVICE_NAME)
            self.passed(f"service {cfg.SERVICE_NAME}: active since {since}")
        else:
            self.fail(f"service {cfg.SERVICE_NAME}: {state or 'unknown'}",
                      f"start it with '{me} start'; why it stopped: '{me} logs'")
            return

        listeners = output_of("ss", "-Hltn", f"sport = :{cfg.LISTEN_PORT}")
        if listeners:
            addresses = [line.split()[3] for line in listeners.splitlines() if len(line.split()) > 3]
            self.passed(f"listening on port {cfg.LISTEN_PORT}: {' '.join(addresses)}")
        else:
            self.fail(f"nothing listens on port {cfg.LISTEN_PORT}", f"'{me} logs' shows why gunicorn did not bind")

        self.http(local, "GET", f"{cfg.LOCAL_URL}/management/health", anonymous=True)
        if self.last.code == 200:
            self.passed(f"health {cfg.LOCAL_URL}/management/health: HTTP 200 in {secs(self.last.seconds)}")
        else:
            self.fail(self.http_problem(local, "health"), self.http_hint(local))
            return

        self.info(f"TAXII requests through: {self.transport(local)}")
        discovery = self.parsed(parse_discovery) if self.fetch(local, "discovery", anonymous=True) else None
        if discovery is not None:
            default, roots = discovery
            self.passed(f"discovery: API roots {' '.join(roots) or 'none'}, "
                        f"default {'none' if default == '-' else default}")
            if cfg.LOCAL_ROOT_ID and not any(f"/taxii2/{cfg.LOCAL_ROOT_ID}/" in root for root in roots):
                self.fail(f"LOCAL_ROOT_ID {cfg.LOCAL_ROOT_ID} is not an API root of the server",
                          f"run '{me} setup' to create it")
            if not cfg.LOCAL_ROOT_ID and default == "-":
                self.fail("no default API root and no LOCAL_ROOT_ID", f"run '{me} setup'")
        elif not is_yes(cfg.PUBLIC_DISCOVERY):
            self.info("discovery needs credentials (PUBLIC_DISCOVERY=no)")
        else:
            self.fetch_fail(local, "discovery", as_fail=True)

        if os.geteuid() == 0 and self.server_py("auth-check", cfg.LOCAL_USER):
            accounts = password = ""
            for line in self.server_out.splitlines():
                if line.startswith("accounts "):
                    accounts = line[len("accounts "):]
                elif line.startswith("password "):
                    password = line[len("password "):]
            if password == "ok":
                self.passed(f"account {cfg.LOCAL_USER} exists, LOCAL_PASSWORD matches the server database")
            elif password == "wrong":
                self.fail(f"account {cfg.LOCAL_USER} exists, but LOCAL_PASSWORD does not match the server database "
                          f"({describe_secret(cfg.LOCAL_PASSWORD)})",
                          f"'{me} setup' stores LOCAL_PASSWORD on the server")
            else:
                self.fail(f"no account {cfg.LOCAL_USER} on the server (accounts: {accounts})",
                          f"'{me} setup' creates it")
        elif os.geteuid() != 0:
            self.info("account check against the server database skipped (needs root)")
        else:
            self.fail("cannot check the account in the server database", "see the error above")
        if os.path.exists("/tmp/auth.db") or os.path.exists("/tmp/data.db"):
            self.warn("found /tmp/auth.db or /tmp/data.db: OpenTAXII's built-in defaults, written when an "
                      "opentaxii-* command ran without OPENTAXII_CONFIG. The service does not use them.")

        if not self.resolve_root(local):
            self.fail("cannot find the local API root")
            return
        listing = self.parsed(parse_collections) if self.fetch(local, "collections") else None
        if listing is not None:
            self.passed(f"authenticated as {cfg.LOCAL_USER}: {len(listing)} collections in {local.root_url}")
        else:
            self.fetch_fail(local, f"authenticated request as {cfg.LOCAL_USER}", as_fail=True)
            return

        if not any(local.configured_collection):
            self.info("no LOCAL_COLLECTION_ID or LOCAL_COLLECTION_TITLE configured: collection checks skipped")
            return
        if not self.resolve_collection(local):
            self.fail("local collection not found", f"'{me} setup' creates the configured collection")
            return
        self.check_collection(local)

    def check_remote(self):
        cfg = self.cfg
        remote = self.sides["remote"]
        self.step("check remote")
        problem = remote.config_problem()
        if problem:
            self.fail(f"config: {problem}")
            return
        host = urllib.parse.urlsplit(cfg.REMOTE_URL).hostname or ""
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

        self.info(f"TAXII requests through: {self.transport(remote)}")
        apiroot = self.parsed(parse_apiroot) if self.fetch(remote, "apiroot") else None
        if apiroot is not None:
            self.passed(f"API root {cfg.REMOTE_URL}: '{apiroot[1]}', max_content_length {apiroot[0]}")
        else:
            self.fetch_fail(remote, f"API root {cfg.REMOTE_URL}", as_fail=True)
            if self.last.code in (None, 401, 403):
                return

        listing = self.parsed(parse_collections) if self.fetch(remote, "collections") else None
        if listing is not None:
            self.passed(f"collections: {len(listing)} visible to this account")
            self.detail_text("\n".join(" ".join(collection.row()) for collection in listing))
        else:
            self.fetch_fail(remote, "list collections", as_fail=True)
            return

        if not self.resolve_collection(remote):
            self.fail("remote collection not found")
            return
        self.check_collection(remote)

    def check_collection(self, side):
        """Collection information and a one-object read."""
        collection = self.read_collection(side, as_fail=True)
        if collection is None:
            return
        found_id, can_read, can_write, title = collection.row()
        modes = ("read", "write") if side.must_write else ("read",)
        problems = self.collection_problems(side, collection, modes)
        for message, hint in problems:
            self.fail(f"{side} collection '{title}': {message}", hint)
        if not problems:
            self.passed(f"{side} collection '{title}' ({found_id}): read {can_read}, write {can_write}")
        page = self.parsed(parse_page) if self.fetch(side, "objects1", side.collection_id) else None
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


class Installation:
    """install, setup and collection-add."""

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
        cfg = self.cfg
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

        listeners = output_of("ss", "-Hltnp", f"sport = :{cfg.LISTEN_PORT}")
        if listeners:
            if succeeds("systemctl", "is-active", "--quiet", cfg.SERVICE_NAME):
                self.ok(f"port {cfg.LISTEN_PORT} is used by {cfg.SERVICE_NAME} (will be restarted)")
            else:
                used = []
                for line in listeners.splitlines():
                    fields = line.split() + ["", "", "", "", "", ""]
                    used.append(f"{fields[3]} {fields[5]}".strip())
                self.die(f"port {cfg.LISTEN_PORT} is already used: {' '.join(used)}",
                         f"set LISTEN_PORT to a free port in {self.config_path}")
        else:
            self.ok(f"port {cfg.LISTEN_PORT} is free")

        parent = os.path.dirname(cfg.INSTALL_DIR)
        os.makedirs(parent, exist_ok=True)
        available = shutil.disk_usage(parent).free // 1048576
        if available < 300:
            self.warn(f"only {available} MB free under {parent}: the Python environment needs about 200 MB")
        else:
            self.ok(f"disk: {available} MB free under {parent}")

        # setup-env.sh installs OpenTAXII from the checkout holding the script.
        checkout = os.path.dirname(self.script_dir)
        if not os.path.isfile(self.setup_env) or not os.path.isfile(f"{checkout}/pyproject.toml"):
            self.die(f"{self.script_dir} is not the deploy directory of an OpenTAXII checkout",
                     "run the script from a checkout of the OpenTAXII repository: setup-env.sh installs OpenTAXII "
                     "from it")
        if not os.path.isfile(f"{checkout}/uv.lock"):
            self.die(f"{checkout}/uv.lock not found",
                     "run 'uv lock' in a checkout with access to pypi.org and github.com, and commit uv.lock")
        self.ok(f"OpenTAXII checkout: {checkout}")
        error = self.curl_error("-sSf", "-o", "/dev/null", "--max-time", "30", "https://pypi.org/simple/pip/")
        if error is None:
            self.ok("PyPI reachable (dependencies)")
        elif os.access(f"{cfg.VENV}/bin/python", os.X_OK):
            self.warn(f"PyPI not reachable: {error} - fine if nothing new must be installed")
        else:
            self.die(f"PyPI not reachable: {error}", "uv downloads the dependencies from pypi.org: set https_proxy")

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
        cfg = self.cfg
        user = cfg.SERVICE_USER
        self.step("user and directories")
        if user_exists(user):
            self.ok(f"user {user} exists")
        else:
            self.run(f"create system user {user}", "useradd", "--system", "--user-group", "--home-dir", cfg.DATA_DIR,
                     "--no-create-home", "--shell", "/usr/sbin/nologin", user)
        make_dir(cfg.DATA_DIR, user, user, 0o750)
        # Files left by a previous installation may belong to an older uid.
        account = pwd.getpwnam(user)
        for top, directories, files in os.walk(cfg.DATA_DIR):
            for name in directories + files:
                os.chown(os.path.join(top, name), account.pw_uid, account.pw_gid, follow_symlinks=False)
        make_dir(cfg.CONF_DIR, "root", user, 0o750)
        make_dir(cfg.INSTALL_DIR, mode=0o755)
        self.ok(f"{cfg.INSTALL_DIR}, {cfg.CONF_DIR} and {cfg.DATA_DIR} ready")

    def install_venv(self, force):
        """The one Python environment of the server and the script, made by
        setup-env.sh: OpenTAXII from this checkout, with the versions of its
        uv.lock."""
        cfg = self.cfg
        python = f"{cfg.VENV}/bin/python"
        self.step("python environment")
        args = ["--env", cfg.VENV, "--config", self.config_path]
        if force:
            args.append("--force")
        if cfg.TAXII_CLIENT == "curl":
            args.append("--no-client")
        self.run(f"{SETUP_ENV} {shlex.join(args)}", "/bin/sh", self.setup_env, *args)
        modules = ["opentaxii", "gunicorn"]
        if "mysql+pymysql" in cfg.databases:
            modules.append("pymysql")
        if "postgresql" in cfg.databases:
            modules.append("psycopg2")
        self.must_output(python, "-c", f"import {', '.join(modules)}")
        versions = self.must_output(python, "-c", "import sys; from importlib.metadata import version as v; "
                                    'print(v("misp-opentaxii"), v("stix2"), v("gunicorn"), '
                                    '"%d.%d.%d" % sys.version_info[:3])')
        opentaxii, stix2, gunicorn, version = read_fields(versions, 4)
        self.ok(f"{cfg.VENV}: Python {version}, misp-opentaxii {opentaxii}, stix2 {stix2}, gunicorn {gunicorn}")
        if cfg.TAXII_CLIENT == "cabby":
            self.need_client()
            self.ok(f"TAXII client: misp-cabby {self.client_ok} in {self.env_dir}")

    def install_tls(self):
        cfg = self.cfg
        cert, key, user = cfg.TLS_CERT, cfg.TLS_KEY, cfg.SERVICE_USER
        self.step("TLS")
        if not is_yes(cfg.TLS):
            self.info(f"TLS=no: the server speaks plain HTTP on {cfg.LOCAL_URL}")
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
            san = f"DNS:{cfg.DOMAIN},DNS:localhost,IP:127.0.0.1"
            if re.fullmatch(r"[0-9.]+", cfg.LISTEN_ADDRESS) and cfg.LISTEN_ADDRESS not in ("0.0.0.0", "127.0.0.1"):
                san += f",IP:{cfg.LISTEN_ADDRESS}"
            self.run(f"create a self-signed certificate for {san}, valid {cfg.TLS_DAYS} days",
                     "openssl", "req", "-x509", "-newkey", "rsa:3072", "-sha256", "-nodes", "-days", cfg.TLS_DAYS,
                     "-subj", f"/CN={cfg.DOMAIN}", "-addext", f"subjectAltName={san}", "-keyout", key, "-out", cert)
            for path in (cert, key):
                shutil.chown(path, "root", user)
            os.chmod(cert, 0o644)
            os.chmod(key, 0o640)
        if not succeeds("runuser", "-u", user, "--", "test", "-r", key):
            self.die(f"user {user} cannot read {key}", f"fix with: chgrp {user} {key} && chmod 0640 {key}")

    def render_server_yml(self, secret):
        cfg = self.cfg
        return f"""---
# Generated by {GENERATOR} from {self.config_path}.
# Edit that file and run "{GENERATOR} install" instead of editing this one.
# OpenTAXII merges this file over its built-in opentaxii/defaults.yml.

domain: {yaml_quote(cfg.DOMAIN)}

support_basic_auth: yes
return_server_error_details: no

auth_api:
  class: opentaxii.auth.sqldb.SQLDatabaseAPI
  parameters:
    db_connection: {yaml_quote(cfg.AUTH_DB_URL)}
    create_tables: yes
    secret: {yaml_quote(secret)}
    token_ttl_secs: {cfg.TOKEN_TTL}

# TAXII 2.1 only.
taxii1: null

taxii2:
  persistence_api:
    class: opentaxii.persistence.sqldb.Taxii2SQLDatabaseAPI
    parameters:
      db_connection: {yaml_quote(cfg.DATA_DB_URL)}
      create_tables: yes
  title: {yaml_quote(cfg.SERVER_TITLE)}
  public_discovery: {"true" if is_yes(cfg.PUBLIC_DISCOVERY) else "false"}
  max_content_length: {cfg.MAX_CONTENT_LENGTH}

logging:
  opentaxii: info
  root: info
"""

    def write_server_config(self):
        cfg = self.cfg
        secret = cfg.AUTH_SECRET
        self.step("server configuration")
        if not secret:
            secret = cfg.server_secret()
            if secret:
                self.info(f"keeping the token signing secret of {cfg.SERVER_YML}")
        if not secret or secret == SECRET_PLACEHOLDER:
            secret = os.urandom(32).hex()
            self.info("generated a new token signing secret")
        self.secrets.append(secret)
        self.install_file(self.render_server_yml(secret), cfg.SERVER_YML, "root", cfg.SERVICE_USER, 0o640)

    def render_unit(self):
        cfg = self.cfg
        if ":" in cfg.LISTEN_ADDRESS:
            bind = f"[{cfg.LISTEN_ADDRESS}]:{cfg.LISTEN_PORT}"
        else:
            bind = f"{cfg.LISTEN_ADDRESS}:{cfg.LISTEN_PORT}"
        tls_args = ""
        if is_yes(cfg.TLS):
            tls_args = f" \\\n    --certfile {cfg.TLS_CERT} \\\n    --keyfile {cfg.TLS_KEY}"
        after = "network.target"
        if "mysql" in cfg.databases:
            after += " mariadb.service mysql.service"
        elif "postgresql" in cfg.databases:
            after += " postgresql.service"
        return f"""# Generated by {GENERATOR} from {self.config_path}.
# Edit that file and run "{GENERATOR} install" instead of editing this one.
[Unit]
Description=OpenTAXII TAXII 2.1 server
Documentation=https://github.com/MISP/OpenTAXII
After={after}

[Service]
User={cfg.SERVICE_USER}
Group={cfg.SERVICE_USER}
Environment=OPENTAXII_CONFIG={cfg.SERVER_YML}
WorkingDirectory={cfg.DATA_DIR}
ExecStart={cfg.VENV}/bin/gunicorn opentaxii.http:app \\
    --workers {cfg.WORKERS} \\
    --timeout {cfg.TIMEOUT} \\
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
        cfg = self.cfg
        self.step("systemd service")
        self.install_file(self.render_unit(), cfg.UNIT_FILE, "root", "root", 0o644)
        self.run("systemctl daemon-reload", "systemctl", "daemon-reload")
        self.run(f"enable {cfg.SERVICE_NAME} at boot", "systemctl", "enable", cfg.SERVICE_NAME)

    def wait_healthy(self):
        cfg = self.cfg
        local = self.sides["local"]
        state = ""
        for attempt in range(1, 31):
            self.http(local, "GET", f"{cfg.LOCAL_URL}/management/health", anonymous=True)
            if self.last.code == 200:
                self.ok(f"{cfg.SERVICE_NAME} answers on {cfg.LOCAL_URL} (after {attempt}s)")
                return
            state = output_of("systemctl", "is-active", cfg.SERVICE_NAME)
            if state in ("failed", "inactive"):
                break
            time.sleep(1)
        self.err(f"{cfg.SERVICE_NAME} is {state or 'unknown'} and does not answer on {cfg.LOCAL_URL}")
        self.http_fail(local, "health check")
        self.show_journal(40)
        raise SystemExit(1)

    def restart_service(self):
        self.step("start")
        self.run(f"restart {self.cfg.SERVICE_NAME}", "systemctl", "restart", self.cfg.SERVICE_NAME)
        self.wait_healthy()

    def do_setup(self):
        """Account, API root and collection from the configuration."""
        cfg = self.cfg
        self.need_side(self.sides["local"])
        self.step("account")
        if not self.server_py("account-ensure", cfg.LOCAL_USER):
            raise SystemExit(1)
        result = self.server_out.strip()
        if result == "created":
            self.ok(f"admin account {cfg.LOCAL_USER} created")
        elif result.startswith("updated"):
            self.ok(f"account {cfg.LOCAL_USER} updated: {result.removeprefix('updated ')}")
        else:
            self.ok(f"account {cfg.LOCAL_USER} already matches the config")

        self.step("API root")
        if not self.server_py("root-ensure", cfg.LOCAL_ROOT_ID, cfg.LOCAL_ROOT_TITLE, cfg.LOCAL_ROOT_DESCRIPTION,
                              cfg.LOCAL_ROOT_PUBLIC):
            raise SystemExit(1)
        root_id, state, default = read_fields(self.server_out, 3)
        self.ok(f"API root {root_id} {state} (default: {default})")
        if not cfg.LOCAL_ROOT_ID:
            self.info(f"set LOCAL_ROOT_ID={root_id} in {self.config_path} to pin it")

        self.step("collection")
        if not cfg.LOCAL_COLLECTION_ID and not cfg.LOCAL_COLLECTION_TITLE:
            self.info(f"no LOCAL_COLLECTION_ID or LOCAL_COLLECTION_TITLE: no collection created "
                      f"(later: {self.invoked_as} collection-add TITLE)")
            self.setup_collection = ""
        else:
            if not self.server_py("collection-ensure", root_id, cfg.LOCAL_COLLECTION_ID, cfg.LOCAL_COLLECTION_TITLE,
                                  cfg.LOCAL_COLLECTION_DESCRIPTION, cfg.LOCAL_COLLECTION_ALIAS,
                                  cfg.LOCAL_COLLECTION_PUBLIC, cfg.LOCAL_COLLECTION_PUBLIC_WRITE):
                raise SystemExit(1)
            collection_id, state, _ = read_fields(self.server_out, 3)
            self.ok(f"collection {collection_id} {state}")
            if not cfg.LOCAL_COLLECTION_ID:
                self.info(f"set LOCAL_COLLECTION_ID={collection_id} in {self.config_path} to pin it")
            self.setup_collection = collection_id
        self.setup_root = root_id

    def setup_summary(self):
        cfg = self.cfg
        root_url = f"{cfg.LOCAL_URL}/taxii2/{self.setup_root}/"
        self.step("summary")
        self.info(f"discovery:   {self.sides['local'].discovery_url}")
        self.info(f"API root:    {root_url}")
        if self.setup_collection:
            self.info(f"objects:     {resource_url(root_url, 'objects1', self.setup_collection)}")
        self.info(f"account:     {cfg.LOCAL_USER} (password: LOCAL_PASSWORD)")
        if is_yes(cfg.TLS):
            self.info(f"certificate: {cfg.TLS_CERT} (curl --cacert {cfg.TLS_CERT} ...)")

    def install(self, force):
        self.lock()
        self.need_side(self.sides["local"])
        self.preflight()
        self.install_packages()
        self.create_user_and_dirs()
        self.install_venv(force)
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
        cfg = self.cfg
        self.lock()
        if not os.path.isfile(cfg.SERVER_YML) or not os.access(f"{cfg.VENV}/bin/python", os.X_OK):
            self.die("OpenTAXII is not installed", f"run: {self.invoked_as} install")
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
        cfg = self.cfg
        title = args.title or cfg.LOCAL_COLLECTION_TITLE
        description = args.description or cfg.LOCAL_COLLECTION_DESCRIPTION
        public = "yes" if args.public else cfg.LOCAL_COLLECTION_PUBLIC
        public_write = "yes" if args.public_write else cfg.LOCAL_COLLECTION_PUBLIC_WRITE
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
            self.die("no API root", f"run: {self.invoked_as} setup")
        if not self.server_py("collection-add", root_id, args.id or "", title, description, args.alias or "",
                              public, public_write):
            raise SystemExit(1)
        collection_id = read_fields(self.server_out, 2)[0]
        root_url = f"{cfg.LOCAL_URL}/taxii2/{root_id}/"
        self.ok(f"collection '{title}' created: {collection_id}")
        self.info(f"objects URL: {resource_url(root_url, 'objects1', collection_id)}")
        self.info(f"to use it with copy/pull/push, set LOCAL_COLLECTION_ID={collection_id} in {self.config_path}")


class Transfers:
    """sync, copy, pull and push: the transfer state (watermarks, refused
    objects) and running a TransferJob with the TAXII client or curl."""

    def rejects_file(self):
        return self.log_path.removesuffix(".log") + "-rejected.jsonl"

    def open_state(self):
        """STATE_DIR exists and is writable; when it cannot be, use one in
        the home directory of the user."""
        cfg = self.cfg
        if self.state_ok:
            return
        if not is_writable_dir(cfg.STATE_DIR):
            fallback = user_state_dir("state")
            self.warn(f"cannot write to {cfg.STATE_DIR}: transfer state goes to {fallback}")
            cfg.STATE_DIR = fallback
            os.makedirs(cfg.STATE_DIR, exist_ok=True)
        os.chmod(cfg.STATE_DIR, 0o700)
        self.state_ok = True

    def refused_index(self, side):
        """Path of the index of the objects the SIDE collection refused."""
        self.open_state()
        return state_file(self.cfg.STATE_DIR, f"refused-{side.collection_id}", side.collection_url)

    def collection_empty(self, side):
        """The SIDE collection holds no object. False when it holds some or
        cannot be read."""
        if not self.fetch(side, "objects1", side.collection_id):
            self.detail(f"cannot read the {side} collection to see whether it is empty")
            return False
        try:
            return first_id(parse_page(self.body)[0]) == "-"
        except (TaxiiError, ValueError, TypeError, AttributeError):
            return False

    def plan_watermark(self, src, dst, options):
        """The Watermark of a copy from SRC to DST; sets options.added_after
        where the copy starts."""
        self.open_state()
        watermark = Watermark(self.cfg.STATE_DIR, src.collection_url, dst.collection_url, options.match)
        saved = watermark.saved
        self.detail(f"watermark file: {watermark.path} ({saved or 'empty'})")
        if options.full:
            watermark.base = ""
            self.info("--full: reading every object" + (f" (ignoring the watermark {saved})" if saved else ""))
        elif options.added_after:
            if saved and options.added_after > saved:
                watermark.may_move = False
                self.info(f"--added-after is later than the watermark ({saved}): this run leaves it as it is")
        elif not saved:
            self.info("first copy of this collection: reading every object")
        elif self.collection_empty(dst):
            self.warn(f"the {dst} collection is empty, yet objects up to {saved} were copied before "
                      "(purged or recreated?): reading every object")
            watermark.base = ""
        else:
            options.added_after = saved
            self.info(f"incremental: objects added to {src} after {saved} (--full reads every object)")
        return watermark

    def save_watermark(self, watermark):
        """After a copy that read every page, remember where the next one
        starts."""
        if not watermark.may_move:
            return
        if not self.totals.complete:
            self.info("watermark unchanged: this run did not read every page")
            return
        new = watermark.next(self.totals)
        if not new or new == watermark.saved:
            self.detail(f"watermark unchanged ({watermark.saved or 'none'})")
            return
        watermark.store(new, self.command)
        self.ok(f"watermark: the next sync reads objects added after {new}")

    def run_job(self, job, prefix, sides):
        """Run JOB through the TAXII client when it handles every one of
        SIDES, else with curl. PREFIX: the command that goes on with it."""
        report = TransferReport(self, prefix)
        if all(self.use_client(side) for side in sides):
            self.info(f"TAXII requests through: TAXII client misp-cabby {self.client_ok}")
            self.client_transfer(job, report)
            return
        self.info("TAXII requests through: curl")
        if job.options.precheck:
            self.warn("--precheck works with the TAXII client only: ignored")
            job.options.precheck = False
        run_transfer(job, lambda ref: CurlCollection(self, self.sides[ref.side]), self.totals, report)

    def transfer_summary(self, kind, unit="pages", watermark=None):
        totals = self.totals
        self.step("summary")
        self.info(f"{totals.pages} {unit}, {totals.read} objects read")
        if kind != "push":
            return
        if totals.present > 0:
            self.info(f"{totals.present} already in the destination (--precheck): not sent")
        if totals.skipped > 0:
            self.info(f"{totals.skipped} skipped: refused in an earlier run (--retry-refused sends them again)")
        if totals.failed > 0:
            self.warn(f"{totals.ok} accepted, {totals.failed} refused, {totals.pending} pending")
            if self.rejects:
                self.info(f"refused objects: {self.rejects} (after fixing them: {self.invoked_as} push DST "
                          f"{self.rejects})")
            if watermark is not None and watermark.moved:
                self.info("the next sync starts after them: to try them again, push that file or use --full")
            self.die("some objects were refused: see the WARN lines above")
        self.ok(f"{totals.ok} accepted, {totals.pending} pending")

    def cmd_copy(self, args, src=None, dst=None):
        cfg = self.cfg
        src, dst = self.sides[src or args.src], self.sides[dst or args.dst]
        options = PullOptions.from_args(args, cfg.PAGE_LIMIT)
        if src is dst:
            self.usage_error("SRC and DST must differ")
        self.need_side(src)
        self.need_side(dst)
        self.step("collections")
        if not self.resolve_collection(src) or not self.resolve_collection(dst):
            raise SystemExit(1)
        if not self.collection_access(src, "read") or not self.collection_access(dst, "write"):
            raise SystemExit(1)
        self.step(f"copy {src} to {dst}")
        watermark = self.plan_watermark(src, dst, options)
        job = TransferJob(options, source=src.ref(), destination=dst.ref(), rejects=self.rejects_file(),
                          refused=self.refused_index(dst), skip_refused=options.skip_refused(cfg.SKIP_REFUSED))
        prefix = f"{self.invoked_as} copy {src} {dst}{options.resume_args(cfg.PAGE_LIMIT)}"
        self.run_job(job, prefix, (src, dst))
        self.save_watermark(watermark)
        self.transfer_summary("push", watermark=watermark)

    def cmd_sync(self, args):
        self.cmd_copy(args, "remote", "local")

    def cmd_pull(self, args):
        src, out = self.sides[args.src], args.file or "-"
        options = PullOptions.from_args(args, self.cfg.PAGE_LIMIT)
        self.need_side(src)
        to_stdout = out == "-"
        if not to_stdout:
            if not options.next:
                open(out, "w").close()
            else:
                self.info(f"--next given: appending to {out}")
        self.step("collection")
        if not self.resolve_collection(src) or not self.collection_access(src, "read"):
            raise SystemExit(1)
        self.step(f"pull from {src}")
        prefix = (f"{self.invoked_as} pull {src} {shlex.quote(args.file) if args.file else ''}"
                  f"{options.resume_args(self.cfg.PAGE_LIMIT)}")
        job = TransferJob(options, source=src.ref(), out=out)
        if to_stdout:
            # The helper's standard output carries its progress events: it
            # gets ours as another file descriptor.
            sys.stdout.flush()
            job.out_fd = os.dup(sys.stdout.fileno())
        try:
            self.run_job(job, prefix, (src,))
        finally:
            if job.out_fd >= 0:
                os.close(job.out_fd)
        self.transfer_summary("pull")
        if not to_stdout:
            self.ok(f"saved to {out} (one envelope per line, {human_size(os.path.getsize(out))})")

    def cmd_push(self, args):
        cfg = self.cfg
        dst, path = self.sides[args.dst], args.file
        batch = cfg.PUSH_BATCH if args.batch is None else args.batch
        if not os.access(path, os.R_OK):
            self.usage_error(f"cannot read {path}")
        if not POSITIVE.fullmatch(batch):
            self.usage_error("--batch must be a positive number")
        if not POSITIVE.fullmatch(args.start):
            self.usage_error("--start must be a positive number")
        self.need_side(dst)
        self.step(f"read {path}")
        try:
            objects = read_objects(path)
        except (OSError, TaxiiError) as error:
            self.err(str(error))
            self.die(f"cannot read {path}")
        self.info(f"{len(objects)} objects in {len(batches(objects, int(batch)))} batches of up to {batch}")
        self.step("collection")
        if not self.resolve_collection(dst) or not self.collection_access(dst, "write"):
            raise SystemExit(1)
        self.step(f"push to {dst}")
        job = TransferJob(PullOptions(strict=args.strict), destination=dst.ref(), file=path, batch=int(batch),
                          start=int(args.start), rejects=self.rejects_file(), refused=self.refused_index(dst))
        prefix = f"{self.invoked_as} push {dst} {shlex.quote(path)} --batch {batch}"
        self.run_job(job, prefix, (dst,))
        self.totals.read = len(objects)
        self.transfer_summary("push", "batches")


class Service:
    """status, logs, start, stop, restart, backup, uninstall, purge,
    reinstall and config."""

    def cmd_status(self, args):
        cfg, me = self.cfg, self.invoked_as
        name = cfg.SERVICE_NAME
        self.step("service")
        if not os.path.isfile(cfg.UNIT_FILE):
            self.warn(f"{name} is not installed ({cfg.UNIT_FILE} missing)")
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
        python = f"{cfg.VENV}/bin/python"
        if os.access(python, os.X_OK):
            versions = output_of(python, "-c", "import sys; from importlib.metadata import version as v; "
                                 'print(v("misp-opentaxii"), v("stix2"), v("gunicorn"), '
                                 '"%d.%d.%d" % sys.version_info[:3])')
            opentaxii, stix2, gunicorn, version = read_fields(versions or "? ? ? ?", 4)
            self.info(f"misp-opentaxii {opentaxii}, stix2 {stix2}, gunicorn {gunicorn}, Python {version} "
                      f"({cfg.VENV}), script {CTL_VERSION}")
        if self.client_mode == "curl":
            self.info(f"TAXII requests: curl (TAXII_CLIENT={cfg.TAXII_CLIENT})")
        elif self.client_installed():
            self.info(f"TAXII client: misp-cabby {self.client_version()} in {self.env_dir}")
        else:
            self.warn(f"TAXII client: not installed in {self.env_dir} (run {self.setup_env})")
        if is_yes(cfg.TLS) and os.path.isfile(cfg.TLS_CERT):
            end = output_of("openssl", "x509", "-noout", "-enddate", "-in", cfg.TLS_CERT)
            self.info(f"TLS certificate {cfg.TLS_CERT}: {end.replace('notAfter=', 'valid until ')}")
        local = self.sides["local"]
        self.http(local, "GET", f"{cfg.LOCAL_URL}/management/health", anonymous=True)
        if self.last.code == 200:
            self.ok(f"health {cfg.LOCAL_URL}: HTTP 200 in {secs(self.last.seconds)}")
        else:
            self.http_fail(local, "health")
        if os.path.isdir(cfg.DATA_DIR):
            self.info(f"data: {(output_of('du', '-sh', cfg.DATA_DIR).split() or ['?'])[0]} in {cfg.DATA_DIR}")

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

    def cmd_restart(self, args):
        self.lock()
        self.restart_service()

    # start restarts a running service: the same command.
    cmd_start = cmd_restart

    def cmd_stop(self, args):
        name = self.cfg.SERVICE_NAME
        self.lock()
        self.step("stop")
        self.run(f"stop {name}", "systemctl", "stop", name)
        self.ok(f"{name} stopped (it starts again at boot; '{self.invoked_as} uninstall' removes it)")

    def make_backup(self):
        cfg = self.cfg
        self.step("backup")
        base = f"opentaxii-backup-{stamp_now()}"
        stage = f"{self.tmp}/backup/{base}"
        out = f"{cfg.BACKUP_DIR}/{base}.tar.gz"
        os.makedirs(f"{stage}/data", exist_ok=True)
        os.makedirs(cfg.BACKUP_DIR, exist_ok=True)
        # (path, name in the archive, with its content)
        entries = [(stage, base, False)]
        if os.path.isdir(cfg.CONF_DIR):
            entries.append((cfg.CONF_DIR, f"{base}/conf", True))
        entries.append((self.config_path, f"{base}/opentaxii-ctl.conf", True))
        if os.path.isdir(cfg.STATE_DIR):
            entries.append((cfg.STATE_DIR, f"{base}/state", True))
        entries.append((f"{stage}/data", f"{base}/data", False))
        if os.path.isdir(cfg.DATA_DIR):
            for name in sorted(os.listdir(cfg.DATA_DIR)):
                path = os.path.join(cfg.DATA_DIR, name)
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
        if not cfg.AUTH_DB_URL.startswith("sqlite") or not cfg.DATA_DB_URL.startswith("sqlite"):
            self.warn("the databases are not SQLite files: back them up with the database tools (mysqldump, pg_dump)")
        with open_private(out, "wb") as stream, tarfile.open(fileobj=stream, mode="w:gz") as tar:
            for path, name, recursive in entries:
                tar.add(path, arcname=name, recursive=recursive)
        self.ok(f"backup: {out} ({human_size(os.path.getsize(out))})")
        self.info(f"restore: tar -xzf {out}, then copy conf/ to {cfg.CONF_DIR}, data/ to {cfg.DATA_DIR} "
                  f"and state/ to {cfg.STATE_DIR}")

    def cmd_backup(self, args):
        self.lock()
        self.make_backup()

    def remove_service(self):
        cfg = self.cfg
        name = cfg.SERVICE_NAME
        self.step("remove service")
        if os.path.isfile(cfg.UNIT_FILE) or succeeds("systemctl", "cat", name):
            if self.try_run("systemctl", "disable", "--now", name):
                self.warn(f"could not stop {name} cleanly (see the log)")
            if os.path.lexists(cfg.UNIT_FILE):
                os.remove(cfg.UNIT_FILE)
            self.run("systemctl daemon-reload", "systemctl", "daemon-reload")
            succeeds("systemctl", "reset-failed", name)
            self.ok(f"service {name} stopped and removed")
        else:
            self.ok(f"no {name} service")

    def cmd_uninstall(self, args):
        cfg, me = self.cfg, self.invoked_as
        self.lock()
        self.remove_service()
        self.step("remove files")
        self.safe_rm(cfg.INSTALL_DIR)
        self.info(f"kept: {cfg.CONF_DIR} (configuration, TLS), {cfg.DATA_DIR} (data), user {cfg.SERVICE_USER}")
        self.info(f"the Python environment {cfg.VENV} went with {cfg.INSTALL_DIR}, TAXII client included: "
                  f"{self.setup_env} sets it up again")
        self.info(f"'{me} install' reinstalls with the same data; '{me} purge' removes everything")

    def purge(self, backup):
        cfg = self.cfg
        self.lock()
        self.warn(f"purge deletes: service {cfg.SERVICE_NAME}, {cfg.INSTALL_DIR} (Python environment), {cfg.CONF_DIR} "
                  f"(configuration and "
                  f"TLS key), {cfg.DATA_DIR} (all accounts, collections and objects), {cfg.STATE_DIR} "
                  f"(sync watermarks), user {cfg.SERVICE_USER}")
        if not backup:
            self.warn("--no-backup: nothing will be kept")
        self.confirm("This cannot be undone.", "purge")
        if backup and (os.path.isdir(cfg.DATA_DIR) or os.path.isdir(cfg.CONF_DIR)):
            self.make_backup()
        self.remove_service()
        self.step("remove files")
        for path in (cfg.INSTALL_DIR, cfg.CONF_DIR, cfg.DATA_DIR, cfg.STATE_DIR):
            self.safe_rm(path)
        if user_exists(cfg.SERVICE_USER):
            self.run(f"delete user {cfg.SERVICE_USER}", "userdel", cfg.SERVICE_USER)
        if not cfg.AUTH_DB_URL.startswith("sqlite") or not cfg.DATA_DB_URL.startswith("sqlite"):
            self.warn(f"the external databases were not dropped: {self.redact(cfg.databases)}")
        if os.path.exists("/tmp/auth.db") or os.path.exists("/tmp/data.db"):
            self.info("/tmp/auth.db and /tmp/data.db are OpenTAXII defaults from commands run without "
                      "OPENTAXII_CONFIG; delete them by hand if unused")
        self.info(f"kept: the run logs in {cfg.LOG_DIR} and {self.config_path}")

    def cmd_purge(self, args):
        self.purge(backup=not args.no_backup)

    def cmd_reinstall(self, args):
        self.lock()
        self.need_side(self.sides["local"])
        if args.purge:
            self.purge(backup=not args.no_backup)
        else:
            self.remove_service()
            self.step("remove files")
            self.safe_rm(self.cfg.INSTALL_DIR)
        self.install(args.force)

    def cmd_config(self, args):
        print("\n".join(self.config_lines()))


class Report:
    """report: system, configuration, service, a live check and the recent
    run logs in one file, secrets redacted."""

    def cmd_report(self, args):
        cfg = self.cfg
        out = f"{cfg.LOG_DIR}/report-{stamp_now()}.txt"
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
        capture("df", "-h", os.path.dirname(cfg.INSTALL_DIR), os.path.dirname(cfg.DATA_DIR), "/tmp")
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
        capture("ls", "-la", cfg.INSTALL_DIR, cfg.CONF_DIR, f"{cfg.CONF_DIR}/tls", cfg.DATA_DIR)
        capture("id", cfg.SERVICE_USER)
        section(f"Python environment {cfg.VENV} (TAXII_CLIENT={cfg.TAXII_CLIENT}, this run: {self.client_mode})")
        capture("ls", "-ld", self.env_dir)
        for env in dict.fromkeys(os.path.realpath(path) for path in (cfg.VENV, self.env_dir)):
            if os.access(f"{env}/bin/python", os.X_OK):
                capture(f"{env}/bin/python", "-c", LIST_PACKAGES)
            else:
                add(f"no environment in {env}: run {self.setup_env}")
        section(cfg.UNIT_FILE)
        capture("cat", cfg.UNIT_FILE)
        section(cfg.SERVER_YML)
        capture("cat", cfg.SERVER_YML)
        section("TLS certificate")
        if os.path.isfile(cfg.TLS_CERT):
            capture("openssl", "x509", "-noout", "-subject", "-issuer", "-dates", "-ext", "subjectAltName",
                    "-in", cfg.TLS_CERT)
        else:
            add(f"no {cfg.TLS_CERT}")
        capture("ls", "-la", "/tmp/auth.db", "/tmp/data.db")

        section(f"transfer state ({cfg.STATE_DIR})")
        capture("ls", "-la", cfg.STATE_DIR)
        for path in sorted(glob.glob(f"{cfg.STATE_DIR}/watermark-*")):
            if os.path.isfile(path):
                add(f"--- {path}")
                add(read(path))
        for path in sorted(glob.glob(f"{cfg.STATE_DIR}/refused-*")):
            if os.path.isfile(path):
                add(f"--- {path}: {len(read(path).splitlines())} refused objects")

        section("service")
        capture("systemctl", "status", "--no-pager", "-l", "-n", "0", cfg.SERVICE_NAME)
        capture("systemctl", "show", "-p", "ActiveState,SubState,Result,ExecMainStatus,NRestarts,ActiveEnterTimestamp",
                cfg.SERVICE_NAME)
        section("journal (last 300 lines)")
        capture("journalctl", "-u", cfg.SERVICE_NAME, "-n", "300", "--no-pager", "-o", "short-iso")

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
        with open_private(out) as stream:
            stream.write(report)
        self.ok(f"report: {out} ({human_size(len(report.encode()))})")
        self.info("secrets from the config and the token signing secret are replaced by ***; "
                  "skim it before sending")


class Ctl(Output, Processes, Http, TaxiiRequests, Checks, Installation, Transfers, Service, Report):
    """One run: configuration, log, temporary files, and the state its parts
    share. Methods named cmd_* are the commands."""

    def __init__(self, options):
        self.invoked_as = sys.argv[0]
        self.prog = os.path.basename(self.invoked_as)
        self.script_path = os.path.realpath(__file__)
        self.script_dir = os.path.dirname(self.script_path)
        self.env_dir = os.path.join(self.script_dir, ENV_NAME)
        self.env_python = f"{self.env_dir}/bin/python"
        self.setup_env = os.path.join(self.script_dir, SETUP_ENV)
        self.config_path = options.config or ""
        self.verbose = options.verbose
        self.debug = options.debug
        self.assume_yes = options.yes
        self.force_curl = options.curl
        self.command = options.command
        # Output
        self.step_name = "start"
        self.start_time = self.step_start = time.monotonic()
        self.log_path = ""
        self.log_stream = None
        self.secrets = []
        self.check_failed = 0
        self.resume_hint = ""
        # Configuration: load_config
        self.cfg = Config(CONFIG_DEFAULTS)
        self.client_mode = ""
        self.sides = {}
        # Processes
        self.tmp = ""
        self.lock_stream = None
        self.run_out = ""
        self.server_out = ""
        self.setup_root = ""
        self.setup_collection = ""
        # HTTP and TAXII requests
        self.last = HttpResult()
        self.body = b""
        self.fetch_via = ""
        self.client_err = ""
        self.client_ok = ""
        self.client_http_warned = set()
        # Transfers
        self.totals = TransferStats()
        self.rejects = ""
        self.state_ok = False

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
        try:
            cfg, unknown = Config.parse(text, path)
        except ConfigError as error:
            self.die(f"cannot read {path}: {error}",
                     "shell syntax: KEY=value; quote values that hold spaces or $ ` \" \\ "
                     "with single quotes: LOCAL_PASSWORD='p@ss $word'")
        # Settings in the file that the script does not know: typos.
        for name in unknown:
            if name in OBSOLETE_KEYS:
                self.warn(f"{name} in {path} is no longer used: setup-env.sh installs OpenTAXII from this "
                          "checkout, with the versions of its uv.lock")
            else:
                self.warn(f"unknown setting {name} in {path} (typo?)")
        cfg.derive()
        problems = cfg.problems()
        if problems:
            for problem in problems:
                self.err(f"config: {problem}")
            self.die(f"fix {path} and run again")
        self.cfg = cfg
        self.client_mode = "curl" if self.force_curl else cfg.TAXII_CLIENT
        self.secrets = cfg.secrets()
        self.sides = {"local": LocalSide(cfg, self.invoked_as), "remote": RemoteSide(cfg, self.invoked_as)}

    def config_lines(self):
        return self.cfg.lines() + [f"{'(this run) TAXII requests':<30} {self.client_mode}"]

    # -- The run -------------------------------------------------------------

    def init_run(self):
        cfg = self.cfg
        self.tmp = tempfile.mkdtemp(prefix="opentaxii-ctl.")
        if not is_writable_dir(cfg.LOG_DIR):
            cfg.LOG_DIR = user_state_dir()
            if not is_writable_dir(cfg.LOG_DIR):
                cfg.LOG_DIR = f"{tempfile.gettempdir()}/opentaxii-ctl-{os.geteuid()}"
                os.makedirs(cfg.LOG_DIR, exist_ok=True)
        os.chmod(cfg.LOG_DIR, 0o700)
        self.log_path = f"{cfg.LOG_DIR}/{stamp_now()}-{self.command}.log"
        # As on stderr: a STIX id in a message may not be valid UTF-8.
        self.log_stream = open_private(self.log_path, "a", errors="backslashreplace")
        latest = f"{cfg.LOG_DIR}/latest.log"
        link = f"{latest}.{os.getpid()}"
        os.symlink(os.path.basename(self.log_path), link)
        os.replace(link, latest)
        # Keep the newest LOG_KEEP run logs (and their traces).
        for old in self.run_logs()[int(cfg.LOG_KEEP):]:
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
                print(f"  log:     {self.log_path}\n  support: {self.invoked_as} report", file=sys.stderr)
        if self.tmp and os.path.isdir(self.tmp):
            shutil.rmtree(self.tmp, ignore_errors=True)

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
        except UsageError as error:
            print_usage_error(self.prog, error)
            rc = 2
        except SystemExit as exc:
            rc = exit_code(exc.code)
        except KeyboardInterrupt:
            rc = 130
        except Exception as exc:
            self.on_error(exc)
            rc = 1
        self.finish(rc)
        return rc


# ---------------------------------------------------------------------------
# Command line. build_parser() describes every command and option; "help"
# shows them by section (help_text).
# ---------------------------------------------------------------------------

SECTION_INSTALL = "Install and set up"
SECTION_CHECK = "Check and inspect"
SECTION_MOVE = "Move objects (SRC and DST are local or remote)"
SECTION_SERVICE = "Service and removal"
SECTION_SUPPORT = "Support"
HELP_WIDTH = 79
HELP_INTRO = """\
opentaxii-ctl {version} - install, check and feed an OpenTAXII (TAXII 2.1) server

Usage: {prog} [options] COMMAND [arguments]
       {prog} COMMAND -h       options of one command
"""
MOVE_NOTES = (
    "sync and copy are incremental: after a run that read every page, they save the latest date_added seen "
    "(watermark, in STATE_DIR) and the next run asks only for objects added after it. One watermark per source "
    "collection, destination collection and set of --match filters.",
    "When a server refuses a page because of invalid objects, sync, copy and push retry that page object by "
    "object, keep the refused objects in a -rejected.jsonl file next to the run log, and go on. --strict stops "
    "instead.",
    "When a page gets no answer within HTTP_TIMEOUT, or HTTP 502, 503 or 504 from a proxy, sync, copy and pull "
    "ask for it again after 30 seconds, then 1, 2, 4 and 8 minutes.",
)
CLOSING_NOTES = (
    "TAXII requests go through the TAXII client misp-cabby (TAXII_CLIENT=cabby), which setup-env.sh installs in "
    "the Python environment of the server, INSTALL_DIR/venv (venv/ next to the script links to it). Run "
    "setup-env.sh, or install, after a git pull: the server runs OpenTAXII from this checkout, with the versions "
    "of its uv.lock. When the TAXII client fails without an answer from the server, the script repeats the request "
    "with curl and shows what curl sees (TLS or connection error). curl handles the requests itself with --curl, "
    "TAXII_CLIENT=curl, and for http:// URLs, which misp-cabby refuses.",
    "Each run logs to LOG_DIR (default /var/log/opentaxii-ctl; latest.log is the last run). On failure the "
    "script prints the failed step and command.",
)
GLOBAL_DEFAULTS = {"config": "", "verbose": False, "debug": False, "yes": False, "curl": False}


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
                       help="show the output of apt, setup-env.sh, systemctl and HTTP details")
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
    parser.add_argument("-h", "--help", action="store_true", help="this help")
    commands = parser.add_subparsers(dest="command", metavar="COMMAND")
    # For help_text: the commands by section, and the options every command
    # shares.
    parser.sections = {}
    parser.shared = {"global": common, "transfer": (pull, copy)}

    def command(name, description, section, parents=(), root=False):
        """A command; ROOT: it must run as root."""
        sub = commands.add_parser(name, prog=f"{prog} {name}", description=description, help=description,
                                  parents=[common, *parents])
        sub.set_defaults(needs_root=root)
        if section:
            parser.sections.setdefault(section, []).append((name, sub))
        return sub

    command("help", "this help", None)
    sub = command("install", "packages, Python environment (setup-env.sh: OpenTAXII from this checkout), TLS, "
                             "server config, systemd service, then account, API root and collection from the config; "
                             "rerun it after changing the config or a git pull",
                  SECTION_INSTALL, root=True)
    sub.add_argument("--force", action="store_true", help="recreate the Python environment")
    command("setup", "only (re)create the account, API root and collection; stores LOCAL_PASSWORD on the server",
            SECTION_INSTALL, root=True)
    sub = command("collection-add", "add a local collection (defaults: LOCAL_COLLECTION_*)", SECTION_INSTALL,
                  root=True)
    sub.add_argument("title", nargs="?", metavar="TITLE")
    sub.add_argument("description", nargs="?", metavar="DESCRIPTION")
    sub.add_argument("--id", metavar="UUID", help="collection ID (default: random)")
    sub.add_argument("--alias", metavar="ALIAS")
    sub.add_argument("--public", action="store_true", help="anyone may read it")
    sub.add_argument("--public-write", action="store_true", help="anyone may write to it")

    sub = command("check", "service, TLS, credentials and collection access", SECTION_CHECK)
    sub.add_argument("what", nargs="?", choices=("local", "remote", "all"), default="all")
    command("status", "service, versions, collections, object counts", SECTION_CHECK, root=True)
    sub = command("collections", "list collections", SECTION_CHECK)
    sub.add_argument("what", nargs="?", choices=("local", "remote", "all"), default="all")
    command("config", "effective configuration, secrets hidden", SECTION_CHECK)
    sub = command("logs", "server journal", SECTION_CHECK, root=True)
    sub.add_argument("lines", nargs="?", metavar="LINES", help="number of lines (default: 100)")
    sub.add_argument("-f", "--follow", action="store_true", help="follow the journal")

    command("sync", "copy remote local", SECTION_MOVE, (pull, copy))
    sub = command("copy", "read SRC page by page, push each page to DST", SECTION_MOVE, (pull, copy))
    sub.add_argument("src", choices=SIDES, metavar="SRC", help="local or remote")
    sub.add_argument("dst", choices=SIDES, metavar="DST", help="local or remote")
    sub = command("pull", "save SRC as JSON lines, one envelope per page (FILE omitted or -: standard output)",
                  SECTION_MOVE, (pull,))
    sub.add_argument("src", choices=SIDES, metavar="SRC", help="local or remote")
    sub.add_argument("file", nargs="?", metavar="FILE", help="output file (omitted or -: standard output)")
    sub = command("push", "push a JSON file (envelope, bundle, object list) or JSON lines, N objects per request",
                  SECTION_MOVE)
    sub.add_argument("dst", choices=SIDES, metavar="DST", help="local or remote")
    sub.add_argument("file", metavar="FILE")
    sub.add_argument("--batch", metavar="N", help="objects per request (default: PUSH_BATCH)")
    sub.add_argument("--start", metavar="N", default="1", help="start at this batch")
    sub.add_argument("--strict", action="store_true",
                     help="stop at the first batch the destination refuses, instead of retrying it "
                          "object by object")

    command("start", "start the service", SECTION_SERVICE, root=True)
    command("stop", "stop the service", SECTION_SERVICE, root=True)
    command("restart", "restart the service", SECTION_SERVICE, root=True)
    command("backup", "configuration and databases to BACKUP_DIR", SECTION_SERVICE, root=True)
    command("uninstall", "remove service and Python environment; keep config, data, user", SECTION_SERVICE,
            root=True)
    sub = command("reinstall", "uninstall + install; --purge starts from scratch", SECTION_SERVICE, root=True)
    sub.add_argument("--purge", action="store_true", help="start from scratch: purge first")
    sub.add_argument("--no-backup", action="store_true", help="with --purge: no backup first")
    sub.add_argument("--force", action="store_true", help="recreate the Python environment")
    sub = command("purge", "remove service, Python environment, config, TLS, data and user (backup first unless "
                           "--no-backup)", SECTION_SERVICE, root=True)
    sub.add_argument("--no-backup", action="store_true", help="do not back up first")
    command("report", "bundle system info, config, service state, journal, a live check and the recent run "
                      "logs into one file, secrets redacted", SECTION_SUPPORT, root=True)
    command("version", "version of the script", SECTION_SUPPORT)
    return parser


def help_item(term, text, indent, width):
    """Help lines: TERM, indented, then TEXT wrapped in a column WIDTH
    characters after the indent (below TERM when TERM is longer)."""
    column = indent + width + 1
    lines = textwrap.wrap(text, HELP_WIDTH - column) or [""]
    head = " " * indent + term
    if len(head) >= column:
        return [head] + [" " * column + line for line in lines]
    return [head.ljust(column) + lines[0]] + [" " * column + line for line in lines[1:]]


def option_term(action):
    """-c, --config FILE"""
    term = ", ".join(action.option_strings)
    if action.nargs != 0:
        term += f" {action.metavar or action.dest.upper()}"
    return term


def synopsis(name, sub, common, transfer):
    """NAME and its own arguments: copy SRC DST [OPTIONS], where [OPTIONS]
    stands for the TRANSFER options; the COMMON options are left out."""
    # argparse lists the arguments of a parser in _actions only. A parser
    # shares the action objects of its parents.
    global_options = {id(action) for action in common._actions}
    transfer_options = {id(action) for parent in transfer for action in parent._actions}
    words = [name]
    options = False
    for action in sub._actions:
        if isinstance(action, argparse._HelpAction) or id(action) in global_options:
            continue
        if id(action) in transfer_options:
            options = True
            continue
        if not action.option_strings:
            word = action.metavar or "|".join(action.choices or ()) or action.dest.upper()
            words.append(f"[{word}]" if action.nargs == "?" else word)
        elif action.nargs == 0:
            words.append(f"[{action.option_strings[0]}]")
        else:
            words.append(f"[{action.option_strings[0]} {action.metavar or action.dest.upper()}]")
    if options:
        words.append("[OPTIONS]")
    return " ".join(words)


def help_text(parser, prog):
    """The text of "help": every command and option, from PARSER."""
    common = parser.shared["global"]
    transfer = parser.shared["transfer"]
    lines = [HELP_INTRO.format(version=CTL_VERSION, prog=prog), "Options (before or after the command):"]
    help_option = next(action for action in parser._actions if "--help" in action.option_strings)
    for action in [*common._actions, help_option]:
        lines += help_item(option_term(action), action.help, 2, 19)
    for section, commands in parser.sections.items():
        lines += ["", f"{section}:"]
        for name, sub in commands:
            lines += help_item(synopsis(name, sub, common, transfer), sub.description, 2, 31)
        if section != SECTION_MOVE:
            continue
        for options in transfer:
            group = options._action_groups[-1]
            lines.append(f"  {group.title.replace('options', 'OPTIONS', 1)}:")
            for action in group._group_actions:
                lines += help_item(option_term(action), action.help, 4, 20)
        for note in MOVE_NOTES:
            lines += textwrap.wrap(note, HELP_WIDTH, initial_indent="  ", subsequent_indent="  ")
    for note in CLOSING_NOTES:
        lines += [""] + textwrap.wrap(note, HELP_WIDTH)
    return "\n".join(lines) + "\n"


def run_in_env(argv):
    """Run the script again with ARGV and the Python of its environment
    (ENV_NAME next to it, made by setup-env.sh), unless it already runs
    there or there is none."""
    env = os.path.join(os.path.dirname(os.path.realpath(__file__)), ENV_NAME)
    python = f"{env}/bin/python"
    if (os.environ.get("OPENTAXII_CTL_ENV") == env or os.path.realpath(sys.prefix) == os.path.realpath(env)
            or not os.access(python, os.X_OK)):
        return
    # Marks the second run: a broken environment cannot make it start again.
    os.environ["OPENTAXII_CTL_ENV"] = env
    try:
        os.execv(python, [python, sys.argv[0], *argv])
    except OSError:
        pass


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["_client"]:
        client_main(argv[1:])
        return 0
    if argv[:1] == ["_server"]:
        server_main(argv[1:])
        return 0
    run_in_env(argv)
    # After run_in_env: an older system Python (3.10 on Ubuntu 22.04) runs the
    # script again with the Python of the environment.
    if sys.version_info < (3, 11):
        sys.exit("opentaxii-ctl needs Python 3.11 or later: run setup-env.sh --python 3.12, "
                 "and the script runs with the Python of its environment")
    prog = os.path.basename(sys.argv[0])
    parser = build_parser(prog)
    options = parser.parse_args(argv)
    for name, default in GLOBAL_DEFAULTS.items():
        if not hasattr(options, name):
            setattr(options, name, default)
    if options.help or options.command in (None, "help"):
        print(help_text(parser, prog), end="")
        return 0
    if options.command == "version":
        print(f"opentaxii-ctl {CTL_VERSION}")
        return 0
    if getattr(options, "needs_root", False) and os.geteuid() != 0:
        print_usage_error(prog, f"'{options.command}' must run as root")
        return 2
    return Ctl(options).main(options)


if __name__ == "__main__":
    sys.exit(main())
