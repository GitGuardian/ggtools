#!/usr/bin/env python3
"""
Upload the exports of `ggshield machine submit --no-upload -o FILE`, written on servers
that cannot reach GitGuardian, through the public machine-scan upload API.

Standard library only, Python 3.9 or later. See README.md next to this file.
"""

from __future__ import annotations  # `X | None` annotations on Python 3.9

import argparse
import glob
import gzip
import http.client
import json
import os
import random
import re
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from collections import Counter, defaultdict
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from functools import partial
from typing import Any


# Wire format: FROZEN. The platform makes an upload idempotent on its scan id and the
# SHA-256 of each decompressed request body: any change to these constants or to the
# encoding below turns the re-import of an already uploaded scan into a 409.
SCHEMA_VERSION = "machine-scan-inventory-v1"
MAX_BATCH_ENTRIES = 20_000
MAX_BATCH_BYTES = 8 * 1024 * 1024  # exact body size at which a batch is closed
MAX_BODY_BYTES = 10 * 1024 * 1024
MAX_BATCHES = 10_000
GZIP_THRESHOLD = 64 * 1024

UPLOADS_PATH = "/v1/endpoints/machine-scans/inventory-uploads"
USER_AGENT = "gg-machine-scan-import/2.0"
SCOPE = "endpoints:send"
TIMEOUT = 120.0
ATTEMPTS = 6
MAX_CLOCK_SKEW = 24 * 3600  # seconds, between a server and the import host
FINDINGS = (
    "this is `ggshield machine scan -f json` output (findings), not an inventory: "
    "export the inventory with `ggshield machine submit --no-upload -o FILE`"
)
say = partial(print, flush=True)
SUCCESSES = ("imported", "already_imported", "validated")


class Abort(Exception):
    """A usage error, or an answer that makes every further request pointless."""


class Outcome(Exception):
    """The document ends here: args are its status and a message."""


def canonical(value: Any) -> bytes:
    text = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return text.encode("ascii")


_HEAD = b'{"entries":['
_TAIL = b'],"entry_count":%d,"schema_version":"' + SCHEMA_VERSION.encode() + b'"}'


def batch_size(count: int, entries_bytes: int) -> int:
    return len(_HEAD) + entries_bytes + max(count - 1, 0) + len(_TAIL % count)


def batch_body(encoded: list[bytes]) -> bytes:
    """canonical({"entries": [...], "entry_count": n, "schema_version": ...})."""
    return _HEAD + b",".join(encoded) + _TAIL % len(encoded)


def batch_id(index: int) -> str:
    return f"{index:06d}"


@dataclass
class Plan:
    encoded: list[bytes]
    batches: list[tuple[int, int]]
    init_body: bytes
    fallback_body: bytes | None  # the init without `repositories`


def plan_document(doc: dict[str, Any]) -> Plan:
    """Encode a document and split it greedily into batches (see the limits above)."""
    encoded = [canonical(entry) for entry in doc["entries"]]
    batches: list[tuple[int, int]] = []
    start = total = 0
    for index, blob in enumerate(encoded):
        if b'"string_matched":' in blob:  # only a key can hold unescaped quotes
            raise Outcome("invalid", f"entry {index} holds a plaintext string_matched")
        if batch_size(1, len(blob)) > MAX_BODY_BYTES:
            raise Outcome("invalid", f"entry {index} is too large for a batch")
        count = index - start
        if count and (
            count >= MAX_BATCH_ENTRIES
            or batch_size(count + 1, total + len(blob)) > MAX_BATCH_BYTES
        ):
            batches.append((start, index))
            start, total = index, 0
        total += len(blob)
    if encoded:
        batches.append((start, len(encoded)))
    if len(batches) > MAX_BATCHES:
        raise Outcome("invalid", f"{len(batches)} batches needed, over {MAX_BATCHES}")

    def init_for(header: dict[str, Any]) -> bytes:
        init = dict(header, expected_batches=len(batches))
        init["expected_entries"] = len(encoded)
        if batches:
            init["batch_manifest"] = [
                {"batch_id": batch_id(i), "entries": end - begin}
                for i, (begin, end) in enumerate(batches)
            ]
        return canonical(init)

    header = {key: value for key, value in doc.items() if key != "entries"}
    init_body, fallback = init_for(header), None
    if "repositories" in header:
        fallback = init_for({k: v for k, v in header.items() if k != "repositories"})
        if len(init_body) > MAX_BODY_BYTES:
            init_body, fallback = fallback, None
    if len(init_body) > MAX_BODY_BYTES:
        raise Outcome("invalid", f"the upload header is over {MAX_BODY_BYTES} bytes")
    return Plan(encoded, batches, init_body, fallback)


