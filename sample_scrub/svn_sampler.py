"""Restate a Subversion path to its oldest N% of revisions.

Subversion revisions are global to the repository, so "the first N%" is counted over the revisions
that touch the chosen URL (``svn log``, oldest first): the cutoff is the ``ceil(N%)``-th of them. The
sample is a brand-new local repository built from ``svnrdump dump -r 1:<cutoff>``; when the URL is a
sub-folder (``.../trunk``), ``svndumpfilter`` keeps only that folder's nodes and drops the revisions
that did not touch it. The result holds that history and nothing else: no later revision, no other
folder, no link to the source (a new repository UUID).

What is preserved: file content and properties at every kept revision (checked against the source by
exporting both trees and comparing file digests at the cutoff), authors, dates and log messages. What is
not: original revision numbers (the filter renumbers them; ``setup_revision`` counts the one revision
that recreates the parent folders of a sub-folder sample), and any copy whose source lies outside the
chosen folder (the dump then fails loudly instead of producing a broken repo; sample the parent folder).

Native on purpose: the sample stays a Subversion repository (``file://<out>/repo``, profile it with
``codebase-profiler --svn-url``). repo-pii-scrub is git-only, so this path does not scrub.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import tempfile
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Dict, List, Optional
from urllib.parse import unquote, urlsplit

_TRUST = "--trust-server-cert-failures=unknown-ca,cn-mismatch,expired,not-yet-valid,other"
SCHEMES = {"http", "https", "svn", "svn+ssh", "file"}


class SampleError(RuntimeError):
    pass


class Conn:
    """Credentials for one source. Empty user/password means anonymous or the user's own svn config."""

    def __init__(self, user: str = "", password: str = "", trust_cert: bool = False) -> None:
        self.user, self.password, self.trust_cert = user, password, trust_cert
        self.config_dir = ""  # a private --config-dir, set while a sample runs

    def scrub(self, text: str) -> str:
        return text.replace(self.password, "***") if self.password else text


def normalize_url(url: str) -> str:
    u = url.strip().rstrip("/")
    parts = urlsplit(u)
    if parts.scheme not in SCHEMES:
        raise SampleError(f"not a Subversion URL (http, https, svn, svn+ssh or file): {url!r}")
    if parts.password is not None or (parts.username and parts.scheme != "svn+ssh"):
        raise SampleError("put the user name in the SVN user field and the password in SVN_PASSWORD, not in the URL")
    return u


def slug_for(url: str) -> str:
    path = unquote(urlsplit(url).path).strip("/")
    return re.sub(r"[^A-Za-z0-9._-]+", "-", path.replace("/", "-")).strip("-") or "repo"


def tool(name: str) -> str:
    """``svn``-family binary: on PATH, else beside the ``svn`` that is (the bundled env keeps svnrdump there)."""
    found = shutil.which(name)
    if found:
        return found
    svn = shutil.which("svn")
    if svn:
        sibling = Path(svn).resolve().parent / name
        if sibling.is_file():
            return str(sibling)
    raise SampleError(f"`{name}` is not installed (Subversion command-line tools)")


def _auth_args(conn: Conn, prog: str) -> List[str]:
    args = ["--non-interactive", "--config-dir", conn.config_dir] if conn.config_dir else ["--non-interactive"]
    if conn.user:
        args += ["--username", conn.user]
    if conn.trust_cert:
        args.append(_TRUST)
    return args


def run(conn: Conn, prog: str, *args: str, stdin: Optional[bytes] = None, timeout: int = 3600,
        check: bool = True, auth: bool = True) -> subprocess.CompletedProcess:
    cmd = [tool(prog), *args, *(_auth_args(conn, prog) if auth else [])]
    try:
        r = subprocess.run(cmd, input=stdin, capture_output=True, timeout=timeout, env={**os.environ, "LC_ALL": "C"})
    except subprocess.TimeoutExpired as exc:
        raise SampleError(f"{prog} {args[0] if args else ''} timed out") from exc
    if check and r.returncode != 0:
        msg = conn.scrub((r.stderr or r.stdout).decode("utf-8", "replace").strip())
        if "certificate" in msg.lower():
            msg += " (verify the server, then enable 'trust certificate' / SVN_TRUST_SERVER_CERT=1)"
        raise SampleError(f"{prog} {args[0] if args else ''} failed: {msg[-300:]}")
    return r


