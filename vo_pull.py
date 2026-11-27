#!/usr/bin/env python3
"""Pull a VOSpace tree (e.g. arc:projects/foo) down to a local directory.

Listings and downloads share one thread pool because vos.Client is
synchronous HTTP. The run is idempotent: a local file whose size and
modification time already match the remote node is skipped, and downloads
go to a hidden temporary name that is only renamed into place once the
transfer is complete, so an interrupted run can simply be started again.

Remote modification times (VOSpace ``date``) are applied to files and
directories. A creation time is applied as well when the service provides
one (``btime``/``creationDate``/``ctime``); arc currently does not.

Child LinkNodes are not followed. By default they are listed in the run
report; ``--links symlink`` recreates links whose target lies inside the
pulled tree as relative local symlinks.
"""

from __future__ import annotations

import argparse
import hashlib
import logging
import os
import sys
import threading
import time
from collections import deque
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse

DEFAULT_CERTFILE = Path.home() / ".ssl" / "cadcproxy.pem"
DEFAULT_WORKERS = 10
DEFAULT_RETRIES = 3
STATE_DIRNAME = ".vo_pull"
TEMP_SUFFIX = ".vo_pull-tmp"
CREATION_PROPS = ("btime", "creationDate", "ctime")
MTIME_TOLERANCE = 1.0
# vos reports HTTP failures as OSError with errno set to the status code.
PERMANENT_ERRNOS = {400, 401, 403, 404}

logger = logging.getLogger("vo_pull")

_thread_local = threading.local()

FetchNode = Callable[[str], Any]
Download = Callable[[str, str], Any]


@dataclass(frozen=True)
class RemoteEntry:
    rel_path: str
    uri: str
    kind: str  # "dir" | "file" | "link"
    size: int | None = None
    mtime: float | None = None
    ctime: float | None = None
    md5: str | None = None
    target: str | None = None


@dataclass
class Summary:
    copied: int = 0
    copied_bytes: int = 0
    up_to_date: int = 0
    would_copy: int = 0
    dirs: int = 0
    symlinks: int = 0
    skipped_links: list[tuple[str, str]] = field(default_factory=list)
    failures: list[tuple[str, str]] = field(default_factory=list)


def resolve_certfile(certfile: str | Path | None = None) -> Path:
    if certfile is not None:
        return Path(certfile).expanduser()
    env = os.environ.get("VOSPACE_CERTFILE")
    if env:
        return Path(env).expanduser()
    return DEFAULT_CERTFILE


def get_thread_client(certfile: str) -> Any:
    from vos import Client

    cached_cert = getattr(_thread_local, "certfile", None)
    client = getattr(_thread_local, "client", None)
    if client is None or cached_cert != certfile:
        client = Client(vospace_certfile=certfile)
        _thread_local.client = client
        _thread_local.certfile = certfile
    return client


def make_fetch_node(certfile: str) -> FetchNode:
    from vos.vos import Node

    def fetch_node(uri: str) -> Any:
        # Client.get_node() pages through containers with >500 children, but
        # arc rejects paging ("resume not implemented") and already returns
        # every child in one response, so read that response directly.
        client = get_thread_client(certfile)
        return Node(client.open(client.fix_uri(uri), os.O_RDONLY, limit=None).read())

    return fetch_node


def make_download(certfile: str) -> Download:
    def download(uri: str, local_path: str) -> Any:
        return get_thread_client(certfile).copy(uri, local_path)

    return download