def timestamp(text: str) -> float:
    """An RFC 3339 time: before 3.11, fromisoformat wants 6 digits and no Z."""
    text = re.sub(r"\.(\d+)", lambda m: "." + m.group(1)[:6].ljust(6, "0"), text)
    return datetime.fromisoformat(re.sub(r"[Zz]$", "+00:00", text)).timestamp()


@dataclass
class Doc:
    file: str
    load: Callable[[], bytes]
    status: str = ""
    message: str = ""
    client_scan_id: str = ""
    machine_id: str = ""
    hostname: str = ""
    collected_on: str = ""
    entries: int | None = None
    batches: int | None = None
    upload_id: str = ""
    upload_status: str = ""
    sort_key: float = 0.0

    def finish(self, status: str, message: str = "") -> None:
        self.status, self.message = status, message


def read_document(doc: Doc) -> Plan:
    """Read, check and plan one document, and fill its identity. Raises Outcome."""
    try:
        data = json.loads(doc.load())
    except json.JSONDecodeError as exc:
        if exc.msg == "Extra data":  # one finding per line
            raise Outcome("invalid", FINDINGS)
        raise Outcome("invalid", f"not valid JSON: {exc.msg} (line {exc.lineno})")
    except Exception as exc:
        raise Outcome("invalid", f"cannot read the file ({exc.__class__.__name__})")
    if isinstance(data, list) or (
        isinstance(data, dict)
        and "schema_version" not in data
        and any(key in data for key in ("detector", "detector_name", "matches"))
    ):
        raise Outcome("invalid", FINDINGS)
    if not isinstance(data, dict) or data.get("schema_version") != SCHEMA_VERSION:
        raise Outcome("invalid", f"not a `machine submit` export: {SCHEMA_VERSION}?")
    source = data["source"] if isinstance(data.get("source"), dict) else {}
    for name, value in (
        ("client_scan_id", data.get("client_scan_id")),
        ("collected_on", data.get("collected_on")),
        ("machine_id", source.get("machine_id")),
        ("hostname", source.get("hostname")),
    ):
        if not isinstance(value, str) or not value.strip():
            raise Outcome("invalid", f"{name} is missing or empty")
        setattr(doc, name, value)
    if not isinstance(data.get("partitions"), list) or not data["partitions"]:
        raise Outcome("invalid", "partitions is missing or empty")
    if not isinstance(data.get("entries"), list):
        raise Outcome("invalid", "entries is missing or not a list")
    try:
        doc.sort_key = timestamp(doc.collected_on)
        plan = plan_document(data)
    except (ValueError, OverflowError) as exc:
        raise Outcome("invalid", str(exc)[:200])
    if doc.sort_key > time.time() + MAX_CLOCK_SKEW:
        # The platform would ignore every later scan of the machine until that date.
        raise Outcome(
            "invalid", "collected_on is in the future: check the server clock"
        )
    doc.entries, doc.batches = len(data["entries"]), len(plan.batches)
    return plan


def _loader(path: str, member: str = "") -> Callable[[], bytes]:
    def load() -> bytes:
        if path.endswith(".zip"):
            with zipfile.ZipFile(path) as archive:
                data = archive.read(member)
        else:
            with open(path, "rb") as stream:
                data = stream.read()
        return gzip.decompress(data) if (member or path).endswith(".gz") else data

    return load


def _raise(error: OSError) -> None:
    raise error


