#!/usr/bin/env python3
"""Single-use cloud VMs as GitHub Actions runners: one fresh VM per CI job.

Commands (configuration comes from ER_* and GITHUB_* environment variables,
which the composite actions in this repository fill in):

  choose          decide where a run goes: "github" (hosted) or "linode"
  up JOB...       create one VM and one just-in-time (single-job) runner per JOB
  down            delete every VM and leftover runner that belongs to this run
  reap            delete VMs that outlived their TTL (safety net, run on a schedule)
  user-data JOB   print the cloud-config a VM would receive (debugging aid)

A powered-off Linode is still billed, so VMs are DELETED, never just stopped.
Standard library only. See README.md.
"""

from __future__ import annotations

import base64
import hashlib
import http.client
import json
import os
import random
import re
import secrets
import shlex
import signal
import socket
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Callable, Dict, Iterable, List, Optional, Sequence, Tuple
from urllib.parse import urlsplit

GITHUB_API = "https://api.github.com"
LINODE_API = "https://api.linode.com/v4"
USER_AGENT = "linode-ephemeral-runners"
RUNNER_DIR = "/opt/actions-runner"
RUNNER_GROUP_ID = 1  # "Default": the only group a user-owned repository has.

# Seconds to wait before retry 1, 2, ... A request is tried len(BACKOFF) + 1 times.
BACKOFF = (2, 4, 8, 16, 30)
RETRY_STATUS = frozenset({408, 425, 429, 500, 502, 503, 504})
MAX_RETRY_AFTER = 60
POLL_SECONDS = 10
MAX_TTL_MINUTES = 7 * 24 * 60
RESERVED_TAG_RE = re.compile(r"^(ttl|run)-")
RUNNER_VERSION_RE = re.compile(r"^\d+\.\d+\.\d+$")

BASE_PACKAGES = (
    "docker.io", "docker-buildx", "docker-compose-v2", "curl", "git", "jq",
    "build-essential", "unzip", "zstd", "openssl",
)
PACKAGE_RE = re.compile(r"^[a-z0-9][a-z0-9+.\-]+$")
JOB_RE = re.compile(r"^[a-z0-9][a-z0-9_.\- ]{0,38}$", re.IGNORECASE)
TAG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,46}[a-z0-9]$")
TTL_TAG_RE = re.compile(r"^ttl-(\d+)$")


class ConfigError(RuntimeError):
    """The environment is missing something or holds a bad value."""


class ProvisionError(RuntimeError):
    """A failure the operator has to read and act on."""


class ApiError(RuntimeError):
    """An HTTP or network failure.

    status is 0 for a network error. ambiguous means the request may or may not
    have been applied, so a caller that cannot replay it must reconcile first.
    transient means the failure looks temporary (network, 5xx, rate limit), so a
    caller that polls may simply try again later.
    """

    def __init__(self, message: str, *, status: int = 0, ambiguous: bool = False,
                 retry_after: int = 0, transient: bool = False) -> None:
        super().__init__(message)
        self.status = status
        self.ambiguous = ambiguous
        self.retry_after = retry_after
        self.transient = transient


# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #

def _text(env, name: str, default: str = "") -> str:
    value = env.get(name)
    return default if value is None or not str(value).strip() else str(value).strip()


def _flag(env, name: str) -> bool:
    value = _text(env, name).lower()
    if value in ("", "0", "false", "no", "off"):
        return False
    if value in ("1", "true", "yes", "on"):
        return True
    raise ConfigError(f"{name} must be true or false, got {value!r}")


def _int(env, name: str, default: int, minimum: int, maximum: Optional[int] = None) -> int:
    raw = _text(env, name)
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        raise ConfigError(f"{name} must be a whole number, got {raw!r}") from None
    if value < minimum:
        raise ConfigError(f"{name} must be at least {minimum}, got {value}")
    if maximum is not None and value > maximum:
        raise ConfigError(f"{name} must be at most {maximum}, got {value}")
    return value