def _write_config(conn: Conn, d: Path) -> None:
    """A throwaway config dir that may cache the password in plain text, so svnrdump (which cannot read a
    password from stdin) can reuse what `svn info --password-from-stdin` was given. Deleted with the sample."""
    d.mkdir(mode=0o700, exist_ok=True)
    (d / "servers").write_text("[global]\nstore-plaintext-passwords = yes\n")
    (d / "config").write_text("[auth]\npassword-stores =\nstore-passwords = yes\n")
    conn.config_dir = str(d)


def connect(conn: Conn, url: str) -> Dict[str, str]:
    """Prove the URL is readable (this also primes the auth cache) and return ``{root, uuid, head, relative}``."""
    args = ["info", "--xml", url]
    if conn.password:
        args.append("--password-from-stdin")
    r = run(conn, "svn", *args, stdin=(conn.password + "\n").encode() if conn.password else None, timeout=120)
    entry = ET.fromstring(r.stdout.decode("utf-8", "replace")).find("entry")
    if entry is None:
        raise SampleError(f"{url} is not a Subversion path")
    repo = entry.find("repository")
    return {"root": (repo.findtext("root") if repo is not None else "") or "",
            "uuid": (repo.findtext("uuid") if repo is not None else "") or "",
            "head": entry.get("revision", ""),
            "relative": unquote(entry.findtext("relative-url") or "").lstrip("^")}  # "/trunk" or ""


def list_children(conn: Conn, url: str) -> List[str]:
    """Immediate sub-folders of ``url`` (trunk, branches, tags, or one folder per project)."""
    cfg = Path(tempfile.mkdtemp(prefix="svn-list-cfg-"))
    try:
        _write_config(conn, cfg)
        url = normalize_url(url)
        connect(conn, url)  # primes the auth cache
        out = run(conn, "svn", "list", url, timeout=120).stdout.decode("utf-8", "replace")
    finally:
        conn.config_dir = ""
        shutil.rmtree(cfg, ignore_errors=True)
    return sorted(ln.rstrip("/") for ln in out.splitlines() if ln.endswith("/"))


def revisions(conn: Conn, url: str) -> List[int]:
    """Every revision that touches ``url``, oldest first (history followed through copies)."""
    out = run(conn, "svn", "log", "--xml", "-q", "-r", "1:HEAD", f"{url}@", timeout=1800).stdout
    return sorted(int(e.get("revision", "0")) for e in ET.fromstring(out.decode("utf-8", "replace")).iter("logentry"))


def cutoff(revs: List[int], pct: float, min_commits: int):
    total = len(revs)
    if total < min_commits:
        raise SampleError(f"only {total} revisions touch the path, below min-commits {min_commits}")
    idx = min(total, max(1, math.ceil(total * pct / 100)))
    return revs[idx - 1], total, idx


def _digests(tree: Path) -> Dict[str, str]:
    out = {}
    for p in sorted(tree.rglob("*")):
        rel = p.relative_to(tree).as_posix()
        if p.is_symlink():
            out[rel] = "link:" + os.readlink(p)
        elif p.is_file():
            out[rel] = hashlib.sha256(p.read_bytes()).hexdigest()
        else:
            out[rel] = "dir"
    return out


def _parity(conn: Conn, src_url: str, rev: int, repo_url: str, scope: str, work: Path) -> dict:
    """Export both trees (source at the cutoff, sample at its head) and compare every path by digest."""
    a, b = work / "src-export", work / "sample-export"
    run(conn, "svn", "export", "--force", "-q", "-r", str(rev), f"{src_url}@{rev}", str(a), timeout=3600)
    run(Conn(), "svn", "export", "--force", "-q", f"{repo_url}{scope}", str(b), timeout=3600)
    da, db = _digests(a), _digests(b)
    bad = sorted(k for k in set(da) | set(db) if da.get(k) != db.get(k))
    return {"ok": not bad, "files": len(da), "mismatches": len(bad), "examples": bad[:10]}