def expand(patterns: list[str]) -> list[str]:
    """The paths of the inputs: Windows shells pass a glob such as *.json as is."""
    paths = []
    for pattern in patterns:
        if os.path.exists(pattern) or not glob.has_magic(pattern):
            paths.append(pattern)
            continue
        matches = sorted(glob.glob(pattern, recursive=True))
        if not matches:
            raise Abort(f"no file matches {pattern}")
        paths += matches
    return paths


def collect(paths: list[str], recursive: bool) -> list[Doc]:
    """The documents of the inputs: files, directories and .zip archives."""
    files: list[str] = []
    for path in paths:
        if not os.path.isdir(path):
            files.append(path)
        walk = os.walk(path, onerror=_raise) if os.path.isdir(path) else ()
        for root, dirs, names in walk:
            dirs[:] = sorted(dirs) if recursive else []
            suffixes = (".json", ".json.gz", ".zip")
            files += [
                os.path.join(root, n) for n in sorted(names) if n.endswith(suffixes)
            ]
    docs = []
    for path in files:
        if not path.endswith(".zip"):
            docs.append(Doc(path, _loader(path)))
            continue
        try:
            with zipfile.ZipFile(path) as archive:
                names = [i.filename for i in archive.infolist() if not i.is_dir()]
        except (OSError, zipfile.BadZipFile):
            names = [""]  # its loader fails the same way: the document is invalid
        members = [n for n in names if n.endswith((".json", ".json.gz")) or not n]
        if len(set(members)) != len(members):
            doc = Doc(path, _loader(path))
            doc.finish("invalid", "several members have the same name: unzip it")
            docs.append(doc)
            continue
        docs += [Doc(f"{path}:{m}", _loader(path, m)) for m in members]
    return docs


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """The token must never follow a redirect to another host."""

    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


def urllib_sender(ca_bundle: str | None) -> Callable[..., tuple[int, dict, bytes]]:
    context = ssl.create_default_context(cafile=ca_bundle)
    https = urllib.request.HTTPSHandler(context=context)
    opener = urllib.request.build_opener(_NoRedirect(), https)

    def send(method: str, url: str, headers: dict, body: bytes | None) -> Any:
        request = urllib.request.Request(url, body, headers, method=method)
        try:
            with opener.open(request, timeout=TIMEOUT) as response:
                return response.status, response.headers, response.read()
        except urllib.error.HTTPError as error:
            with error:
                return error.code, error.headers, error.read()

    return send


def refusal(status: int, body: Any, stage: str) -> Outcome:
    """The outcome of an unexpected answer. Never shows its text: it can echo data."""
    code = body.get("code") if isinstance(body, dict) else None
    detail = f"HTTP {status}"
    if isinstance(code, str) and re.fullmatch(r"[\w.-]{1,64}", code):
        detail += f", code {code}"
    extra = body.get("extra") if isinstance(body, dict) else None
    names = extra if isinstance(extra, dict) else ()
    fields = [name for name in names if re.fullmatch(r"[\w.-]{1,128}", name)]
    if fields:
        detail += f", fields {', '.join(fields[:5])}"
    if status == 409:
        what = "this scan" if stage == "init" else stage
        return Outcome("conflict", f"{what} is on the platform with another content")
    if status in (400, 413, 422):
        return Outcome("invalid", f"rejected at {stage}: {detail}")
    if status == 404 and stage == "init":
        raise Abort("404: wrong API URL, or Endpoint Protection is not enabled")
    return Outcome("failed", f"unexpected answer at {stage}: {detail}")