@dataclass
class Config:
    linode_token: str = ""
    github_token: str = ""
    api_token: str = ""
    region: str = "us-sea"
    type: str = "g6-standard-4"
    image: str = "linode/ubuntu24.04"
    firewall_id: str = ""
    allow_no_firewall: bool = False
    packages: Tuple[str, ...] = ()
    registry_mirror: str = ""
    runner_version: str = ""
    max_age_minutes: int = 120
    default_ttl_minutes: int = 120
    max_vms: int = 12
    online_timeout: int = 600
    allow_extra_labels: bool = False
    tag: str = "ephemeral-runner"
    repository: str = ""
    repo_id: str = ""
    run_id: str = ""
    attempt: str = ""

    @classmethod
    def from_env(cls, env) -> "Config":
        repository = _text(env, "GITHUB_REPOSITORY")
        repo_id = _text(env, "GITHUB_REPOSITORY_ID")
        if not repo_id and repository:
            # Only outside Actions (local runs): a stable stand-in for the numeric id.
            repo_id = hashlib.sha1(repository.encode()).hexdigest()[:8]
        packages = tuple(_text(env, "ER_PACKAGES").split())
        for package in packages:
            if not PACKAGE_RE.match(package):
                raise ConfigError(f"ER_PACKAGES has an invalid package name: {package!r}")
        mirror = _text(env, "ER_REGISTRY_MIRROR")
        if mirror and not re.fullmatch(r"https://[A-Za-z0-9._:/-]+", mirror):
            raise ConfigError("ER_REGISTRY_MIRROR must be an https:// URL")
        tag = _text(env, "ER_TAG", "ephemeral-runner")
        if not TAG_RE.match(tag) or RESERVED_TAG_RE.match(tag):
            raise ConfigError(f"ER_TAG must be 3-48 chars of a-z, 0-9 and '-' and must not start "
                              f"with 'ttl-' or 'run-', got {tag!r}")
        firewall = _text(env, "ER_FIREWALL_ID")
        if firewall and not (firewall.isascii() and firewall.isdigit()):
            raise ConfigError(f"ER_FIREWALL_ID must be the numeric firewall id, got {firewall!r}")
        runner_version = _text(env, "ER_RUNNER_VERSION").lstrip("v")
        if runner_version and not RUNNER_VERSION_RE.match(runner_version):
            raise ConfigError(f"ER_RUNNER_VERSION must look like 2.339.0, got {runner_version!r}")
        return cls(
            linode_token=_text(env, "ER_LINODE_TOKEN"),
            github_token=_text(env, "ER_GITHUB_TOKEN"),
            api_token=_text(env, "ER_API_TOKEN"),
            region=_text(env, "ER_REGION", "us-sea"),
            type=_text(env, "ER_TYPE", "g6-standard-4"),
            image=_text(env, "ER_IMAGE", "linode/ubuntu24.04"),
            firewall_id=firewall,
            allow_no_firewall=_flag(env, "ER_ALLOW_NO_FIREWALL"),
            packages=packages,
            registry_mirror=mirror,
            runner_version=runner_version,
            max_age_minutes=_int(env, "ER_MAX_AGE_MINUTES", 120, 15, MAX_TTL_MINUTES),
            default_ttl_minutes=_int(env, "ER_DEFAULT_TTL_MINUTES", 120, 15, MAX_TTL_MINUTES),
            max_vms=_int(env, "ER_MAX_VMS", 12, 1),
            online_timeout=_int(env, "ER_ONLINE_TIMEOUT_SECONDS", 600, 30),
            allow_extra_labels=_flag(env, "ER_ALLOW_EXTRA_LABELS"),
            tag=tag,
            repository=repository,
            repo_id=repo_id,
            run_id=_text(env, "GITHUB_RUN_ID"),
            attempt=_text(env, "GITHUB_RUN_ATTEMPT", "1"),
        )

    def need(self, *names: str) -> None:
        hints = {
            "linode_token": "ER_LINODE_TOKEN is empty: is the Linode token secret set?",
            "github_token": "ER_GITHUB_TOKEN is empty: is the runner-admin token secret set?",
            "repository": "GITHUB_REPOSITORY is not set (run this inside GitHub Actions)",
            "repo_id": "GITHUB_REPOSITORY_ID is not set (run this inside GitHub Actions)",
            "run_id": "GITHUB_RUN_ID is not set (run this inside GitHub Actions)",
        }
        for name in names:
            if not getattr(self, name):
                raise ConfigError(hints[name])

    @property
    def run_tag(self) -> str:
        return f"run-{self.repo_id}-{self.run_id}"


def slug(job: str) -> str:
    """A job name as it appears in VM labels and runner names."""
    if not JOB_RE.match(job):
        raise ConfigError(f"job name {job!r} must be 1-39 chars of letters, digits, '-', '_', '.', ' '")
    cleaned = re.sub(r"[^a-z0-9]+", "-", job.lower()).strip("-")
    if not cleaned:
        raise ConfigError(f"job name {job!r} has no letters or digits")
    return cleaned


