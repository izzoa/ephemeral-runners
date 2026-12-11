"""Tests for ephemeral_runners.py against in-memory Linode and GitHub fakes.

Nothing here touches the network. Run: python3 -m unittest discover -s tests -v
"""

import base64
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import unittest
import urllib.error
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import ephemeral_runners as er  # noqa: E402

REPO = "octo/widgets"
REPO_ID = "4242"
RUN_ID = "9001"


def _vm_has_jit(vm, name):
    if "body" not in vm:
        return False
    config = base64.b64decode(vm["body"]["metadata"]["user_data"]).decode()
    script = base64.b64decode(re.search(r"content: (\S+)", config).group(1)).decode()
    return re.search(rf"--jitconfig {re.escape('JIT-' + name)}'", script) is not None


class FakeWorld:
    """In-memory Linode + GitHub. Faults are injected per (method, path regex)."""

    def __init__(self):
        self.vms = {}
        self.runners = {}
        self.next_id = 100
        self.calls = []
        self.faults = []
        self.polls = 0
        self.online_after = 1  # runner list polls before the VMs' runners are online
        self.extra_labels = []
        self.page_size = 500
        self.release = {
            "tag_name": "v9.9.9",
            "assets": [{
                "name": "actions-runner-linux-x64-9.9.9.tar.gz",
                "browser_download_url": "https://example.invalid/runner.tgz",
                "digest": "sha256:" + "ab" * 32,
            }],
        }
        self.cancelled = []
        self.now = datetime(2026, 1, 1, 12, 0, 0)

    # -- fault injection ----------------------------------------------------
    def fault(self, method, pattern, kind, count=1):
        self.faults.append({"method": method, "re": re.compile(pattern), "kind": kind, "left": count})

    def _take_fault(self, method, path):
        for fault in self.faults:
            if fault["left"] > 0 and fault["method"] == method and fault["re"].search(path):
                fault["left"] -= 1
                return fault["kind"]
        return None

    # -- transport ----------------------------------------------------------
    def transport(self, method, url, headers, data):
        parts = urlsplit(url)
        path = parts.path
        query = parse_qs(parts.query)
        host = parts.netloc
        self.calls.append((method, path))
        body = json.loads(data) if data else None
        kind = self._take_fault(method, path)
        if kind == "timeout":
            raise TimeoutError("timed out")
        if kind == "refused":
            raise urllib.error.URLError(ConnectionRefusedError("refused"))
        if isinstance(kind, int):
            return kind, {}, json.dumps({"errors": [{"reason": f"injected {kind}"}]}).encode()
        if isinstance(kind, tuple) and kind[0] == "raw":
            return kind[1], dict(kind[2]), kind[3]
        if isinstance(kind, tuple) and kind[0] == "status":
            return kind[1], {"Retry-After": str(kind[2])} if len(kind) > 2 else {}, b'{"errors":[]}'
        result = self._route(method, host, path, query, body)
        if kind == "applied_timeout":
            raise TimeoutError("timed out after the server applied the request")
        if kind == "applied_502":
            return 502, {}, b"bad gateway"
        if kind == "garbage":
            return 200, {}, b"<html>not json</html>"
        return result

    def _json(self, status, payload):
        return status, {}, json.dumps(payload).encode()

    def _route(self, method, host, path, query, body):
        if host == "api.linode.com":
            return self._linode(method, path, query, body)
        return self._github(method, path, query, body)

    def _linode(self, method, path, query, body):
        if path == "/v4/linode/instances" and method == "GET":
            page = int(query.get("page", ["1"])[0])
            items = sorted(self.vms.values(), key=lambda v: v["id"])
            pages = max(1, -(-len(items) // self.page_size))
            chunk = items[(page - 1) * self.page_size: page * self.page_size]
            return self._json(200, {"data": chunk, "page": page, "pages": pages, "results": len(items)})
        if path == "/v4/linode/instances" and method == "POST":
            if any(v["label"] == body["label"] for v in self.vms.values()):
                return self._json(400, {"errors": [{"reason": "Label must be unique among your linodes", "field": "label"}]})
            vm_id = self.next_id
            self.next_id += 1
            self.vms[vm_id] = {
                "id": vm_id, "label": body["label"], "tags": list(body["tags"]), "body": body,
                "created": self.now.isoformat(),
            }
            return self._json(200, self.vms[vm_id])
        match = re.fullmatch(r"/v4/linode/instances/(\d+)", path)
        if match and method == "DELETE":
            vm_id = int(match.group(1))
            if vm_id not in self.vms:
                return self._json(404, {"errors": [{"reason": "Not found"}]})
            del self.vms[vm_id]
            return self._json(200, {})
        return self._json(500, {"errors": [{"reason": f"unrouted {method} {path}"}]})

    def _github(self, method, path, query, body):
        if path.endswith("/releases/latest") or "/releases/tags/" in path:
            return self._json(200, self.release)
        if path == f"/repos/{REPO}/actions/runners/generate-jitconfig" and method == "POST":
            if any(r["name"] == body["name"] for r in self.runners.values()):
                return self._json(409, {"message": "Already exists - A runner with the name already exists"})
            runner_id = self.next_id
            self.next_id += 1
            self.runners[runner_id] = {"id": runner_id, "name": body["name"], "status": "offline",
                                       "labels": [{"name": n} for n in body["labels"]]}
            return self._json(201, {"runner": self.runners[runner_id], "encoded_jit_config": "JIT-" + body["name"]})
        if path == f"/repos/{REPO}/actions/runners" and method == "GET":
            self.polls += 1
            # A runner comes online only on a VM that was handed ITS OWN JIT config.
            labels = {vm["label"] for vm in self.vms.values() if _vm_has_jit(vm, vm["label"])}
            for runner in self.runners.values():
                if runner["name"] in labels and self.polls >= self.online_after:
                    runner["status"] = "online"
                    runner["labels"] = [{"name": runner["name"]}] + [{"name": n} for n in self.extra_labels]
            per_page = int(query.get("per_page", ["30"])[0])
            page = int(query.get("page", ["1"])[0])
            items = sorted(self.runners.values(), key=lambda r: r["id"])
            return self._json(200, {"total_count": len(items),
                                    "runners": items[(page - 1) * per_page: page * per_page]})
        match = re.fullmatch(rf"/repos/{REPO}/actions/runners/(\d+)", path)
        if match and method == "DELETE":
            self.runners.pop(int(match.group(1)), None)
            return self._json(204, {})
        match = re.fullmatch(rf"/repos/{REPO}/actions/runs/(\d+)/cancel", path)
        if match and method == "POST":
            self.cancelled.append(match.group(1))
            return self._json(202, {})
        return self._json(500, {"message": f"unrouted {method} {path}"})


class Harness:
    def __init__(self, world=None, **extra_env):
        self.world = world or FakeWorld()
        self.sleeps = []
        self.clock = 0.0
        self.out = tempfile.NamedTemporaryFile("w+", delete=False)
        self.out.close()
        env = {
            "ER_LINODE_TOKEN": "lin-secret-token", "ER_GITHUB_TOKEN": "gh-secret-token",
            "ER_API_TOKEN": "api-secret-token", "ER_FIREWALL_ID": "77",
            "GITHUB_REPOSITORY": REPO, "GITHUB_REPOSITORY_ID": REPO_ID, "GITHUB_RUN_ID": RUN_ID,
            "GITHUB_RUN_ATTEMPT": "1", "GITHUB_OUTPUT": self.out.name,
        }
        env.update(extra_env)
        self.env = env
        http = er.Http(transport=self.world.transport, sleep=self._sleep, rng=lambda: 0.5)
        self.ctx = er.build_context(env, http=http, sleep=self._sleep, monotonic=lambda: self.clock)

    def _sleep(self, seconds):
        self.sleeps.append(seconds)
        self.clock += seconds

    def outputs(self):
        pairs = {}
        for line in Path(self.out.name).read_text().splitlines():
            key, _, value = line.partition("=")
            pairs[key] = value
        return pairs

    def cleanup(self):
        os.unlink(self.out.name)


class Base(unittest.TestCase):
    def setUp(self):
        import contextlib
        import io
        quiet = contextlib.redirect_stdout(io.StringIO())
        quiet.__enter__()
        self.addCleanup(quiet.__exit__, None, None, None)

    def harness(self, **env):
        h = Harness(**env)
        self.addCleanup(h.cleanup)
        return h


class NamingTests(unittest.TestCase):
    def test_runner_name_is_scoped_by_repository_run_and_attempt(self):
        cfg = er.Config.from_env({"GITHUB_REPOSITORY": REPO, "GITHUB_REPOSITORY_ID": REPO_ID,
                                  "GITHUB_RUN_ID": RUN_ID, "GITHUB_RUN_ATTEMPT": "2"})
        self.assertEqual(er.runner_name(cfg, "Quality Gate"), "er-4242-9001-2-quality-gate")
        self.assertEqual(er.runner_name(cfg, "Quality Gate", "a1b2c3"), "er-4242-9001-2-a1b2c3-quality-gate")

    def test_names_satisfy_linode_label_rules(self):
        cfg = er.Config.from_env({"GITHUB_REPOSITORY": REPO, "GITHUB_REPOSITORY_ID": "9" * 11,
                                  "GITHUB_RUN_ID": "9" * 14, "GITHUB_RUN_ATTEMPT": "12"})
        pattern = re.compile(r"^[a-zA-Z]((?!--|__|\.\.)[a-zA-Z0-9-_.])+$")
        for job in ("e2e", "a--b", "Build / Test", "x_y.z", "a" * 20):
            try:
                name = er.runner_name(cfg, job, "a1b2c3")
            except er.ConfigError:
                continue
            self.assertTrue(pattern.match(name), name)
            self.assertLessEqual(len(name), 64)

    def test_bad_job_names_are_refused(self):
        cfg = er.Config.from_env({"GITHUB_REPOSITORY": REPO, "GITHUB_REPOSITORY_ID": REPO_ID,
                                  "GITHUB_RUN_ID": RUN_ID})
        for job in ("", "../etc", "a;b", "---", "x" * 60):
            with self.assertRaises(er.ConfigError, msg=job):
                er.runner_name(cfg, job)

    def test_two_jobs_that_normalise_alike_are_refused(self):
        cfg = er.Config.from_env({"GITHUB_REPOSITORY": REPO, "GITHUB_REPOSITORY_ID": REPO_ID,
                                  "GITHUB_RUN_ID": RUN_ID})
        with self.assertRaises(er.ConfigError):
            er.plan_names(cfg, ["unit test", "unit-test"])


class ConfigTests(unittest.TestCase):
    def test_bad_values_name_the_variable(self):
        for name, value in (("ER_MAX_VMS", "many"), ("ER_MAX_VMS", "0"), ("ER_FIREWALL_ID", "abc"),
                            ("ER_PACKAGES", "ok bad;pkg"), ("ER_REGISTRY_MIRROR", "http://x"),
                            ("ER_TAG", "Bad Tag")):
            with self.assertRaises(er.ConfigError, msg=name) as caught:
                er.Config.from_env({name: value})
            self.assertIn(name, str(caught.exception))

    def test_empty_inputs_fall_back_to_defaults(self):
        cfg = er.Config.from_env({"ER_REGION": "", "ER_TYPE": "  ", "ER_MAX_VMS": ""})
        self.assertEqual((cfg.region, cfg.type, cfg.max_vms), ("us-sea", "g6-standard-4", 12))


class UpTests(Base):
    def test_happy_path_creates_tagged_firewalled_vms_and_outputs_labels(self):
        h = self.harness()
        er.up(h.ctx, ["quality", "e2e"], nonce="a1b2c3")
        self.assertEqual(len(h.world.vms), 2)
        vm = next(iter(h.world.vms.values()))
        body = vm["body"]
        self.assertIs(body["backups_enabled"], False)
        self.assertEqual(vm["tags"], ["ephemeral-runner", f"run-{REPO_ID}-{RUN_ID}", "ttl-120"])
        self.assertEqual((body["firewall_id"], body["interface_generation"]), (77, "legacy_config"))
        self.assertEqual(body["type"], "g6-standard-4")
        out = h.outputs()
        self.assertEqual(out["attempt"], "1")
        self.assertEqual(json.loads(out["labels"]), {
            "quality": f"er-{REPO_ID}-{RUN_ID}-1-a1b2c3-quality", "e2e": f"er-{REPO_ID}-{RUN_ID}-1-a1b2c3-e2e"})

    def test_user_data_carries_the_jit_config_once_and_is_valid_bash(self):
        h = self.harness()
        er.up(h.ctx, ["quality"], nonce="a1b2c3")
        vm = next(iter(h.world.vms.values()))
        config = base64.b64decode(vm["body"]["metadata"]["user_data"]).decode()
        self.assertTrue(config.startswith("#cloud-config\n"))
        encoded = re.search(r"content: (\S+)", config).group(1)
        script = base64.b64decode(encoded).decode()
        self.assertEqual(script.count("JIT-er-"), 1)
        self.assertNotIn("@@", script)
        self.assertNotIn("poweroff", script)
        self.assertIn("systemctl disable --now ssh.socket", script)
        self.assertIn("sha256sum -c -", script)
        if shutil.which("bash"):
            subprocess.run(["bash", "-n"], input=script.encode(), check=True)

    def test_jit_config_is_masked_before_it_is_used(self):
        h = self.harness()
        import io
        from contextlib import redirect_stdout
        buf = io.StringIO()
        with redirect_stdout(buf):
            er.up(h.ctx, ["quality"], nonce="a1b2c3")
        self.assertIn(f"::add-mask::JIT-er-{REPO_ID}-{RUN_ID}-1-a1b2c3-quality", buf.getvalue())

    def test_refuses_without_a_firewall_unless_allowed(self):
        h = self.harness(ER_FIREWALL_ID="")
        with self.assertRaisesRegex(er.ProvisionError, "Cloud Firewall"):
            er.up(h.ctx, ["quality"])
        self.assertEqual(h.world.vms, {})
        h = self.harness(ER_FIREWALL_ID="", ER_ALLOW_NO_FIREWALL="true")
        er.up(h.ctx, ["quality"])
        self.assertNotIn("firewall_id", next(iter(h.world.vms.values()))["body"])

    def test_vm_cap_counts_every_repository_sharing_the_tag(self):
        h = self.harness(ER_MAX_VMS="4")
        for n in range(3):
            h.world.vms[500 + n] = {"id": 500 + n, "label": f"other-{n}", "tags": ["ephemeral-runner"],
                                    "created": h.world.now.isoformat()}
        h.world.vms[600] = {"id": 600, "label": "unrelated", "tags": [], "created": h.world.now.isoformat()}
        with self.assertRaisesRegex(er.ProvisionError, "max-vms=4"):
            er.up(h.ctx, ["a", "b"])
        self.assertEqual(len(h.world.vms), 4)

    def test_extra_packages_and_registry_mirror_reach_the_script(self):
        h = self.harness(ER_PACKAGES="make g++", ER_REGISTRY_MIRROR="https://mirror.example/")
        er.up(h.ctx, ["quality"])
        vm = next(iter(h.world.vms.values()))
        config = base64.b64decode(vm["body"]["metadata"]["user_data"]).decode()
        script = base64.b64decode(re.search(r"content: (\S+)", config).group(1)).decode()
        self.assertRegex(script, r"apt-get install -y docker\.io .* make g\+\+")
        self.assertIn("registry-mirrors", script)

    def test_unexpected_runner_labels_fail_closed_unless_allowed(self):
        h = self.harness()
        h.world.extra_labels = ["self-hosted", "Linux"]
        with self.assertRaisesRegex(er.ProvisionError, "labels"):
            er.up(h.ctx, ["quality"])
        self.assertEqual((h.world.vms, h.world.runners), ({}, {}))
        h = self.harness(ER_ALLOW_EXTRA_LABELS="true")
        h.world.extra_labels = ["self-hosted"]
        er.up(h.ctx, ["quality"])

    def test_runner_that_never_comes_online_is_cleaned_up_with_a_useful_error(self):
        h = self.harness(ER_ONLINE_TIMEOUT_SECONDS="60")
        h.world.online_after = 10 ** 9
        with self.assertRaisesRegex(er.ProvisionError, "never came online within 60s.*Debugging"):
            er.up(h.ctx, ["quality"])
        self.assertEqual((h.world.vms, h.world.runners), ({}, {}))

    def test_public_release_lookup_uses_the_low_privilege_token_only(self):
        seen = []
        h = self.harness()
        real = h.world.transport

        def spy(method, url, headers, data):
            seen.append((urlsplit(url).path, headers.get("Authorization")))
            return real(method, url, headers, data)

        h.ctx.github.http.transport = spy
        er.up(h.ctx, ["quality"])
        release = [auth for path, auth in seen if path.endswith("/releases/latest")]
        self.assertEqual(release, ["Bearer api-secret-token"])
        admin = [auth for path, auth in seen if "/actions/runners" in path]
        self.assertTrue(admin and all(a == "Bearer gh-secret-token" for a in admin))


class RetryTests(Base):
    def test_transient_error_while_waiting_does_not_tear_provisioning_down(self):
        h = self.harness()
        h.world.online_after = 3
        h.world.fault("GET", r"/actions/runners$", 502, count=2)
        h.world.fault("GET", r"/actions/runners$", "timeout", count=1)
        er.up(h.ctx, ["quality"])
        self.assertEqual(len(h.world.vms), 1)
        self.assertTrue(h.sleeps)

    def test_429_honours_retry_after_and_is_retried_even_for_creates(self):
        h = self.harness()
        h.world.fault("POST", r"/linode/instances$", ("status", 429, 7))
        er.up(h.ctx, ["quality"])
        self.assertEqual(len(h.world.vms), 1)
        self.assertGreaterEqual(max(h.sleeps), 7 * 0.75)

    def test_a_create_that_timed_out_after_applying_is_not_created_twice(self):
        h = self.harness()
        h.world.fault("POST", r"/linode/instances$", "applied_timeout")
        er.up(h.ctx, ["quality"])
        self.assertEqual(len(h.world.vms), 1)
        self.assertEqual(len([c for c in h.world.calls if c == ("POST", "/v4/linode/instances")]), 1)

    def test_a_create_that_failed_before_applying_is_sent_again(self):
        h = self.harness()
        h.world.fault("POST", r"/linode/instances$", 503)
        er.up(h.ctx, ["quality"])
        self.assertEqual(len(h.world.vms), 1)
        self.assertEqual(len([c for c in h.world.calls if c == ("POST", "/v4/linode/instances")]), 2)

    def test_connection_refused_never_applied_so_a_create_is_replayed(self):
        h = self.harness()
        h.world.fault("POST", r"/linode/instances$", "refused", count=2)
        er.up(h.ctx, ["quality"])
        self.assertEqual(len(h.world.vms), 1)

    def test_a_lost_jit_config_response_replaces_the_orphan_registration(self):
        h = self.harness()
        h.world.fault("POST", r"generate-jitconfig$", "applied_timeout")
        er.up(h.ctx, ["quality"])
        names = [r["name"] for r in h.world.runners.values()]
        self.assertEqual(len(names), 1)
        self.assertRegex(names[0], rf"^er-{REPO_ID}-{RUN_ID}-1-[0-9a-f]{{6}}-quality$")

    def test_permanent_client_errors_are_not_retried(self):
        h = self.harness()
        h.world.fault("POST", r"/linode/instances$", 400, count=5)
        with self.assertRaises(er.ApiError):
            er.up(h.ctx, ["quality"])
        self.assertEqual(len([c for c in h.world.calls if c == ("POST", "/v4/linode/instances")]), 1)

    def test_retries_are_bounded(self):
        h = self.harness()
        h.world.fault("GET", r"/linode/instances$", 503, count=100)
        with self.assertRaises(er.ApiError):
            er.up(h.ctx, ["quality"])
        self.assertLessEqual(len([c for c in h.world.calls if c == ("GET", "/v4/linode/instances")]),
                             len(er.BACKOFF) + 2)

    def test_non_json_success_body_is_treated_as_transient(self):
        h = self.harness()
        h.world.fault("GET", r"/linode/instances$", "garbage")
        er.up(h.ctx, ["quality"])

    def test_error_messages_never_contain_tokens(self):
        h = self.harness()
        real = h.world.transport

        def leaky(method, url, headers, data):
            if method == "POST" and url.endswith("/linode/instances"):
                return 400, {}, b'{"echo": "lin-secret-token gh-secret-token"}'
            return real(method, url, headers, data)

        h.ctx.linode.http.transport = leaky
        with self.assertRaises(er.ApiError) as caught:
            er.up(h.ctx, ["quality"])
        for secret in ("lin-secret-token", "gh-secret-token", "api-secret-token"):
            self.assertNotIn(secret, str(caught.exception))

    def test_redirects_are_not_followed(self):
        handler = er._NoRedirect()
        self.assertIsNone(handler.redirect_request(None, None, 302, "Found", {}, "https://evil.example/"))

    def test_http_exceptions_other_than_oserror_are_retried(self):
        import http.client
        calls = []

        def transport(method, url, headers, data):
            calls.append(1)
            if len(calls) < 3:
                raise http.client.IncompleteRead(b"")
            return 200, {}, b'{"ok": true}'

        client = er.Http(transport=transport, sleep=lambda s: None, rng=lambda: 0.5)
        self.assertEqual(client.request("GET", "https://x.example/a"), {"ok": True})


class DownTests(Base):
    def _provision(self, h, jobs=("quality", "e2e", "image")):
        er.up(h.ctx, list(jobs))

    def test_down_deletes_this_runs_vms_and_runners_only(self):
        h = self.harness()
        self._provision(h)
        other = er.Config.from_env({**h.env, "GITHUB_RUN_ID": "90010"})
        for suffix in (1, 2):
            vm_id = 900 + suffix
            h.world.vms[vm_id] = {"id": vm_id, "label": f"er-{REPO_ID}-90010-1-x{suffix}", "tags": [
                "ephemeral-runner", other.run_tag], "created": h.world.now.isoformat()}
        h.world.runners[999] = {"id": 999, "name": f"er-{REPO_ID}-90010-1-x1", "status": "online", "labels": []}
        er.down(h.ctx)
        self.assertEqual(sorted(v["label"] for v in h.world.vms.values()),
                         [f"er-{REPO_ID}-90010-1-x1", f"er-{REPO_ID}-90010-1-x2"])
        self.assertEqual([r["id"] for r in h.world.runners.values()], [999])

    def test_a_failed_delete_does_not_skip_other_vms_or_runner_cleanup(self):
        h = self.harness()
        self._provision(h)
        first = min(h.world.vms)
        h.world.fault("DELETE", rf"/linode/instances/{first}$", 500, count=50)
        with self.assertRaisesRegex(er.ProvisionError, "could not delete VMs"):
            er.down(h.ctx)
        self.assertEqual(list(h.world.vms), [first])
        self.assertEqual(h.world.runners, {})
        h.world.faults.clear()
        er.down(h.ctx)  # the cleanup job runs it again and finishes the work
        self.assertEqual(h.world.vms, {})

    def test_linode_busy_on_delete_is_retried(self):
        h = self.harness()
        self._provision(h, ["quality"])
        real = h.world.transport
        state = {"left": 2}

        def busy(method, url, headers, data):
            if method == "DELETE" and "/linode/instances/" in url and state["left"]:
                state["left"] -= 1
                return 400, {}, b'{"errors":[{"reason":"Linode busy."}]}'
            return real(method, url, headers, data)

        h.ctx.linode.http.transport = busy
        er.down(h.ctx)
        self.assertEqual(h.world.vms, {})

    def test_a_network_error_on_one_vm_does_not_abort_the_sweep(self):
        h = self.harness()
        self._provision(h)
        first = min(h.world.vms)
        h.world.fault("DELETE", rf"/linode/instances/{first}$", "timeout", count=50)
        with self.assertRaises(er.ProvisionError):
            er.down(h.ctx)
        self.assertEqual(list(h.world.vms), [first])

    def test_runner_listing_failure_still_deletes_vms(self):
        h = self.harness()
        self._provision(h, ["quality"])
        h.world.fault("GET", r"/actions/runners$", 500, count=50)
        with self.assertRaisesRegex(er.ProvisionError, "cleanup incomplete"):
            er.down(h.ctx)
        self.assertEqual(h.world.vms, {})

    def test_failed_provisioning_cleans_up_what_it_made(self):
        h = self.harness()
        # the first VM is created, the second is refused for good
        calls = {"n": 0}
        real = h.world.transport

        def second_fails(method, url, headers, data):
            if method == "POST" and url.endswith("/linode/instances"):
                calls["n"] += 1
                if calls["n"] == 2:
                    return 400, {}, b'{"errors":[{"reason":"limit reached"}]}'
            return real(method, url, headers, data)

        h.ctx.linode.http.transport = second_fails
        with self.assertRaises(er.ApiError):
            er.up(h.ctx, ["quality", "e2e"])
        self.assertEqual((h.world.vms, h.world.runners), ({}, {}))

    def test_sigterm_handler_raises_so_up_can_clean_up(self):
        with self.assertRaises(KeyboardInterrupt):
            er._on_sigterm(15, None)

    def test_up_cleans_up_when_interrupted(self):
        h = self.harness()
        real = h.world.transport
        state = {"polls": 0}

        def interrupt(method, url, headers, data):
            if method == "GET" and url.endswith("/actions/runners?per_page=100&page=1"):
                state["polls"] += 1
                if state["polls"] == 2:
                    raise er.Interrupted()
            return real(method, url, headers, data)

        h.world.online_after = 10 ** 9
        h.ctx.github.http.transport = interrupt
        with self.assertRaises(er.Interrupted):
            er.up(h.ctx, ["quality"])
        self.assertEqual((h.world.vms, h.world.runners), ({}, {}))

    def test_runner_list_is_paginated_in_full(self):
        h = self.harness()
        for n in range(230):
            h.world.runners[1000 + n] = {"id": 1000 + n, "name": f"x-{n}", "status": "offline", "labels": []}
        self.assertEqual(len(h.ctx.github.runners()), 230)

    def test_vm_list_is_paginated_in_full(self):
        h = self.harness()
        h.world.page_size = 3
        for n in range(8):
            h.world.vms[10 + n] = {"id": 10 + n, "label": f"v{n}", "tags": [], "created": ""}
        self.assertEqual(len(h.ctx.linode.instances()), 8)


class ReapTests(Base):
    def _vm(self, h, vm_id, tags, age_minutes, created_format="naive"):
        created = h.world.now - timedelta(minutes=age_minutes)
        text = {"naive": created.isoformat(), "z": created.isoformat() + "Z",
                "offset": created.isoformat() + "+00:00"}[created_format]
        h.world.vms[vm_id] = {"id": vm_id, "label": f"vm{vm_id}", "tags": tags, "created": text}

    def _reap(self, h):
        er.reap(h.ctx, now=h.world.now.replace(tzinfo=timezone.utc))

    def test_each_vm_is_reaped_by_its_own_ttl(self):
        h = self.harness()
        self._vm(h, 1, ["ephemeral-runner", "ttl-30"], 45)        # expired
        self._vm(h, 2, ["ephemeral-runner", "ttl-600"], 300)      # long job, still fine
        self._vm(h, 3, ["ephemeral-runner"], 150)                 # no ttl tag: default 120, expired
        self._vm(h, 4, ["ephemeral-runner"], 60)                  # no ttl tag, young
        self._vm(h, 5, [], 9999)                                  # not ours
        self._vm(h, 6, ["ephemeral-runner-other", "ttl-1"], 9999)  # lookalike tag
        self._reap(h)
        self.assertEqual(sorted(h.world.vms), [2, 4, 5, 6])

    def test_timestamp_formats_are_all_understood(self):
        h = self.harness()
        for vm_id, fmt in enumerate(("naive", "z", "offset"), start=1):
            self._vm(h, vm_id, ["ephemeral-runner", "ttl-10"], 20, fmt)
        self._reap(h)
        self.assertEqual(h.world.vms, {})

    def test_non_utc_offsets_are_converted_not_discarded(self):
        created = er.parse_created("2026-01-01T14:00:00+02:00")
        self.assertEqual(created, datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc))

    def test_the_cutoff_itself_is_kept(self):
        h = self.harness()
        self._vm(h, 1, ["ephemeral-runner", "ttl-30"], 30)
        self._reap(h)
        self.assertEqual(list(h.world.vms), [1])

    def test_stuck_runs_of_this_repository_are_cancelled_others_left_alone(self):
        h = self.harness()
        self._vm(h, 1, ["ephemeral-runner", f"run-{REPO_ID}-555", "ttl-10"], 60)
        self._vm(h, 2, ["ephemeral-runner", "run-9999-777", "ttl-10"], 60)
        self._reap(h)
        self.assertEqual(h.world.cancelled, ["555"])
        self.assertEqual(h.world.vms, {})

    def test_cancelling_a_finished_run_is_not_an_error(self):
        h = self.harness()
        self._vm(h, 1, ["ephemeral-runner", f"run-{REPO_ID}-555", "ttl-10"], 60)
        h.world.fault("POST", r"/cancel$", 409)
        self._reap(h)

    def test_without_a_github_token_vms_are_still_reaped(self):
        h = self.harness(ER_GITHUB_TOKEN="")
        self._vm(h, 1, ["ephemeral-runner", f"run-{REPO_ID}-555", "ttl-10"], 60)
        self._reap(h)
        self.assertEqual((h.world.vms, h.world.cancelled), ({}, []))

    def test_without_a_linode_token_there_is_nothing_to_do(self):
        h = self.harness(ER_LINODE_TOKEN="")
        self._vm(h, 1, ["ephemeral-runner", "ttl-10"], 60)
        self._reap(h)
        self.assertEqual(list(h.world.vms), [1])

    def test_one_failed_delete_does_not_stop_the_rest(self):
        h = self.harness()
        self._vm(h, 1, ["ephemeral-runner", "ttl-10"], 60)
        self._vm(h, 2, ["ephemeral-runner", "ttl-10"], 60)
        h.world.fault("DELETE", r"/linode/instances/1$", 500, count=50)
        with self.assertRaises(er.ProvisionError):
            self._reap(h)
        self.assertEqual(list(h.world.vms), [1])


class ChooseTests(unittest.TestCase):
    def pick(self, event="push", message="", default="", request="", actor="octocat", key=""):
        return er.choose({"ER_EVENT": event, "ER_ACTOR": actor, "ER_MESSAGE": message,
                          "ER_DEFAULT": default, "ER_REQUEST": request, "ER_TRAILER_KEY": key})

    def test_table(self):
        cases = [
            (dict(), "github"),
            (dict(default="linode"), "linode"),
            (dict(default="linode", message="x\n\nCI-Runner: github"), "github"),
            (dict(message="x\n\nCI-Runner: linode"), "linode"),
            (dict(message="x\n\nci-runner:LINODE"), "linode"),
            (dict(message="x\n\nCI-Runner:linode  \r\n"), "linode"),
            (dict(message="x\r\n\r\nCI-Runner: linode\r\n"), "linode"),
            (dict(message="CI-Runner: linode\nCI-Runner: github"), "github"),
            (dict(message="CI-Runner: github\nCI-Runner: linode"), "linode"),
            (dict(message="we should use `CI-Runner: linode` here"), "github"),
            (dict(message="  CI-Runner: linode"), "github"),
            (dict(message="CI-Runner: linode please"), "github"),
            (dict(default="Linode"), "linode"),
            (dict(default=" linode\n"), "linode"),
            (dict(default="true"), "github"),
            (dict(default="linode", actor="dependabot[bot]"), "github"),
            (dict(message="CI-Runner: linode", actor="dependabot[bot]"), "github"),
            (dict(event="pull_request", default="linode", message="CI-Runner: linode"), "github"),
            (dict(event="schedule", default="linode"), "github"),
            (dict(event="workflow_dispatch", request="linode"), "linode"),
            (dict(event="workflow_dispatch", request="github", default="linode"), "github"),
            (dict(event="workflow_dispatch", request="", default="linode", message="CI-Runner: linode"), "github"),
            (dict(message="Runner-Pick: linode", key="Runner-Pick"), "linode"),
            (dict(message="CI-Runner: linode", key="Runner-Pick"), "github"),
        ]
        for kwargs, expected in cases:
            with self.subTest(**kwargs):
                self.assertEqual(self.pick(**kwargs), expected)

    def test_unparsable_lines_warn(self):
        import io
        from contextlib import redirect_stdout
        buf = io.StringIO()
        with redirect_stdout(buf):
            self.assertEqual(self.pick(default="linode", message="CI-Runner: Github please"), "linode")
        self.assertIn("::warning::", buf.getvalue())

    def test_huge_messages_are_fine(self):
        self.assertEqual(self.pick(message=("line\n" * 20000) + "CI-Runner: linode"), "linode")


class CommandLineTests(Base):
    def test_choose_writes_the_output_file(self):
        h = self.harness()
        env = {**h.env, "ER_EVENT": "push", "ER_ACTOR": "me", "ER_DEFAULT": "linode"}
        self.assertEqual(er.main(["choose"], env), 0)
        self.assertEqual(h.outputs()["target"], "linode")

    def test_usage_error(self):
        self.assertEqual(er.main(["frobnicate"], {}), 2)
        self.assertEqual(er.main(["down", "extra"], {}), 2)

    def test_missing_secret_gives_a_readable_error_not_a_401(self):
        h = self.harness(ER_LINODE_TOKEN="")
        with self.assertRaisesRegex(er.ConfigError, "Linode token secret"):
            er.down(h.ctx)


def raw(status, body=b"{}", **headers):
    return ("raw", status, headers, body)


def bootstrap_of(vm):
    config = base64.b64decode(vm["body"]["metadata"]["user_data"]).decode()
    return base64.b64decode(re.search(r"content: (\S+)", config).group(1)).decode()


class ReconcileBudgetTests(Base):
    """Creates cannot be blindly replayed, so they get their own retry budget: as long as reads."""

    def test_creates_survive_as_many_failures_as_reads_do(self):
        for kind in (503, "timeout", "applied_502"):
            with self.subTest(kind=kind):
                h = self.harness()
                h.world.fault("POST", r"/linode/instances$", kind, count=len(er.BACKOFF))
                er.up(h.ctx, ["quality"])
                self.assertEqual(len(h.world.vms), 1)

    def test_jit_config_survives_as_many_failures_as_reads_do(self):
        h = self.harness()
        h.world.fault("POST", r"generate-jitconfig$", 502, count=len(er.BACKOFF))
        er.up(h.ctx, ["quality"])
        self.assertEqual(len(h.world.runners), 1)

    def test_reconcile_waits_as_long_as_retry_after_asks(self):
        h = self.harness()
        h.world.fault("POST", r"/linode/instances$", raw(503, b"busy", **{"Retry-After": "30"}), count=2)
        er.up(h.ctx, ["quality"])
        self.assertGreaterEqual(sum(1 for s in h.sleeps if s >= 30 * 0.75), 2)

    def test_creates_still_give_up_eventually_and_leave_nothing_behind(self):
        h = self.harness()
        h.world.fault("POST", r"/linode/instances$", 503, count=100)
        with self.assertRaises(er.ApiError):
            er.up(h.ctx, ["quality"])
        self.assertEqual((h.world.vms, h.world.runners), ({}, {}))
        posts = [c for c in h.world.calls if c == ("POST", "/v4/linode/instances")]
        self.assertEqual(len(posts), len(er.BACKOFF) + 1)

    def test_a_failing_lookup_during_reconcile_does_not_hide_the_create_failure(self):
        h = self.harness()
        h.world.fault("POST", r"/linode/instances$", "applied_timeout")
        real = h.world.transport
        armed = []

        def lookup_goes_down_after_the_create(method, url, headers, data):
            if method == "POST" and url.endswith("/linode/instances") and not armed:
                armed.append(1)  # the instance listing is down too, from now on, for one whole request
                h.world.fault("GET", r"/linode/instances$", 503, count=len(er.BACKOFF) + 1)
            return real(method, url, headers, data)

        h.ctx.linode.http.transport = lookup_goes_down_after_the_create
        er.up(h.ctx, ["quality"])
        self.assertEqual(len(h.world.vms), 1)  # the next create is refused as a duplicate: it exists

    def test_a_lagging_vm_list_cannot_make_us_give_up_on_a_vm_that_exists(self):
        h = self.harness()
        h.world.fault("POST", r"/linode/instances$", "applied_timeout")
        real = h.world.transport
        state = {"posted": False, "stale": 2}

        def stale_listing(method, url, headers, data):
            if method == "POST" and url.endswith("/linode/instances"):
                state["posted"] = True
            if method == "GET" and "/linode/instances?" in url and state["posted"] and state["stale"]:
                state["stale"] -= 1
                return 200, {}, b'{"data": [], "page": 1, "pages": 1, "results": 0}'
            return real(method, url, headers, data)

        h.ctx.linode.http.transport = stale_listing
        er.up(h.ctx, ["quality"])  # the retry is refused as a duplicate label: proof the VM exists
        self.assertEqual(len(h.world.vms), 1)

    def test_html_400_from_the_load_balancer_is_replayed_even_for_creates(self):
        h = self.harness()
        h.world.fault("POST", r"/linode/instances$",
                      raw(400, b"<html>400 Bad Request nginx</html>", **{"Content-Type": "text/html"}), count=2)
        er.up(h.ctx, ["quality"])
        self.assertEqual(len(h.world.vms), 1)

    def test_a_json_400_is_not_replayed(self):
        h = self.harness()
        h.world.fault("POST", r"/linode/instances$",
                      raw(400, b'{"errors":[{"reason":"bad"}]}', **{"Content-Type": "application/json"}), count=3)
        with self.assertRaises(er.ApiError):
            er.up(h.ctx, ["quality"])
        self.assertEqual(len([c for c in h.world.calls if c == ("POST", "/v4/linode/instances")]), 1)

    def test_cancelling_a_run_is_replayed_because_it_is_idempotent(self):
        h = self.harness()
        h.world.fault("POST", r"/cancel$", 503, count=2)
        h.ctx.github.cancel_run("55")
        self.assertEqual(h.world.cancelled, ["55"])

    def test_non_json_success_is_retried_not_read_as_empty(self):
        h = self.harness()
        h.world.fault("GET", r"/linode/instances$", "garbage")
        er.up(h.ctx, ["quality"])
        self.assertEqual(len([c for c in h.world.calls if c == ("GET", "/v4/linode/instances")]), 2)


class RateLimitTests(Base):
    def test_github_403_rate_limit_is_waited_out(self):
        h = self.harness()
        h.world.fault("POST", r"generate-jitconfig$",
                      raw(403, b'{"message":"You have exceeded a secondary rate limit"}'), count=2)
        er.up(h.ctx, ["quality"])
        self.assertEqual(len(h.world.runners), 1)
        self.assertGreaterEqual(max(h.sleeps), 60 * 0.75)

    def test_403_with_retry_after_or_exhausted_quota_is_a_rate_limit(self):
        for headers in ({"Retry-After": "5"}, {"X-RateLimit-Remaining": "0"}):
            with self.subTest(headers=headers):
                h = self.harness()
                h.world.fault("GET", r"/actions/runners$", raw(403, b'{"message":"nope"}', **headers))
                self.assertEqual(h.ctx.github.runners(), [])

    def test_other_403s_fail_at_once(self):
        h = self.harness()
        h.world.fault("GET", r"/actions/runners$", raw(403, b'{"message":"Resource not accessible"}'), count=9)
        with self.assertRaises(er.ApiError) as caught:
            h.ctx.github.runners()
        self.assertEqual(caught.exception.status, 403)
        self.assertEqual(len([c for c in h.world.calls if c[1].endswith("/actions/runners")]), 1)

    def test_absurd_retry_after_values_are_ignored(self):
        for value in ("inf", "nan", "1e400", "-5", "soon"):
            self.assertEqual(er._retry_after({"Retry-After": value}), 0, value)
        self.assertEqual(er._retry_after({"retry-after": "9999"}), er.MAX_RETRY_AFTER)


class WaitOnlineTests(Base):
    def test_a_long_github_outage_between_polls_does_not_destroy_the_vms(self):
        h = self.harness()
        h.world.online_after = 4
        # more consecutive failures than one request's own retries can absorb
        h.world.fault("GET", r"/actions/runners$", 502, count=len(er.BACKOFF) + 1 + 3)
        er.up(h.ctx, ["quality"])
        self.assertEqual(len(h.world.vms), 1)

    def test_an_outage_that_outlasts_the_timeout_ends_with_the_timeout_message(self):
        h = self.harness(ER_ONLINE_TIMEOUT_SECONDS="60")
        h.world.fault("GET", r"/actions/runners$", 502, count=10 ** 6)
        with self.assertRaisesRegex(er.ProvisionError, "never came online"):
            er.up(h.ctx, ["quality"])
        self.assertEqual(h.world.vms, {})

    def test_a_bad_token_fails_fast_instead_of_waiting_for_the_timeout(self):
        h = self.harness()
        h.world.online_after = 10 ** 9
        real = h.world.transport

        def revoked(method, url, headers, data):
            if method == "GET" and url.split("?")[0].endswith("/actions/runners"):
                return 401, {}, b'{"message":"Bad credentials"}'
            return real(method, url, headers, data)

        h.ctx.github.http.transport = revoked
        with self.assertRaises(er.ApiError) as caught:
            er.up(h.ctx, ["quality"])
        self.assertEqual(caught.exception.status, 401)
        self.assertLess(h.clock, 60)
        self.assertEqual(h.world.vms, {})


class SharedRunTests(Base):
    """Two up() calls in one run (matrix legs, reusable workflows) must not touch each other."""

    def test_two_calls_in_one_run_get_distinct_names_and_both_work(self):
        h = self.harness()
        er.up(h.ctx, ["quality"], nonce="aaaaaa")
        er.up(h.ctx, ["quality"], nonce="bbbbbb")
        self.assertEqual(sorted(v["label"] for v in h.world.vms.values()),
                         [f"er-{REPO_ID}-{RUN_ID}-1-aaaaaa-quality", f"er-{REPO_ID}-{RUN_ID}-1-bbbbbb-quality"])
        self.assertEqual(len(h.world.runners), 2)

    def test_default_nonce_is_random_per_call(self):
        h = self.harness()
        er.up(h.ctx, ["quality"])
        er.up(h.ctx, ["quality"])
        self.assertEqual(len({v["label"] for v in h.world.vms.values()}), 2)

    def test_a_failed_call_removes_only_its_own_vms_and_runners(self):
        h = self.harness()
        er.up(h.ctx, ["quality"], nonce="aaaaaa")
        keep_vms, keep_runners = dict(h.world.vms), dict(h.world.runners)
        h.world.fault("POST", r"/linode/instances$", 400, count=1)
        with self.assertRaises(er.ApiError):
            er.up(h.ctx, ["e2e"], nonce="bbbbbb")
        self.assertEqual(h.world.vms, keep_vms)
        self.assertEqual(h.world.runners, keep_runners)

    def test_down_still_removes_everything_the_run_made(self):
        h = self.harness()
        er.up(h.ctx, ["quality"], nonce="aaaaaa")
        er.up(h.ctx, ["quality"], nonce="bbbbbb")
        er.down(h.ctx)
        self.assertEqual((h.world.vms, h.world.runners), ({}, {}))

    def test_a_runner_only_comes_online_on_the_vm_that_got_its_config(self):
        # guards the fake itself: a VM that booted with someone else's config is not "online"
        world = FakeWorld()
        h = self.harness()
        er.up(h.ctx, ["quality"], nonce="aaaaaa")
        vm = next(iter(h.world.vms.values()))
        self.assertTrue(_vm_has_jit(vm, vm["label"]))
        self.assertFalse(_vm_has_jit(vm, vm["label"] + "x"))
        del world

    def test_down_finds_vms_by_run_even_if_the_base_tag_differs(self):
        h = self.harness(ER_TAG="team-a")
        er.up(h.ctx, ["quality"])
        down = Harness(h.world, ER_TAG="team-b")
        self.addCleanup(down.cleanup)
        er.down(down.ctx)
        self.assertEqual((h.world.vms, h.world.runners), ({}, {}))


class SignalTests(Base):
    def test_cleanup_ignores_further_signals_until_it_is_done(self):
        import signal
        previous = signal.signal(signal.SIGTERM, er._on_sigterm)
        self.addCleanup(signal.signal, signal.SIGTERM, previous)
        h = self.harness()
        h.world.online_after = 10 ** 9
        real = h.world.transport
        fired = []

        def second_signal_mid_cleanup(method, url, headers, data):
            if method == "DELETE" and "/linode/instances/" in url and not fired:
                fired.append(1)
                os.kill(os.getpid(), signal.SIGTERM)  # the runner's follow-up to SIGINT
            return real(method, url, headers, data)

        h.ctx.linode.http.transport = second_signal_mid_cleanup
        with self.assertRaises(er.ProvisionError):  # never came online -> cleanup runs
            h.ctx.cfg.online_timeout = 30
            er.up(h.ctx, ["quality", "e2e"])
        self.assertTrue(fired)
        self.assertEqual((h.world.vms, h.world.runners), ({}, {}))
        self.assertIs(signal.getsignal(signal.SIGTERM), er._on_sigterm)  # handler restored

    def test_main_installs_the_sigterm_handler(self):
        import signal
        from unittest import mock
        previous = signal.getsignal(signal.SIGTERM)
        self.addCleanup(signal.signal, signal.SIGTERM, previous)
        with mock.patch.object(er, "build_context", side_effect=er.ConfigError("stop here")):
            self.assertEqual(er.main(["down"], {}), 1)
        self.assertIs(signal.getsignal(signal.SIGTERM), er._on_sigterm)


class ConfigRound2Tests(unittest.TestCase):
    def test_flags_are_strict(self):
        for value in ("ture", "enabled", "y", "2"):
            with self.assertRaises(er.ConfigError, msg=value) as caught:
                er.Config.from_env({"ER_ALLOW_NO_FIREWALL": value})
            self.assertIn("ER_ALLOW_NO_FIREWALL", str(caught.exception))
        for value, expected in (("TRUE", True), ("0", False), ("", False), ("Off", False), ("1", True)):
            self.assertIs(er.Config.from_env({"ER_ALLOW_NO_FIREWALL": value}).allow_no_firewall, expected)

    def test_reserved_tags_are_refused(self):
        for tag in ("ttl-30", "run-1-2"):
            with self.assertRaises(er.ConfigError, msg=tag):
                er.Config.from_env({"ER_TAG": tag})

    def test_firewall_id_must_be_plain_ascii_digits(self):
        for value in ("²", "١٢٣", "1.5", "-3"):
            with self.assertRaises(er.ConfigError, msg=value):
                er.Config.from_env({"ER_FIREWALL_ID": value})

    def test_runner_version_is_validated(self):
        self.assertEqual(er.Config.from_env({"ER_RUNNER_VERSION": "v2.339.0"}).runner_version, "2.339.0")
        for value in ("latest", "2.339", "2.339.0 x", "../x"):
            with self.assertRaises(er.ConfigError, msg=value):
                er.Config.from_env({"ER_RUNNER_VERSION": value})

    def test_max_age_is_bounded_both_ways(self):
        with self.assertRaises(er.ConfigError):
            er.Config.from_env({"ER_MAX_AGE_MINUTES": "5"})  # shorter than provisioning can take
        with self.assertRaises(er.ConfigError):
            er.Config.from_env({"ER_MAX_AGE_MINUTES": str(er.MAX_TTL_MINUTES + 1)})
        self.assertEqual(er.Config.from_env({"ER_MAX_AGE_MINUTES": "15"}).max_age_minutes, 15)


class VmContentTests(Base):
    def test_docker_compose_is_installed(self):
        h = self.harness()
        er.up(h.ctx, ["quality"])
        self.assertIn("docker-compose-v2", bootstrap_of(next(iter(h.world.vms.values()))))

    def test_the_jit_config_is_quoted_whatever_it_contains(self):
        import shlex
        cfg = er.Config.from_env({})
        nasty = "a b'c\";$(touch /x)`id`\\n"
        script = er.bootstrap_script(cfg, "https://x.invalid/r.tgz", "ab" * 32, nasty)
        line = next(l for l in script.splitlines() if l.startswith("su - runner -c "))
        argv = shlex.split(line)
        self.assertEqual(argv[:4], ["su", "-", "runner", "-c"])
        self.assertEqual(shlex.split(argv[4])[-1], nasty)
        subprocess.run(["bash", "-n"], input=script.encode(), check=True)

    def test_vm_cap_boundary(self):
        for existing, jobs, ok in ((1, ["a", "b"], True), (2, ["a", "b"], False)):
            with self.subTest(existing=existing):
                h = self.harness(ER_MAX_VMS="3")
                for n in range(existing):
                    h.world.vms[500 + n] = {"id": 500 + n, "label": f"o{n}", "tags": ["ephemeral-runner"],
                                            "created": h.world.now.isoformat()}
                if ok:
                    er.up(h.ctx, jobs)
                else:
                    with self.assertRaisesRegex(er.ProvisionError, "max-vms"):
                        er.up(h.ctx, jobs)

    def test_old_runner_releases_without_digests_get_a_clear_error(self):
        h = self.harness()
        h.world.release["assets"][0]["digest"] = None
        with self.assertRaisesRegex(er.ProvisionError, "2.327.1"):
            er.up(h.ctx, ["quality"])

    def test_deleting_an_already_deleted_vm_is_fine(self):
        h = self.harness()
        h.ctx.linode.delete(424242)


class ReapRound2Tests(Base):
    def test_one_unreadable_vm_does_not_stop_the_sweep(self):
        h = self.harness()
        old = (h.world.now - timedelta(hours=10)).isoformat()
        h.world.vms[1] = {"id": 1, "label": "broken", "tags": ["ephemeral-runner"], "created": ""}
        h.world.vms[2] = {"id": 2, "label": "old", "tags": ["ephemeral-runner"], "created": old}
        with self.assertRaisesRegex(er.ProvisionError, "broken"):
            er.reap(h.ctx, now=h.world.now.replace(tzinfo=timezone.utc))
        self.assertNotIn(2, h.world.vms)
        self.assertIn(1, h.world.vms)

    def test_an_absurd_ttl_tag_is_capped_not_a_crash(self):
        self.assertEqual(er.vm_ttl_minutes(["ttl-" + "9" * 30], 120), er.MAX_TTL_MINUTES)


class ChooseRound2Tests(unittest.TestCase):
    def test_branch_deletions_never_get_vms(self):
        env = {"ER_EVENT": "push", "ER_ACTOR": "me", "ER_DEFAULT": "linode", "ER_DELETED": "true"}
        self.assertEqual(er.choose(env), "github")
        self.assertEqual(er.choose({**env, "ER_DELETED": "false"}), "linode")
        self.assertEqual(er.choose({**env, "ER_DELETED": ""}), "linode")
        self.assertEqual(er.choose({**env, "ER_MESSAGE": "CI-Runner: linode"}), "github")


class JobsInputTests(Base):
    def _run(self, h, jobs):
        from unittest import mock
        with mock.patch.object(er, "build_context", return_value=h.ctx):
            return er.main(["up"], {**h.env, "ER_JOBS": jobs})

    def test_jobs_may_be_separated_by_any_whitespace(self):
        for jobs in ("quality e2e", "quality\ne2e", "  quality\t\te2e\n", "quality\r\ne2e\r\n"):
            with self.subTest(jobs=jobs):
                h = self.harness()
                self.assertEqual(self._run(h, jobs), 0)
                self.assertEqual(len(h.world.vms), 2)

    def test_no_jobs_is_a_readable_error(self):
        import contextlib
        import io
        h = self.harness()
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            self.assertEqual(self._run(h, "  \n"), 1)
        self.assertRegex(buf.getvalue(), r"::error::up needs at least one job name.*`jobs` input")


if __name__ == "__main__":
    unittest.main()