class Api:
    def __init__(self, base: str, token: str, send: Callable, sleep: Callable) -> None:
        self.base, self.token, self.send, self.sleep = base, token, send, sleep

    def call(self, method: str, path: str, body: bytes | None = None) -> Any:
        """(status, JSON body), retried on 408, 429, 5xx and network errors."""
        headers = {"Authorization": f"Token {self.token}", "User-Agent": USER_AGENT}
        headers["Accept"] = "application/json"
        data = body
        if body is not None:
            headers["Content-Type"] = "application/json"
            if len(body) > GZIP_THRESHOLD:
                data = gzip.compress(body, compresslevel=6, mtime=0)
                headers["Content-Encoding"] = "gzip"
        for attempt in range(1, ATTEMPTS + 1):
            wait = min(2.0 ** (attempt - 1), 30.0) * (0.5 + random.random() / 2)
            try:
                status, answer_headers, raw = self.send(
                    method, self.base + path, headers, data
                )
            except (OSError, http.client.HTTPException) as exc:
                reason = getattr(exc, "reason", exc)
                if isinstance(reason, ssl.SSLCertVerificationError):
                    raise Abort("the TLS certificate is not trusted (see --ca-bundle)")
                problem = f"network error ({exc.__class__.__name__})"
            else:
                if 300 <= status < 400:
                    raise Abort(f"the API redirects ({status}): pass the final URL")
                if status == 401:
                    raise Abort("the token is not valid (401): revoked or expired?")
                if status == 403:
                    raise Abort(
                        f"403: check the {SCOPE} scope and IP rules of the token"
                    )
                if status not in (408, 429) and status < 500:
                    try:
                        return status, json.loads(raw) if raw else None
                    except ValueError:
                        return status, None
                problem = f"HTTP {status}"
                retry_after = str((answer_headers or {}).get("Retry-After", "")).strip()
                if retry_after.isdigit():
                    wait = min(float(retry_after), 120.0)
            if attempt == ATTEMPTS:
                raise Outcome("failed", f"{method}: {problem}, {attempt} attempts")
            self.sleep(wait)
        raise AssertionError("unreachable")

    def path(self, doc: Doc) -> str:
        return f"{UPLOADS_PATH}/{urllib.parse.quote(doc.upload_id, safe='')}"

    def set_state(self, doc: Doc, state: Any) -> None:
        if state not in ("open", "finalizing", "completed", "failed", "expired"):
            raise Outcome("failed", f"unknown upload state {str(state)[:20]!r}")
        doc.upload_status = "failed" if state == "expired" else state
        if doc.upload_status == "failed":
            raise Outcome("failed", "the platform could not publish it: retry later")

    def status(self, doc: Doc) -> dict:
        status, body = self.call("GET", self.path(doc))
        if status != 200 or not isinstance(body, dict):
            raise refusal(status, body, "status")
        self.set_state(doc, body.get("status"))
        return body

    def put(self, doc: Doc, plan: Plan, index: int) -> str:
        name = f"batch {batch_id(index)}"
        path = f"{self.path(doc)}/batches/{batch_id(index)}"
        start, end = plan.batches[index]
        status, body = self.call("PUT", path, batch_body(plan.encoded[start:end]))
        if status != 200:
            raise refusal(status, body, name)
        answer = body.get("status") if isinstance(body, dict) else None
        if answer not in ("accepted", "duplicate", "finalizing", "completed"):
            raise Outcome("failed", f"unexpected answer to {name}")
        if answer == "completed":
            doc.upload_status = "completed"
        return answer

    def upload(self, doc: Doc, plan: Plan) -> str:
        """Open or resume the upload of one document, send its batches: its status."""
        status, body = self.call("POST", UPLOADS_PATH, plan.init_body)
        if plan.fallback_body is not None and status in (400, 409, 422):
            # An instance that does not know `repositories` refuses them. After a 409
            # only a 200 counts (an earlier run took the fallback): else a conflict.
            retry = self.call("POST", UPLOADS_PATH, plan.fallback_body)
            if status != 409 or retry[0] == 200:
                status, body = retry
        if status != 200:
            raise refusal(status, body, "init")
        if not isinstance(body, dict) or not isinstance(body.get("upload_id"), str):
            raise Outcome("failed", "unexpected answer to the init")
        doc.upload_id = body["upload_id"]
        self.set_state(doc, body.get("status"))
        if doc.upload_status == "completed":
            return "already_imported"
        if doc.upload_status == "finalizing":
            if not plan.batches:
                return "imported"
            # Sending a held batch again re-queues a lost publication, and its answer
            # proves that the file is still the one that was sent.
            self.put(doc, plan, 0)
            return "already_imported"
        # In order from the first one: a batch that the platform holds with another
        # content gets a 409 before a new batch can complete a mix of two inventories.
        answers = [self.put(doc, plan, index) for index in range(len(plan.batches))]
        for delay in (0, 0.5, 1, 2, 4, 8):
            self.sleep(delay)
            missing = set(self.status(doc).get("missing_batch_ids") or [])
            if doc.upload_status != "open":
                break
            for index in range(len(plan.batches)):
                if batch_id(index) in missing:
                    answers.append(self.put(doc, plan, index))
        else:
            raise Outcome("failed", "the upload is incomplete: import it again")
        replay = all(answer == "duplicate" for answer in answers)
        return "already_imported" if replay else "imported"

    def run(self, docs: list[Doc], publish_timeout: float) -> None:
        """Upload each machine's documents oldest first. A failure stops the machine."""
        machines: dict[str, list[Doc]] = defaultdict(list)
        for doc in sorted(docs, key=lambda d: d.sort_key):
            machines[doc.machine_id].append(doc)
        for group in machines.values():
            for position, doc in enumerate(group):
                try:
                    doc.finish(self.upload(doc, read_document(doc)))
                    # An older scan published after a newer one would overwrite it.
                    delay, budget = 0.5, publish_timeout
                    while doc.upload_status == "finalizing" and budget > 0:
                        delay = min(delay * 2, 8.0, budget)
                        self.sleep(delay)
                        budget -= delay
                        self.status(doc)
                except Outcome as outcome:
                    doc.finish(*outcome.args)
                say(line(doc))
                if doc.status == "failed":
                    for newer in group[position + 1 :]:
                        newer.finish("not_attempted", "an older scan of it failed")
                        say(line(newer))
                    break