def runner_name(cfg: Config, job: str, nonce: str = "") -> str:
    """er-<repo id>-<run id>-<attempt>-<nonce>-<job>.

    The nonce is fresh for every up() call. It keeps two up() calls of one run (a
    matrix, a reusable workflow) from colliding, and it keeps the label from being
    guessable from public ids, so another workflow cannot queue a job for it.
    """
    middle = f"{nonce}-" if nonce else ""
    name = f"er-{cfg.repo_id}-{cfg.run_id}-{cfg.attempt}-{middle}{slug(job)}"
    if len(name) > 64:  # Linode labels and GitHub runner names both stop at 64.
        raise ConfigError(f"runner name {name!r} is longer than 64 characters; use a shorter job name")
    return name


def plan_names(cfg: Config, jobs: Sequence[str], nonce: str = "") -> Dict[str, str]:
    names: Dict[str, str] = {}
    for job in jobs:
        name = runner_name(cfg, job, nonce)
        if name in names.values():
            raise ConfigError(f"job {job!r} collides with another job after normalising its name")
        names[job] = name
    return names


# --------------------------------------------------------------------------- #
# HTTP with retries
# --------------------------------------------------------------------------- #

class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """The two APIs never redirect; following one would forward our token."""

    def redirect_request(self, *args, **kwargs):  # noqa: D401
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


def urllib_transport(method: str, url: str, headers: Dict[str, str],
                     data: Optional[bytes]) -> Tuple[int, Dict[str, str], bytes]:
    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with _OPENER.open(request, timeout=60) as response:
            return response.status, dict(response.headers), response.read()
    except urllib.error.HTTPError as error:
        return error.code, dict(error.headers), error.read()


def _never_sent(exc: BaseException) -> bool:
    """True when the failure proves the server never received the request."""
    reason = getattr(exc, "reason", exc)
    return isinstance(reason, (ConnectionRefusedError, socket.gaierror))


def _header(headers: Dict[str, str], name: str) -> str:
    for key, value in headers.items():
        if key.lower() == name:
            return str(value)
    return ""


def _retry_after(headers: Dict[str, str]) -> int:
    try:
        return max(0, min(int(float(_header(headers, "retry-after"))), MAX_RETRY_AFTER))
    except (ValueError, OverflowError):
        return 0


def _rate_limited(status: int, headers: Dict[str, str], text: str) -> bool:
    """GitHub answers a primary or secondary rate limit with 403 or 429."""
    if status == 429:
        return True
    if status != 403:
        return False
    return bool(_header(headers, "retry-after")) or _header(headers, "x-ratelimit-remaining") == "0" \
        or "rate limit" in text.lower()


def _rate_limit_wait(headers: Dict[str, str]) -> int:
    wait = _retry_after(headers)
    if wait:
        return wait
    try:
        reset = int(_header(headers, "x-ratelimit-reset"))
        if _header(headers, "x-ratelimit-remaining") == "0":
            return max(1, min(reset - int(time.time()), MAX_RETRY_AFTER))
    except ValueError:
        pass
    return MAX_RETRY_AFTER  # secondary limits ask for at least a minute


class Http:
    """JSON over HTTPS with bounded retries.

    Reads and deletes are replayed on network errors, 408/425/5xx, rate limits
    (429, or a 403 that says so) and (for deletes, opt-in) Linode's "busy" 400.
    A request that is NOT safe to replay (create calls) is only replayed when it
    provably was not applied (a rate limit, Linode's load-balancer HTML 400, or a
    connection that never opened); any other transient failure is raised with
    ambiguous=True so the caller can check what the server did.
    """

    def __init__(self, transport=urllib_transport, sleep: Callable[[float], None] = time.sleep,
                 rng: Callable[[], float] = random.random) -> None:
        self.transport = transport
        self.sleep = sleep
        self.rng = rng
        self.secrets: List[str] = []

    def scrub(self, value) -> str:
        text = str(value)
        for secret in self.secrets:
            if secret:
                text = text.replace(secret, "***")
        return text

    def delay(self, attempt: int, failure: Optional[ApiError]) -> float:
        base = BACKOFF[attempt - 1]
        if failure is not None:
            base = max(base, failure.retry_after)
        return base * (0.75 + 0.5 * self.rng())

    def request(self, method: str, url: str, token: str = "", body=None, *,
                replayable: bool = True, busy_retry: bool = False,
                headers: Optional[Dict[str, str]] = None):
        hdrs = {"User-Agent": USER_AGENT, "Accept": "application/json", **(headers or {})}
        if body is not None:
            hdrs["Content-Type"] = "application/json"
        if token:
            hdrs["Authorization"] = f"Bearer {token}"
        data = None if body is None else json.dumps(body).encode()
        where = f"{method} {urlsplit(url).path}"
        failure: Optional[ApiError] = None
        for attempt in range(len(BACKOFF) + 1):
            if attempt:
                self.sleep(self.delay(attempt, failure))
            try:
                status, response_headers, raw = self.transport(method, url, hdrs, data)
            except (OSError, http.client.HTTPException) as exc:
                failure = ApiError(f"{where} failed: {self.scrub(exc)}", transient=True,
                                   ambiguous=not (replayable or _never_sent(exc)))
                if failure.ambiguous:
                    raise failure from None
                continue
            text = raw.decode(errors="replace") if raw else ""
            if status < 300:
                if not text.strip():
                    return {}
                try:
                    return json.loads(text)
                except ValueError:
                    status, text, response_headers = 502, "response was not JSON", {}
            if method == "DELETE" and status == 404:
                return {}
            limited = _rate_limited(status, response_headers, text)
            # Linode's load balancer sometimes answers with an HTML 400 that never reached the API.
            balancer = status == 400 and "json" not in _header(response_headers, "content-type").lower() \
                and text.lstrip().startswith("<")
            busy = busy_retry and status == 400 and "busy" in text.lower()
            failure = ApiError(f"{where} -> {status}: {self.scrub(text[:300])}", status=status,
                               retry_after=_rate_limit_wait(response_headers) if limited
                               else _retry_after(response_headers),
                               transient=limited or balancer or busy or status in RETRY_STATUS)
            if limited or balancer or ((status in RETRY_STATUS or busy) and replayable):
                continue
            failure.ambiguous = (not replayable) and status in RETRY_STATUS
            raise failure
        assert failure is not None
        raise failure