def sample(conn: Conn, url: str, out_dir: Path, pct: float = 5.0, min_commits: int = 20,
           log: Callable[[str], None] = print) -> dict:
    """Write the sampled repository to ``<out_dir>/repo`` (``out_dir`` is replaced if present); return its manifest."""
    url, out_dir = normalize_url(url), Path(out_dir)
    if out_dir.exists():
        shutil.rmtree(out_dir)
    out_dir.mkdir(parents=True)
    cfg = Path(tempfile.mkdtemp(prefix="svn-sample-cfg-"))
    work = Path(tempfile.mkdtemp(prefix="svn-sample-work-"))
    try:
        _write_config(conn, cfg)
        info = connect(conn, url)
        scope = info["relative"].rstrip("/")  # "" when the URL is the repository root
        revs = revisions(conn, url)
        node, total, idx = cutoff(revs, pct, min_commits)
        log(f"{scope or '/'}: {total} revisions, first {pct:g}% => #{idx} (r{node})")

        repo = out_dir / "repo"
        run(conn, "svnadmin", "create", str(repo), auth=False)
        repo_url = repo.resolve().as_uri()
        setup = 0
        if scope:  # the filtered dump has no parents: recreate the folders above the sample's root
            parents = scope.strip("/").split("/")[:-1]
            if parents:
                targets = ["/".join(parents[:i + 1]) for i in range(len(parents))]
                run(conn, "svnmucc", "-m", "sample: parent folders", *[x for t in targets for x in ("mkdir", f"{repo_url}/{t}")],
                    auth=False)
                setup = 1
        dump = work / "dump"
        with dump.open("wb") as fh:  # svnrdump streams the whole history up to the cutoff
            cmd = [tool("svnrdump"), "dump", "-q", "-r", f"1:{node}", info["root"] or url, *_auth_args(conn, "svnrdump")]
            p = subprocess.run(cmd, stdout=fh, stderr=subprocess.PIPE, env={**os.environ, "LC_ALL": "C"})
        if p.returncode != 0:
            raise SampleError(conn.scrub("svnrdump failed: " + p.stderr.decode("utf-8", "replace").strip()[-300:]))
        load_src = dump
        if scope:
            filtered = work / "filtered"
            with dump.open("rb") as fi, filtered.open("wb") as fo:
                f = subprocess.run([tool("svndumpfilter"), "include", scope, "--drop-empty-revs", "--renumber-revs",
                                    "--preserve-revprops", "--quiet"], stdin=fi, stdout=fo, stderr=subprocess.PIPE,
                                   env={**os.environ, "LC_ALL": "C"})
            if f.returncode != 0:
                raise SampleError("svndumpfilter failed: " + f.stderr.decode("utf-8", "replace").strip()[-300:])
            load_src = filtered
        with load_src.open("rb") as fi:
            ld = subprocess.run([tool("svnadmin"), "load", "--quiet", "--ignore-uuid", str(repo)], stdin=fi,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        if ld.returncode != 0:
            raise SampleError("loading the sample failed (a copy from outside the path? sample its parent "
                              "folder instead): " + ld.stderr.decode("utf-8", "replace").strip()[-300:])
        verify = run(conn, "svnadmin", "verify", "-q", str(repo), check=False, auth=False)
        youngest = int(run(conn, "svnlook", "youngest", str(repo), auth=False).stdout.decode().strip())
        kept = youngest - setup
        log("checking the sample against the source")
        parity = _parity(conn, url, node, repo_url, scope, work)
    except Exception:
        shutil.rmtree(out_dir, ignore_errors=True)
        raise
    finally:
        shutil.rmtree(cfg, ignore_errors=True)  # may hold a cached password
        shutil.rmtree(work, ignore_errors=True)
    manifest = {
        "vcs": "subversion", "source": url, "path_sampled": scope or "/", "requested_pct": pct,
        "total_commits": total, "cutoff_commit_index": idx, "cutoff_commit_sha": f"r{node}",
        "reachable_commits_in_sample": kept, "setup_revision": setup, "sample_head": youngest,
        "verify_clean": verify.returncode == 0, "parity": parity,
        "generated_utc": datetime.now(timezone.utc).isoformat(),
        "not_followed": "original revision numbers; copies whose source is outside the path",
    }
    (out_dir.parent / f"{out_dir.name}.manifest.json").write_text(json.dumps(manifest, indent=2))
    log(f"sample ready: {kept} revisions -> {repo}")
    return manifest