def line(doc: Doc) -> str:
    parts = [f"{doc.status:<16}", doc.file, doc.hostname, doc.collected_on]
    if doc.entries is not None:
        parts.append(f"{doc.entries} entries")
    if doc.upload_id:
        parts.append(f"upload {doc.upload_id}")
    if doc.upload_status == "finalizing" and doc.status in SUCCESSES:
        parts.append("(publication pending)")
    text = "  ".join(part for part in parts + [doc.message] if part)
    return "".join(c if c.isprintable() else f"\\x{ord(c):02x}" for c in text)


def _is_input(report: str, inputs: list[str]) -> bool:
    """Whether the report would replace an input, or land among the inputs."""
    target = os.path.realpath(report)
    for path in map(os.path.realpath, inputs):
        if target == path or os.path.isdir(path) and target.startswith(path + os.sep):
            return True
    return False


def api_base(instance: str | None, api_url: str | None) -> str:
    """The API base URL, before /v1: the dashboard URL plus /exposed, or SaaS's."""
    given = (api_url or instance or "").strip()
    url = urllib.parse.urlsplit(given)
    if url.scheme not in ("http", "https") or not url.hostname or url.query:
        raise Abort("pass --instance https://<dashboard URL> or --api-url URL")
    if url.scheme == "http" and url.hostname not in ("localhost", "127.0.0.1"):
        raise Abort(f"{given}: HTTPS is required (HTTP only for localhost)")
    path = url.path.rstrip("/")
    if api_url:
        return f"{url.scheme}://{url.netloc}{path}"
    saas = re.fullmatch(r"dashboard((?:\.[a-z0-9-]+)?)\.gitguardian\.com", url.hostname)
    if saas and not path:
        return f"https://api{saas.group(1)}.gitguardian.com"
    return f"{url.scheme}://{url.netloc}{path}/exposed"


def check_token(api: Api) -> str:
    """Check the token once, before any upload, and describe it."""
    machine = Abort(f"a machine token cannot report for others: use a {SCOPE} one")
    if api.token.startswith("gg_mat_"):
        raise machine
    try:
        status, body = api.call("GET", "/v1/api_tokens/self")
    except Outcome as outcome:
        raise Abort(f"cannot reach the instance: {outcome.args[1]}")
    if status != 200 or not isinstance(body, dict):
        raise Abort(f"cannot read the token (HTTP {status}): is the API URL right?")
    if "machine" in str(body.get("type", "")).lower():
        raise machine
    if SCOPE not in (body.get("scopes") or []):
        raise Abort(f"the token does not have the {SCOPE} scope")
    return f"workspace {body.get('workspace_id')}, token {str(body.get('name'))[:80]}"