def parse_vospace_date(value: str | None) -> float | None:
    """VOSpace dates are UTC ISO-8601 strings, e.g. 2026-10-22T18:43:23.493."""
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value.strip().rstrip("Z"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def node_kind(node: Any) -> str:
    node_type = getattr(node, "type", None)
    if node_type == "vos:ContainerNode":
        return "dir"
    if node_type == "vos:LinkNode":
        return "link"
    return "file"


def entry_from_node(node: Any, rel_path: str) -> RemoteEntry:
    props = getattr(node, "props", None) or {}
    mtime = parse_vospace_date(props.get("date"))
    ctime = None
    for key in CREATION_PROPS:
        ctime = parse_vospace_date(props.get(key))
        if ctime is not None:
            break
    if ctime is not None and mtime is not None and ctime > mtime:
        ctime = None
    try:
        size = int(props["length"])
    except (KeyError, TypeError, ValueError):
        size = None
    kind = node_kind(node)
    return RemoteEntry(
        rel_path=rel_path,
        uri=node.uri,
        kind=kind,
        size=size,
        mtime=mtime,
        ctime=ctime,
        md5=props.get("MD5"),
        target=getattr(node, "target", None) if kind == "link" else None,
    )


def node_name(node: Any) -> str:
    name = getattr(node, "name", None) or os.path.basename(node.uri.rstrip("/"))
    return name.rstrip("/")


def vospace_path(uri: str) -> str:
    """Path of a node inside its service: vos://cadc.nrc.ca~arc/home/x and
    file:///arc/home/x both map to /home/x."""
    parsed = urlparse(uri)
    path = parsed.path or "/"
    if parsed.scheme == "file" and path.startswith("/arc/"):
        path = path[len("/arc"):]
    return "/" + path.strip("/")


def service_prefix(uri: str) -> str:
    parsed = urlparse(uri)
    return f"{parsed.scheme}://{parsed.netloc}"


def link_target_uri(target: str, like_uri: str) -> str:
    """Express a link target as a URI on the same service as like_uri."""
    if target.startswith("file://"):
        return service_prefix(like_uri) + vospace_path(target)
    return target


def md5_of(path: Path) -> str:
    digest = hashlib.md5()
    with open(path, "rb") as fh:
        while chunk := fh.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def is_up_to_date(local: Path, entry: RemoteEntry, checksum: bool) -> bool:
    try:
        st = local.lstat()
    except FileNotFoundError:
        return False
    if not local.is_file() or local.is_symlink():
        return False
    if entry.size is not None and st.st_size != entry.size:
        return False
    if checksum and entry.md5:
        return md5_of(local) == entry.md5
    if entry.mtime is None:
        return entry.size is not None
    return abs(st.st_mtime - entry.mtime) < MTIME_TOLERANCE


def apply_times(path: Path, entry: RemoteEntry) -> None:
    if entry.mtime is None:
        return
    # macOS moves the birth time back whenever a file is given an earlier
    # time, so stamping the creation time first preserves it; Linux has no
    # way to set the birth time at all.
    if entry.ctime is not None:
        os.utime(path, (entry.ctime, entry.ctime), follow_symlinks=False)
    os.utime(path, (entry.mtime, entry.mtime), follow_symlinks=False)


def temp_path_for(local: Path) -> Path:
    return local.with_name(f".{local.name}{TEMP_SUFFIX}")


def with_retries(action: Callable[[], Any], retries: int, what: str) -> Any:
    attempt = 0
    while True:
        try:
            return action()
        except Exception as exc:
            attempt += 1
            if attempt > retries or getattr(exc, "errno", None) in PERMANENT_ERRNOS:
                raise
            delay = min(60, 2 ** attempt)
            logger.warning(
                "%s failed (attempt %d/%d): %s; retrying in %ds",
                what, attempt, retries + 1, exc, delay,
            )
            time.sleep(delay)


class Puller:
    def __init__(
        self,
        source_uri: str,
        dest: Path,
        *,
        fetch_node: FetchNode,
        download: Download,
        workers: int = DEFAULT_WORKERS,
        retries: int = DEFAULT_RETRIES,
        links: str = "skip",
        checksum: bool = False,
        dry_run: bool = False,
        progress_interval: float = 30.0,
    ) -> None:
        if workers < 1:
            raise ValueError("workers must be at least 1")
        self.source_uri = source_uri
        self.dest = dest
        self.fetch_node = fetch_node
        self.download = download
        self.workers = workers
        self.retries = retries
        self.links = links
        self.checksum = checksum
        self.dry_run = dry_run
        self.progress_interval = progress_interval
        self.summary = Summary()
        self._root_path = "/"
        self._dir_entries: list[RemoteEntry] = []

    # -- worker tasks -------------------------------------------------------

    def _list_dir(self, uri: str, rel: str) -> list[RemoteEntry]:
        node = with_retries(lambda: self.fetch_node(uri), self.retries, f"list {uri}")
        children = getattr(node, "node_list", None) or []
        entries = []
        for child in children:
            name = node_name(child)
            child_rel = f"{rel}/{name}" if rel else name
            entries.append(entry_from_node(child, child_rel))
        return entries

    def _pull_file(self, entry: RemoteEntry) -> tuple[str, int]:
        local = self.dest / entry.rel_path
        if is_up_to_date(local, entry, self.checksum):
            return "up_to_date", 0
        if self.dry_run:
            logger.info("[dry-run] copy %s -> %s", entry.uri, local)
            return "would_copy", entry.size or 0
        local.parent.mkdir(parents=True, exist_ok=True)
        tmp = temp_path_for(local)

        def attempt() -> int:
            self.download(entry.uri, str(tmp))
            got = tmp.stat().st_size
            if entry.size is not None and got != entry.size:
                tmp.unlink(missing_ok=True)
                raise OSError(f"size mismatch: expected {entry.size}, got {got}")
            if self.checksum and entry.md5 and md5_of(tmp) != entry.md5:
                tmp.unlink(missing_ok=True)
                raise OSError("MD5 mismatch after download")
            return got

        nbytes = with_retries(attempt, self.retries, f"copy {entry.uri}")
        os.replace(tmp, local)
        apply_times(local, entry)
        logger.debug("copied %s (%d bytes)", entry.rel_path, nbytes)
        return "copied", nbytes

    # -- main-thread helpers ------------------------------------------------

    def _handle_link(self, entry: RemoteEntry) -> None:
        target = entry.target or ""
        if self.links != "symlink" or not target:
            self.summary.skipped_links.append((entry.rel_path, target))
            return
        target_path = vospace_path(target)
        root = self._root_path.rstrip("/")
        if target_path != root and not target_path.startswith(root + "/"):
            self.summary.skipped_links.append((entry.rel_path, target))
            return
        local = self.dest / entry.rel_path
        local_target = self.dest / target_path[len(root):].lstrip("/")
        rel_target = os.path.relpath(local_target, local.parent)
        if local.is_symlink() and os.readlink(local) == rel_target:
            self.summary.symlinks += 1
            return
        if self.dry_run:
            logger.info("[dry-run] symlink %s -> %s", local, rel_target)
            self.summary.symlinks += 1
            return
        local.parent.mkdir(parents=True, exist_ok=True)
        if local.is_symlink() or local.is_file():
            local.unlink()
        elif local.exists():
            self.summary.failures.append(
                (entry.uri, f"cannot replace directory {local} with a symlink")
            )
            return
        os.symlink(rel_target, local)
        apply_times(local, entry)
        self.summary.symlinks += 1

    def _resolve_root(self) -> Any:
        node = with_retries(
            lambda: self.fetch_node(self.source_uri),
            self.retries,
            f"get {self.source_uri}",
        )
        if node_kind(node) == "link" and getattr(node, "target", None):
            target = link_target_uri(node.target, node.uri)
            logger.info("%s is a link; pulling its target %s", self.source_uri, target)
            node = with_retries(
                lambda: self.fetch_node(target), self.retries, f"get {target}"
            )
            if node_kind(node) == "link":
                raise OSError(f"{self.source_uri} is a link to another link; give the real path")
        return node

    def _log_progress(self, started: float, queued: int, running: int) -> None:
        s = self.summary
        elapsed = max(time.time() - started, 1e-6)
        logger.info(
            "progress: copied=%d (%.1f MB, %.1f MB/s) up_to_date=%d failed=%d "
            "dirs=%d queued=%d running=%d",
            s.copied, s.copied_bytes / 1e6, s.copied_bytes / 1e6 / elapsed,
            s.up_to_date, len(s.failures), s.dirs, queued, running,
        )

    def _set_dir_times(self) -> None:
        if self.dry_run:
            return
        for entry in sorted(self._dir_entries, key=lambda e: e.rel_path.count("/"), reverse=True):
            path = self.dest / entry.rel_path
            if path.is_dir():
                apply_times(path, entry)

    # -- driver -------------------------------------------------------------

    def run(self) -> Summary:
        root = self._resolve_root()
        self._root_path = vospace_path(root.uri)
        if not self.dry_run:
            self.dest.mkdir(parents=True, exist_ok=True)

        dirs_todo: deque[tuple[str, str]] = deque()
        files_todo: deque[RemoteEntry] = deque()
        root_kind = node_kind(root)
        if root_kind == "dir":
            dirs_todo.append((root.uri, ""))
            self._dir_entries.append(entry_from_node(root, ""))
        elif root_kind == "file":
            files_todo.append(entry_from_node(root, node_name(root)))
        else:
            raise OSError(f"{self.source_uri} is a link with no target")

        max_listing = max(1, self.workers // 4)
        running: dict[Future, tuple[str, Any]] = {}
        started = last_report = time.time()

        with ThreadPoolExecutor(max_workers=self.workers) as executor:
            try:
                while dirs_todo or files_todo or running:
                    listing = sum(1 for kind, _ in running.values() if kind == "list")
                    while len(running) < self.workers and (dirs_todo or files_todo):
                        if dirs_todo and (listing < max_listing or not files_todo):
                            uri, rel = dirs_todo.popleft()
                            fut = executor.submit(self._list_dir, uri, rel)
                            running[fut] = ("list", (uri, rel))
                            listing += 1
                        else:
                            entry = files_todo.popleft()
                            fut = executor.submit(self._pull_file, entry)
                            running[fut] = ("file", entry)

                    done, _ = wait(running, timeout=self.progress_interval,
                                   return_when=FIRST_COMPLETED)
                    for fut in done:
                        kind, payload = running.pop(fut)
                        if kind == "list":
                            self._finish_listing(fut, payload, dirs_todo, files_todo)
                        else:
                            self._finish_file(fut, payload)

                    if time.time() - last_report >= self.progress_interval:
                        self._log_progress(started, len(dirs_todo) + len(files_todo), len(running))
                        last_report = time.time()
            except KeyboardInterrupt:
                logger.warning(
                    "Interrupted; waiting for %d in-flight transfers. "
                    "Re-run the same command to resume.", len(running),
                )
                executor.shutdown(wait=True, cancel_futures=True)
                raise

        self._set_dir_times()
        return self.summary

    def _finish_listing(
        self,
        fut: Future,
        payload: tuple[str, str],
        dirs_todo: deque,
        files_todo: deque,
    ) -> None:
        uri, _rel = payload
        try:
            entries = fut.result()
        except Exception as exc:
            logger.error("listing %s failed: %s", uri, exc)
            self.summary.failures.append((uri, f"listing failed: {exc}"))
            return
        self.summary.dirs += 1
        for entry in entries:
            if entry.kind == "dir":
                self._dir_entries.append(entry)
                dirs_todo.append((entry.uri, entry.rel_path))
                if not self.dry_run:
                    (self.dest / entry.rel_path).mkdir(parents=True, exist_ok=True)
            elif entry.kind == "file":
                files_todo.append(entry)
            else:
                self._handle_link(entry)

    def _finish_file(self, fut: Future, entry: RemoteEntry) -> None:
        try:
            outcome, nbytes = fut.result()
        except Exception as exc:
            logger.error("copy %s failed: %s", entry.uri, exc)
            self.summary.failures.append((entry.uri, str(exc)))
            return
        if outcome == "copied":
            self.summary.copied += 1
            self.summary.copied_bytes += nbytes
        elif outcome == "up_to_date":
            self.summary.up_to_date += 1
        elif outcome == "would_copy":
            self.summary.would_copy += 1


def write_report(state_dir: Path, summary: Summary) -> None:
    state_dir.mkdir(parents=True, exist_ok=True)
    with open(state_dir / "failed.tsv", "w", encoding="utf-8") as fh:
        for uri, error in summary.failures:
            fh.write(f"{uri}\t{' '.join(error.split())}\n")
    with open(state_dir / "skipped_links.tsv", "w", encoding="utf-8") as fh:
        for rel, target in summary.skipped_links:
            fh.write(f"{rel}\t{target}\n")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Copy a VOSpace tree (e.g. arc:projects/myproject) to a local "
            "directory in parallel. Safe to re-run: files already present "
            "with matching size and modification time are skipped."
        )
    )
    parser.add_argument("source", help="VOSpace URI to pull, e.g. arc:projects/myproject")
    parser.add_argument("dest", type=Path, help="Local directory to copy into")
    parser.add_argument(
        "--workers", type=int, default=DEFAULT_WORKERS,
        help=f"Parallel listing/download threads (default: {DEFAULT_WORKERS})",
    )
    parser.add_argument(
        "--retries", type=int, default=DEFAULT_RETRIES,
        help=f"Retries per file or listing before giving up (default: {DEFAULT_RETRIES})",
    )
    parser.add_argument(
        "--links", choices=("skip", "symlink"), default="skip",
        help="LinkNodes: 'skip' lists them in the report (default); 'symlink' "
             "recreates links that point inside the pulled tree",
    )
    parser.add_argument(
        "--checksum", action="store_true",
        help="Compare MD5 (when VOSpace has one) instead of mtime to decide "
             "whether a local file is current, and verify downloads",
    )
    parser.add_argument("--dry-run", action="store_true", help="List what would be copied")
    parser.add_argument(
        "--cert", default=None,
        help="X509 cert PEM (default: $VOSPACE_CERTFILE or ~/.ssl/cadcproxy.pem)",
    )
    parser.add_argument(
        "--progress-interval", type=float, default=30.0,
        help="Seconds between progress lines (default: 30)",
    )
    parser.add_argument("-v", "--verbose", action="store_true", help="Debug logging")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    logging.basicConfig(
        level=logging.WARNING,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    logger.setLevel(logging.DEBUG if args.verbose else logging.INFO)

    cert = resolve_certfile(args.cert)
    if not cert.is_file():
        print(
            f"VOSpace certificate not found: {cert}\n"
            "Obtain one with: cadc-get-cert -u <username> -f ~/.ssl/cadcproxy.pem",
            file=sys.stderr,
        )
        return 1

    dest = args.dest.expanduser().resolve()
    puller = Puller(
        args.source,
        dest,
        fetch_node=make_fetch_node(str(cert)),
        download=make_download(str(cert)),
        workers=args.workers,
        retries=args.retries,
        links=args.links,
        checksum=args.checksum,
        dry_run=args.dry_run,
        progress_interval=args.progress_interval,
    )
    started = time.time()
    interrupted = False
    try:
        summary = puller.run()
    except KeyboardInterrupt:
        interrupted = True
        summary = puller.summary

    state_dir = dest / STATE_DIRNAME
    if not args.dry_run:
        write_report(state_dir, summary)

    elapsed = time.time() - started
    print(
        f"copied={summary.copied} ({summary.copied_bytes / 1e6:.1f} MB) "
        f"up_to_date={summary.up_to_date} "
        + (f"would_copy={summary.would_copy} " if args.dry_run else "")
        + f"dirs={summary.dirs} symlinks={summary.symlinks} "
        f"skipped_links={len(summary.skipped_links)} failed={len(summary.failures)} "
        f"elapsed={elapsed:.0f}s"
    )
    if summary.skipped_links and not args.dry_run:
        print(f"Links not copied are listed in {state_dir / 'skipped_links.tsv'}")
    if summary.failures:
        where = "" if args.dry_run else f" (see {state_dir / 'failed.tsv'})"
        print(f"{len(summary.failures)} item(s) failed{where}; re-run to retry.")
    if interrupted:
        print("Interrupted; re-run the same command to resume.")
        return 130
    return 1 if summary.failures else 0


if __name__ == "__main__":
    sys.exit(main())