# --------------------------------------------------------------------------- #
# API clients
# --------------------------------------------------------------------------- #

class Linode:
    def __init__(self, http: Http, token: str) -> None:
        self.http, self.token = http, token

    def _call(self, method: str, path: str, body=None, **kwargs):
        return self.http.request(method, LINODE_API + path, self.token, body, **kwargs)

    def instances(self) -> List[dict]:
        found: List[dict] = []
        page = 1
        while True:
            result = self._call("GET", f"/linode/instances?page={page}&page_size=500")
            found += result.get("data", [])
            if page >= int(result.get("pages", 1)):
                return found
            page += 1

    def create(self, body: dict) -> dict:
        return self._call("POST", "/linode/instances", body, replayable=False)

    def delete(self, vm_id: int) -> None:
        self._call("DELETE", f"/linode/instances/{vm_id}", busy_retry=True)


class GitHub:
    def __init__(self, http: Http, token: str, api_token: str, repository: str) -> None:
        self.http, self.token, self.api_token, self.repository = http, token, api_token, repository

    def _call(self, method: str, path: str, body=None, token: Optional[str] = None, **kwargs):
        headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
        return self.http.request(method, GITHUB_API + path,
                                 self.token if token is None else token, body,
                                 headers=headers, **kwargs)

    def runners(self) -> List[dict]:
        found: List[dict] = []
        page = 1
        while True:
            result = self._call("GET", f"/repos/{self.repository}/actions/runners?per_page=100&page={page}")
            batch = result.get("runners", [])
            found += batch
            total = result.get("total_count")
            if len(batch) < 100 or (total is not None and len(found) >= int(total)):
                return found
            page += 1

    def jit_config(self, name: str) -> str:
        result = self._call(
            "POST", f"/repos/{self.repository}/actions/runners/generate-jitconfig",
            {"name": name, "runner_group_id": RUNNER_GROUP_ID, "labels": [name], "work_folder": "_work"},
            replayable=False)
        return result["encoded_jit_config"]

    def delete_runner(self, runner_id: int) -> None:
        self._call("DELETE", f"/repos/{self.repository}/actions/runners/{runner_id}")

    def runner_release(self, version: str) -> dict:
        # Public data: use the low-privilege token, never the runner-admin one.
        path = f"/repos/actions/runner/releases/tags/v{version}" if version \
            else "/repos/actions/runner/releases/latest"
        return self._call("GET", path, token=self.api_token)

    def cancel_run(self, run_id: str) -> None:
        self._call("POST", f"/repos/{self.repository}/actions/runs/{run_id}/cancel")


@dataclass
class Context:
    cfg: Config
    linode: Linode
    github: GitHub
    sleep: Callable[[float], None] = time.sleep
    monotonic: Callable[[], float] = time.monotonic
    write_output: Callable[[str, str], None] = field(default=lambda key, value: None)


