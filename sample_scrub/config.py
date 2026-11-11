"""Paths and secrets. Every location is overridable by an environment variable.

Inside the DataLabs workspace the three workspace invariants are honoured
(DATALABS_OUTPUTS_DIR / DATALABS_CLONES_DIR / DATALABS_ENV_FILE); standalone,
everything lands under the current directory.
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Dict, Optional

_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def parse_env_file(path: Path) -> Dict[str, str]:
    values: Dict[str, str] = {}
    if not path.is_file():
        return values
    for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        values[key.strip()] = value.strip().strip("'\"")
    return values


def load_env() -> None:
    """Load `.env` into os.environ (real environment wins). Never exports
    non-identifier keys, so legacy hyphenated token names are ignored."""
    candidates = [os.environ.get("DATALABS_ENV_FILE"), ".env"]
    for c in candidates:
        if not c:
            continue
        for k, v in parse_env_file(Path(c)).items():
            if _IDENT.match(k):
                os.environ.setdefault(k, v)


def outputs_root() -> Path:
    if os.environ.get("SAMPLE_SCRUB_OUTPUTS_DIR"):
        return Path(os.environ["SAMPLE_SCRUB_OUTPUTS_DIR"]).resolve()
    if os.environ.get("DATALABS_OUTPUTS_DIR"):
        return (Path(os.environ["DATALABS_OUTPUTS_DIR"]) / "sample-scrub").resolve()
    return Path("outputs").resolve()


def clones_root() -> Path:
    if os.environ.get("SAMPLE_SCRUB_CLONES_DIR"):
        return Path(os.environ["SAMPLE_SCRUB_CLONES_DIR"]).resolve()
    if os.environ.get("DATALABS_CLONES_DIR"):
        return (Path(os.environ["DATALABS_CLONES_DIR"]) / "batches" / "sample-scrub").resolve()
    return Path("clones").resolve()


def _split(value: str) -> list:
    return [x.strip() for x in re.split(r"[,:;]" if os.name != "nt" else r"[,;]", value) if x.strip()]


def local_roots() -> list:
    """Directories the UI may read local repos from (SAMPLE_SCRUB_LOCAL_ROOTS,
    comma/colon separated). Empty means unrestricted, which is only appropriate
    when the server runs directly on your own machine; the Docker image pins it
    to the bind-mounted /repos."""
    return [Path(r).expanduser().resolve() for r in _split(os.environ.get("SAMPLE_SCRUB_LOCAL_ROOTS", ""))]


def allowed_hostnames() -> set:
    """Host-header hostnames accepted besides loopback (SAMPLE_SCRUB_ALLOWED_HOSTS)."""
    return {h.lower() for h in _split(os.environ.get("SAMPLE_SCRUB_ALLOWED_HOSTS", ""))}


def _first_existing(candidates) -> Optional[Path]:
    for c in candidates:
        if c and Path(c).is_dir():
            return Path(c).resolve()
    return None


def profiler_dir() -> Optional[Path]:
    """codebase-profiler checkout that supplies the repo listing/cloning logic."""
    here = Path(__file__).resolve().parents[1]
    return _first_existing([
        os.environ.get("CODEBASE_PROFILER_DIR"),
        here / "vendor" / "codebase-profiler",
        here.parent / "codebase-profiler",
    ])


def pii_scrub_dir() -> Optional[Path]:
    """repo-pii-scrub checkout that supplies the scrub pipeline."""
    here = Path(__file__).resolve().parents[1]
    return _first_existing([
        os.environ.get("REPO_PII_SCRUB_DIR"),
        here / "vendor" / "repo-pii-scrub",
        here.parent / "skills" / "repo-pii-scrub",
        here.parent / "repo-pii-scrub",
    ])


class Tokens:
    """Platform credentials from the environment (or a profiler-style tokens file).

    GITHUB_TOKEN | GITLAB_TOKEN | BITBUCKET_TOKEN (+ BITBUCKET_EMAIL for Atlassian
    scoped tokens; omit it for workspace/repo access tokens).
    """

    def __init__(self, tokens_file: Optional[str] = None) -> None:
        load_env()
        file_vals = parse_env_file(Path(tokens_file)) if tokens_file else {}
        get = lambda *names: next(  # noqa: E731
            (v for n in names for v in (os.environ.get(n) or file_vals.get(n),) if v), "")
        self.github = get("GITHUB_TOKEN", "GH_TOKEN", "github-data-token")
        self.gitlab = get("GITLAB_TOKEN", "gitlab_token")
        self.bitbucket = get("BITBUCKET_TOKEN", "bitbucket_token")
        self.bitbucket_email = get("BITBUCKET_EMAIL", "bitbucket_email")
        # Perforce: a server, a user and a password-or-ticket (the secret is the only part treated as sensitive)
        self.p4_port = get("P4PORT")
        self.p4_user = get("P4USER")
        self.p4_secret = get("P4_TICKET", "P4_PASSWORD")
        self.p4_fingerprint = get("P4_FINGERPRINT")
        # Subversion: a user, a password and whether to accept an unverifiable server certificate
        self.svn_user = get("SVN_USER")
        self.svn_secret = get("SVN_PASSWORD")
        self.svn_trust_cert = get("SVN_TRUST_SERVER_CERT") in ("1", "true", "yes")

    def set(self, **fields: str) -> None:
        """Replace credentials held in memory (UI entry). Blank values are ignored,
        so submitting one platform does not wipe the others. Never persisted."""
        for name in ("github", "gitlab", "bitbucket", "bitbucket_email", "p4_port", "p4_user", "p4_secret",
                     "p4_fingerprint",
                     "svn_user", "svn_secret"):
            value = (fields.get(name) or "").strip()
            if value:
                setattr(self, name, value)
        if "svn_trust_cert" in fields:
            self.svn_trust_cert = bool(fields["svn_trust_cert"])

    def clear(self, platform: Optional[str] = None) -> None:
        """Forget one platform's credentials (bitbucket also drops its email), or all."""
        names = {"github": ["github"], "gitlab": ["gitlab"],
                 "bitbucket": ["bitbucket", "bitbucket_email"],
                 "p4": ["p4_port", "p4_user", "p4_secret", "p4_fingerprint"],
                 "svn": ["svn_user", "svn_secret"]}.get(platform or "") or \
            ["github", "gitlab", "bitbucket", "bitbucket_email", "p4_port", "p4_user", "p4_secret", "p4_fingerprint",
             "svn_user", "svn_secret"]
        for n in names:
            setattr(self, n, "")
        if platform in (None, "", "svn"):
            self.svn_trust_cert = False

    def for_platform(self, platform: str) -> str:
        return {"github": self.github, "gitlab": self.gitlab, "bitbucket": self.bitbucket}[platform]

    def available(self) -> Dict[str, bool]:
        return {"github": bool(self.github), "gitlab": bool(self.gitlab), "bitbucket": bool(self.bitbucket)}

    def p4_state(self) -> Dict[str, object]:
        """What the page may learn about Perforce: the server and user (not secrets) and whether a secret is held."""
        return {"port": self.p4_port, "user": self.p4_user, "secret": bool(self.p4_secret),
                "ready": bool(self.p4_port and self.p4_user)}

    def svn_state(self) -> Dict[str, object]:
        """What the page may learn about Subversion: the user (not the password) and whether one is held."""
        return {"user": self.svn_user, "secret": bool(self.svn_secret), "trust_cert": self.svn_trust_cert}

    def redact(self, text: str) -> str:
        for t in (self.github, self.gitlab, self.bitbucket, self.p4_secret, self.svn_secret):
            if t:
                text = text.replace(t, "***")
        return text