def main(argv: list[str] | None = None, send: Any = None, sleep: Any = None) -> int:
    """Run the import; `send` and `sleep` replace the network and the clock in tests."""
    parser = argparse.ArgumentParser(
        description="Upload `ggshield machine submit --no-upload -o FILE` exports to "
        "GitGuardian. The token is read from GITGUARDIAN_API_KEY."
    )
    add = parser.add_argument
    add(
        "inputs",
        nargs="+",
        metavar="PATH",
        help=".json, .json.gz, .zip, directory or glob",
    )
    add("--instance", default=os.getenv("GITGUARDIAN_INSTANCE"), help="dashboard URL")
    add("--api-url", help="API base URL before /v1, instead of --instance")
    add("--token-file", metavar="FILE", help="read the token from FILE")
    add("--ca-bundle", metavar="FILE", help="CA certificates to verify the instance")
    add("--dry-run", action="store_true", help="check the files: no request, no token")
    add("--recursive", action="store_true", help="walk directories recursively")
    add("--publish-timeout", type=float, default=60, metavar="S", help="default 60")
    add("--report", metavar="FILE", help="write a JSON report to FILE")
    args = parser.parse_args(argv)
    try:
        dry = args.dry_run and not (args.instance or args.api_url)
        base = "" if dry else api_base(args.instance, args.api_url)
        token = os.environ.get("GITGUARDIAN_API_KEY", "")
        if args.token_file:
            with open(args.token_file, encoding="utf-8-sig") as stream:
                token = stream.read()
        token = token.strip()
        if not token and not args.dry_run:
            raise Abort("no token: set GITGUARDIAN_API_KEY or pass --token-file")
        if token and not re.fullmatch(r"[\x21-\x7e]+", token):
            raise Abort("the token holds spaces or control characters")
        inputs = expand(args.inputs)
        if args.report and _is_input(args.report, inputs):
            raise Abort(
                "--report must not be an input file or inside an input directory"
            )
        docs = collect(inputs, args.recursive)
        if not docs:
            raise Abort("no .json, .json.gz or .zip file in the inputs")
        send = send or (None if dry else urllib_sender(args.ca_bundle))
    except (Abort, OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    for doc in [doc for doc in docs if not doc.status]:
        try:
            read_document(doc)
        except Outcome as outcome:
            doc.finish(*outcome.args)
    hostnames: dict[str, set[str]] = defaultdict(set)
    for doc in docs:
        if doc.machine_id and doc.hostname:
            hostnames[doc.machine_id].add(doc.hostname.strip().casefold())
    for doc in docs:
        if not doc.status and len(hostnames[doc.machine_id]) > 1:
            message = "under several hostnames (cloned image?): regenerate it, rescan"
            doc.finish("invalid", f"machine id {doc.machine_id} {message}")
        if not doc.status and args.dry_run:
            doc.finish("validated", f"{doc.batches} batch(es)")
        if doc.status:
            say(line(doc))
    todo = [doc for doc in docs if not doc.status]
    code = 0
    if todo:
        api = Api(base, token, send, sleep or time.sleep)
        try:
            say(f"Importing into {base} ({check_token(api)})")
            api.run(todo, args.publish_timeout)
        except Abort as abort:
            print(f"error: {abort}", file=sys.stderr)
            code = 2
        for doc in todo:
            if not doc.status:
                doc.finish("not_attempted", "the run stopped")
                say(line(doc))
    summary = Counter(doc.status for doc in docs)
    say("Summary: " + ", ".join(f"{n} {status}" for status, n in summary.items()))
    if args.report:
        report = {"api_url": base, "dry_run": args.dry_run, "summary": summary}
        hidden = ("load", "sort_key")
        report["documents"] = [
            {k: v for k, v in vars(doc).items() if k not in hidden} for doc in docs
        ]
        with open(args.report, "w", encoding="utf-8") as stream:
            json.dump(report, stream, indent=2)
    return code or int(any(doc.status not in SUCCESSES for doc in docs))


if __name__ == "__main__":
    sys.exit(main())