def build_context(env=None, http: Optional[Http] = None, sleep=time.sleep,
                  monotonic=time.monotonic) -> Context:
    env = os.environ if env is None else env
    cfg = Config.from_env(env)
    http = http or Http(sleep=sleep)
    http.secrets = [cfg.linode_token, cfg.github_token, cfg.api_token]

    def write_output(key: str, value: str) -> None:
        path = env.get("GITHUB_OUTPUT")
        if path:
            with open(path, "a", encoding="utf-8") as handle:
                handle.write(f"{key}={value}\n")
        else:
            print(f"output {key}={value}")

    return Context(cfg, Linode(http, cfg.linode_token),
                   GitHub(http, cfg.github_token, cfg.api_token, cfg.repository),
                   sleep, monotonic, write_output)


# --------------------------------------------------------------------------- #
# The VM
# --------------------------------------------------------------------------- #

BOOTSTRAP = r"""#!/bin/bash
# Generated by ephemeral_runners.py. Runs once, as root, from cloud-init.
set -euo pipefail
export DEBIAN_FRONTEND=noninteractive
# Nobody logs in to these VMs: close SSH before anything else.
systemctl disable --now ssh.socket ssh.service 2>/dev/null || true
printf '%s\n' 'DPkg::Lock::Timeout "300";' 'Acquire::Retries "5";' >/etc/apt/apt.conf.d/99ephemeral-runners
apt-get update
apt-get install -y @@PACKAGES@@
@@MIRROR@@
systemctl enable --now docker
useradd --create-home --shell /bin/bash runner
usermod -aG docker runner
echo 'runner ALL=(ALL) NOPASSWD:ALL' >/etc/sudoers.d/runner
chmod 0440 /etc/sudoers.d/runner
install -d -o runner -g runner @@DIR@@
curl -fsSL --retry 5 -o /tmp/runner.tgz @@URL@@
echo @@SHA@@'  /tmp/runner.tgz' | sha256sum -c -
tar -xzf /tmp/runner.tgz -C @@DIR@@
@@DIR@@/bin/installdependencies.sh
chown -R runner:runner @@DIR@@
su - runner -c @@COMMAND@@
"""


def bootstrap_script(cfg: Config, url: str, sha: str, jit: str) -> str:
    command = f"cd {RUNNER_DIR} && LANG=C.UTF-8 ./run.sh --jitconfig {shlex.quote(jit)}"
    mirror = ""
    if cfg.registry_mirror:
        daemon = json.dumps({"registry-mirrors": [cfg.registry_mirror]})
        mirror = (f"install -d /etc/docker\nprintf '%s\\n' {shlex.quote(daemon)} "
                  ">/etc/docker/daemon.json\nsystemctl restart docker")
    fields = {
        "PACKAGES": " ".join(BASE_PACKAGES + cfg.packages),
        "MIRROR": mirror,
        "DIR": RUNNER_DIR,
        "URL": shlex.quote(url),
        "SHA": shlex.quote(sha),
        "COMMAND": shlex.quote(command),
    }
    script = BOOTSTRAP
    for key, value in fields.items():
        script = script.replace(f"@@{key}@@", value)
    return script


def cloud_config(cfg: Config, url: str, sha: str, jit: str) -> str:
    encoded = base64.b64encode(bootstrap_script(cfg, url, sha, jit).encode()).decode()
    return (
        "#cloud-config\n"
        "write_files:\n"
        "  - path: /root/runner.sh\n"
        "    permissions: '0700'\n"
        "    encoding: b64\n"
        f"    content: {encoded}\n"
        "runcmd:\n"
        "  - [bash, /root/runner.sh]\n"
    )


def user_data(cfg: Config, url: str, sha: str, jit: str) -> str:
    return base64.b64encode(cloud_config(cfg, url, sha, jit).encode()).decode()


def vm_body(cfg: Config, name: str, metadata: str) -> dict:
    body = {
        "label": name,
        "region": cfg.region,
        "type": cfg.type,
        "image": cfg.image,
        # Required by the API, never used: sshd is disabled on first boot.
        "root_pass": secrets.token_urlsafe(48),
        # The base tag marks VMs this tool owns; run-... scopes cleanup to one run;
        # ttl-... tells ANY reaper (of any repository) how long this VM may live.
        "tags": [cfg.tag, cfg.run_tag, f"ttl-{cfg.max_age_minutes}"],
        "backups_enabled": False,
        "metadata": {"user_data": metadata},
    }
    if cfg.firewall_id:
        body["firewall_id"] = int(cfg.firewall_id)
        body["interface_generation"] = "legacy_config"
    return body


def runner_download(ctx: Context) -> Tuple[str, str]:
    release = ctx.github.runner_release(ctx.cfg.runner_version)
    name = f"actions-runner-linux-x64-{release['tag_name'].lstrip('v')}.tar.gz"
    for asset in release["assets"]:
        digest = str(asset.get("digest") or "")
        if asset["name"] == name and digest.startswith("sha256:"):
            return asset["browser_download_url"], digest.split(":", 1)[1]
    raise ProvisionError(
        f"no sha256-checksummed asset {name} in runner release {release['tag_name']} "
        "(releases before 2.327.1 publish no digests; pin runner-version 2.327.1 or newer)")


# --------------------------------------------------------------------------- #
# Provisioning
# --------------------------------------------------------------------------- #

def log(message: str) -> None:
    print(message, flush=True)


def _backoff(ctx: Context, attempt: int, failure: Optional[ApiError]) -> None:
    ctx.sleep(ctx.linode.http.delay(attempt, failure))


def create_vm(ctx: Context, name: str, body: dict) -> None:
    """Create one VM exactly once, even if the API call fails ambiguously.

    Labels are unique per account and ours carry a fresh nonce, so a label that
    already exists after an ambiguous failure is our own VM, and replaying a create
    can never produce a second one.
    """
    last: Optional[ApiError] = None
    maybe_applied = False
    for attempt in range(len(BACKOFF) + 1):
        if attempt:
            _backoff(ctx, attempt, last)
        try:
            ctx.linode.create(body)
            return
        except ApiError as exc:
            duplicate = exc.status == 400 and "label" in str(exc).lower()
            if not (exc.ambiguous or duplicate):
                raise
            last = exc
            maybe_applied = maybe_applied or exc.ambiguous
            if duplicate and maybe_applied:
                log(f"{name} exists after a failed create call; keeping it")
                return
            try:
                found = any(vm.get("label") == name for vm in ctx.linode.instances())
            except ApiError as lookup:
                log(f"could not check whether {name} exists after: {exc} ({lookup})")
                found = None
            if found:
                log(f"{name} exists after a failed create call; keeping it")
                return
            if duplicate and found is False:
                raise
            log(f"create {name} failed ({exc}); retrying")
    assert last is not None
    raise last


def create_jit(ctx: Context, name: str) -> str:
    """Get a one-job runner config, replacing a registration lost to a failed call."""
    last: Optional[ApiError] = None
    for attempt in range(len(BACKOFF) + 1):
        if attempt:
            _backoff(ctx, attempt, last)
        try:
            return ctx.github.jit_config(name)
        except ApiError as exc:
            conflict = exc.status in (409, 422)
            if not (exc.ambiguous or conflict):
                raise
            last = exc
            try:
                stale = [r for r in ctx.github.runners() if r.get("name") == name]
                for runner in stale:
                    ctx.github.delete_runner(runner["id"])
            except ApiError as lookup:
                log(f"could not replace a registration for {name} after: {exc} ({lookup})")
                continue
            if conflict and not stale:
                raise
            log(f"runner config for {name} failed ({exc}); retrying")
    assert last is not None
    raise last


def wait_online(ctx: Context, names: Iterable[str]) -> None:
    wanted = list(names)
    deadline = ctx.monotonic() + ctx.cfg.online_timeout
    while True:
        try:
            online = {r["name"]: r for r in ctx.github.runners() if r.get("status") == "online"}
        except ApiError as exc:
            if not exc.transient:
                raise  # a bad token or a missing repository will not fix itself
            # The VMs are already created and billed: ride out a GitHub blip.
            print(f"::warning::could not list runners ({exc}); will try again", flush=True)
            online = None
        if online is not None:
            if not ctx.cfg.allow_extra_labels:
                for name in wanted:
                    extra = {label["name"] for label in online.get(name, {}).get("labels", [])} - {name}
                    if extra:
                        raise ProvisionError(
                            f"runner {name} carries labels {sorted(extra)} besides its own, so any other "
                            "job asking for them could claim this VM. Set allow-extra-labels to accept that.")
            missing = [name for name in wanted if name not in online]
            if not missing:
                return
        else:
            missing = wanted
        if ctx.monotonic() > deadline:
            raise ProvisionError(
                f"runners never came online within {ctx.cfg.online_timeout}s: {', '.join(missing)}. "
                "The VM bootstrap most likely failed; see 'Debugging a VM that never comes online' in the README.")
        ctx.sleep(POLL_SECONDS)


def up(ctx: Context, jobs: Sequence[str], nonce: Optional[str] = None) -> None:
    cfg = ctx.cfg
    cfg.need("linode_token", "github_token", "repository", "repo_id", "run_id")
    if not jobs:
        raise ConfigError("up needs at least one job name: set the `jobs` input, for example `quality e2e`")
    if not cfg.firewall_id and not cfg.allow_no_firewall:
        raise ProvisionError(
            "refusing to create VMs without a Cloud Firewall: set firewall-id (a firewall that drops all "
            "inbound traffic), or allow-no-firewall if you accept public VMs.")
    names = plan_names(cfg, jobs, nonce if nonce is not None else secrets.token_hex(3))
    existing = [vm for vm in ctx.linode.instances() if cfg.tag in vm.get("tags", [])]
    if len(existing) + len(names) > cfg.max_vms:
        raise ProvisionError(
            f"{len(existing)} runner VMs already exist and {len(names)} more would exceed max-vms="
            f"{cfg.max_vms}. Wait for them to finish, or delete leftovers tagged {cfg.tag}.")
    url, sha = runner_download(ctx)
    try:
        for name in names.values():
            jit = create_jit(ctx, name)
            print(f"::add-mask::{jit}", flush=True)
            create_vm(ctx, name, vm_body(cfg, name, user_data(cfg, url, sha, jit)))
            log(f"created {name}")
        wait_online(ctx, names.values())
    except BaseException:
        # Only what THIS call made: another up() of the same run may be using its own VMs.
        with _shielded():
            try:
                down(ctx, only=set(names.values()))
            except Exception as exc:  # the original failure matters more
                print(f"::warning::cleanup after the failed provisioning was incomplete: {exc}", flush=True)
        raise
    ctx.write_output("attempt", cfg.attempt)
    ctx.write_output("labels", json.dumps(names, separators=(",", ":")))


class _shielded:
    """Ignore SIGINT and SIGTERM while cleaning up.

    A cancelled step gets SIGINT, then SIGTERM 7.5 s later; a second signal must not
    abandon the VMs that are still waiting to be deleted.
    """

    def __enter__(self):
        self.saved = {}
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                self.saved[sig] = signal.signal(sig, signal.SIG_IGN)
            except ValueError:  # not the main thread
                pass
        return self

    def __exit__(self, *exc_info):
        for sig, handler in self.saved.items():
            signal.signal(sig, handler)
        return False


def _try(errors: List[str], action: Callable[[], None]) -> None:
    try:
        action()
    except Exception as exc:
        errors.append(str(exc))


def delete_vms(ctx: Context, wanted: Callable[[dict], bool], owned_only: bool = True
               ) -> Tuple[List[dict], List[str]]:
    """Delete every VM for which wanted() is true; keep going past failures.

    owned_only also requires the base tag. Returns (deleted VMs, error messages)
    so callers can act on what did succeed.
    """
    errors: List[str] = []
    deleted: List[dict] = []
    for vm in ctx.linode.instances():
        if owned_only and ctx.cfg.tag not in vm.get("tags", []):
            continue
        try:
            if not wanted(vm):
                continue
        except Exception as exc:  # one malformed VM must not stop the sweep
            errors.append(f"could not judge {vm.get('label', vm.get('id'))}: {exc}")
            continue

        def one(vm=vm):
            ctx.linode.delete(vm["id"])
            deleted.append(vm)
            log(f"deleted {vm['label']}")
        _try(errors, one)
    return deleted, errors


def down(ctx: Context, only: Optional[set] = None) -> None:
    """Delete this run's VMs and runner registrations (only those named, if given)."""
    cfg = ctx.cfg
    cfg.need("linode_token", "github_token", "repository", "repo_id", "run_id")
    errors: List[str] = []

    def delete() -> None:
        # The run tag alone is unique (repository id + run id), so a base tag that differs
        # from the one `up` used cannot hide a VM from its own run's cleanup.
        _, failed = delete_vms(
            ctx, lambda vm: cfg.run_tag in vm.get("tags", []) and (only is None or vm.get("label") in only),
            owned_only=False)
        if failed:
            raise ProvisionError("could not delete VMs: " + "; ".join(failed))

    def deregister() -> None:
        prefix = f"er-{cfg.repo_id}-{cfg.run_id}-"
        failed: List[str] = []
        for runner in ctx.github.runners():
            name = runner.get("name", "")
            if name.startswith(prefix) and (only is None or name in only):
                _try(failed, lambda runner=runner: ctx.github.delete_runner(runner["id"]))
        if failed:
            raise ProvisionError("could not deregister runners: " + "; ".join(failed))

    # VMs first (they bill); independent steps: a failure in one must never skip the other.
    _try(errors, delete)
    _try(errors, deregister)
    if errors:
        raise ProvisionError("cleanup incomplete: " + " | ".join(errors))


def parse_created(value: str) -> datetime:
    created = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if created.tzinfo is None:
        return created.replace(tzinfo=timezone.utc)  # Linode documents UTC without a suffix
    return created.astimezone(timezone.utc)


def vm_ttl_minutes(tags: Sequence[str], default: int) -> int:
    for tag in tags:
        match = TTL_TAG_RE.match(tag)
        if match:
            return min(int(match.group(1)), MAX_TTL_MINUTES)
    return default


def reap(ctx: Context, now: Optional[datetime] = None) -> None:
    cfg = ctx.cfg
    if not cfg.linode_token:
        log("ER_LINODE_TOKEN is not set; nothing to reap")
        return
    now = now or datetime.now(timezone.utc)

    def expired(vm: dict) -> bool:
        ttl = vm_ttl_minutes(vm.get("tags", []), cfg.default_ttl_minutes)
        return now - parse_created(vm["created"]) > timedelta(minutes=ttl)

    deleted, errors = delete_vms(ctx, expired)
    # A run whose VM expired would otherwise wait in the queue for its runner up to a day.
    if cfg.github_token and cfg.repository and cfg.repo_id:
        mine = re.compile(rf"^run-{re.escape(cfg.repo_id)}-(\d+)$")
        for run_id in sorted({m.group(1) for vm in deleted for tag in vm.get("tags", [])
                              for m in [mine.match(tag)] if m}):
            try:
                ctx.github.cancel_run(run_id)
                log(f"cancelled run {run_id}, whose VM expired")
            except ApiError as exc:
                if exc.status in (404, 409, 422):
                    log(f"run {run_id} was already finished")
                else:
                    errors.append(str(exc))
    if errors:
        raise ProvisionError("; ".join(errors))


# --------------------------------------------------------------------------- #
# Choosing where a run goes
# --------------------------------------------------------------------------- #

def choose(env) -> str:
    event = _text(env, "ER_EVENT")
    actor = _text(env, "ER_ACTOR")
    key = _text(env, "ER_TRAILER_KEY", "CI-Runner")
    exact = re.compile(rf"^{re.escape(key)}:[ \t]*(github|linode)[ \t]*$", re.IGNORECASE)
    prefixed = re.compile(rf"^{re.escape(key)}:", re.IGNORECASE)
    trailer = ""
    for line in (env.get("ER_MESSAGE") or "").replace("\r", "").split("\n"):
        match = exact.match(line)
        if match:
            trailer = match.group(1).lower()
        elif prefixed.match(line):
            print(f"::warning::ignored {line.strip()!r}: expected '{key}: github' or '{key}: linode' "
                  "on a line of its own", flush=True)
    default = _text(env, "ER_DEFAULT").lower()
    if default not in ("", "github", "linode"):
        print(f"::warning::ignored default {default!r}: expected 'github' or 'linode'", flush=True)
        default = ""
    request = _text(env, "ER_REQUEST").lower()
    if _text(env, "ER_DELETED").lower() == "true":
        return "github"  # a branch or tag deletion is a push event with nothing to build
    if event == "workflow_dispatch":
        target = request
    elif event == "push":
        target = trailer or default
    else:
        target = "github"  # pull requests (forks included) and anything else stay hosted
    if target != "linode" or actor == "dependabot[bot]":
        target = "github"
    return target


# --------------------------------------------------------------------------- #
# Command line
# --------------------------------------------------------------------------- #

class Interrupted(KeyboardInterrupt):
    """Raised on SIGTERM so provisioning cleans up like it does on SIGINT."""


def _on_sigterm(signum, frame):
    raise Interrupted()


def main(argv: Sequence[str], env=None) -> int:
    env = os.environ if env is None else env
    command, args = (argv[0], list(argv[1:])) if argv else ("", [])
    try:
        if command == "choose" and not args:
            target = choose(env)
            log(f"CI target: {target}")
            path = env.get("GITHUB_OUTPUT")
            if path:
                with open(path, "a", encoding="utf-8") as handle:
                    handle.write(f"target={target}\n")
            return 0
        signal.signal(signal.SIGTERM, _on_sigterm)
        ctx = build_context(env)
        if command == "up":
            up(ctx, args or _text(env, "ER_JOBS").split())
        elif command == "down" and not args:
            down(ctx)
        elif command == "reap" and not args:
            reap(ctx)
        elif command == "user-data" and len(args) == 1:
            url, sha = runner_download(ctx)
            print(cloud_config(ctx.cfg, url, sha, "PLACEHOLDER-JIT-CONFIG"))
        else:
            print("usage: ephemeral_runners.py choose | up JOB... | down | reap | user-data JOB",
                  file=sys.stderr)
            return 2
    except (ConfigError, ProvisionError, ApiError) as exc:
        print(f"::error::{exc}", flush=True)
        return 1
    except KeyboardInterrupt:
        print("::error::interrupted", flush=True)
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
