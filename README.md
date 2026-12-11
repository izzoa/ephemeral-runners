# linode-ephemeral-runners

Single-use GitHub Actions runners on Linode: every job gets a brand-new VM and a
just-in-time runner that accepts exactly one job, and the VM is deleted afterwards.
No state carries from one job to the next.

It is a small set of composite actions plus one standard-library Python module. Any
repository can use it; several repositories can share one Linode account.

**Requirements.** This repository must be public (or shared with the consuming repositories
under *Settings > Actions > General > Access*), the pinned commit must exist, and an
organization's allowed-actions list must include it. GitHub downloads every action a job
references when the job starts, even for a step whose `if` is false, so a bad reference
fails the `choose` and `runners` jobs on the hosted path too.

> **Cost.** On a **public** repository GitHub-hosted runners are free and are already
> fresh VMs, so this is only worth it when you want to run on infrastructure you control.
> Linode bills per hour, rounded up: with the default plan (`g6-standard-4`, $0.072/h) a
> job costs at least $0.072, and a three-job run about $0.22. A powered-off Linode is
> still billed, which is why VMs are deleted.

## How it works

```
choose ──► runners (up) ──► your jobs run on the new VMs ──► cleanup (down, always)
                                                       reap (scheduled safety net)
```

1. **`choose`** decides per run: `github` (hosted) or `linode`. Pull requests, forks and
   Dependabot always get hosted runners.
2. **`up`** creates one VM per job name. Each VM boots through cloud-init, installs Docker
   and the runner, registers with a just-in-time config that is valid for one job, and
   waits. `up` returns once every runner is online and prints a JSON map of job name to
   runner label.
3. Your jobs use that label in `runs-on`.
4. **`down`** (a final job with `if: always()`) deletes this run's VMs and any leftover
   runner registrations.
5. **`reap`** (scheduled) deletes VMs that outlived their time to live and cancels the
   workflow run that was waiting on one.

## Quick start

1. **Linode.** Create an API token with **Linodes: read/write**, as an **unrestricted user**
   (the API only accepts tags from one, and everything here is tag-based). A token cannot be
   limited to some Linodes, so use a **dedicated Linode account** that holds nothing else. Create a
   **Cloud Firewall** that drops all inbound traffic and note its numeric id. Turn off
   "automatically enroll new Linodes in Backups" (it adds about 20% to the cost).
2. **GitHub.** Per repository, create a fine-grained token for that repository only with
   **Administration: read and write** and an expiry date.
3. **Secrets and variables** on the consuming repository:

       gh secret set LINODE_TOKEN -R OWNER/REPO
       gh secret set RUNNER_ADMIN_TOKEN -R OWNER/REPO
       gh variable set LINODE_FIREWALL_ID --body 123456 -R OWNER/REPO

4. **Workflows.** Copy [`examples/ci.yml`](examples/ci.yml) and
   [`examples/reaper.yml`](examples/reaper.yml), and pin every `uses:` to a full commit
   SHA of this repository.
5. Under **Settings > Actions > General > Approval for running fork pull request workflows
   from contributors**, select **Require approval for all external contributors**.

## Using it in a workflow

The pattern has four parts; [`examples/ci.yml`](examples/ci.yml) is complete.

- A `choose` job (no secrets, no token permissions).
- A `runners` job that **always runs**, but only calls `up` when the target is `linode`.
  When it is `github` the outputs stay empty and the next jobs fall back to a hosted label.
  Because the job itself is never skipped, nothing downstream can be skipped by accident.
- Your jobs, each with:

      needs: runners
      runs-on: ${{ needs.runners.outputs.attempt == github.run_attempt && fromJSON(needs.runners.outputs.labels || '{}').JOBNAME || 'ubuntu-latest' }}

  The `attempt` comparison matters: **Re-run failed jobs** does not re-run `runners`, so its
  old labels point at VMs that are gone, and the comparison sends such a job to the hosted
  fallback instead of queueing forever.
- A `runners-cleanup` job with `needs: [choose, runners, ...your jobs]` and
  `if: ${{ always() && needs.choose.outputs.target == 'linode' }}`. It deletes everything
  the run provisioned, so use one cleanup job per run, after every job that uses the
  runners.

Job names given to `up` (`jobs: quality e2e`, separated by spaces or newlines) are the keys
of the `labels` output. They may contain letters, digits, `-` and `_`. `.name` works for any
name that starts with a letter or `_`; otherwise write `fromJSON(...)['name']`.

**A failed provisioning step skips your jobs, and GitHub reports a skipped job as
successful.** If branch protection requires checks named after your jobs, a run whose
`runners` job failed can look green. Add a final job that fails unless everything succeeded,
and require only that one ([`examples/ci.yml`](examples/ci.yml) has it as `ci-result`).

**Do not publish service-container ports to every interface.** On a hosted runner
`ports: - 5432:5432` is harmless; on a VM with a public address it exposes the database to
the internet. Write `127.0.0.1:5432:5432`. The Cloud Firewall (required by default) is the
second layer, not the first.

## Choosing the target

The first rule that applies wins:

1. A manual run's `runner` input (`gh workflow run ci.yml -f runner=linode`).
2. On a push: a line of its own in the tip commit message,

       git commit -m "fix: something" -m "CI-Runner: linode"

   (`github` forces hosted when the default is Linode; the key is configurable and the match
   is case-insensitive; a malformed line produces a warning instead of being ignored silently).
3. The repository variable you pass as `default` (for example `CI_RUNNER`).
4. GitHub-hosted.

Pull requests (forks included), Dependabot, branch and tag deletions, schedules and
everything else are always hosted.
A merged contributor commit can carry a trailer too, so read commit messages when you merge.

## Reference

### `choose`

| Input | Default | |
|---|---|---|
| `request` | | The manual `workflow_dispatch` choice. |
| `default` | | Default for pushes, usually `${{ vars.CI_RUNNER }}`. |
| `trailer-key` | `CI-Runner` | Commit-message line key. |

Output: `target` (`github` or `linode`).

### `up`

| Input | Default | |
|---|---|---|
| `jobs` | required | Job names, one VM each, separated by spaces or newlines. |
| `linode-token` | required | Linode token (Linodes read/write). |
| `github-token` | required | Fine-grained token, Administration read/write, this repository only. |
| `api-token` | `github.token` | Low-privilege token for the public runner-release lookup. |
| `firewall-id` | | Cloud Firewall id. **Required** unless `allow-no-firewall`. |
| `allow-no-firewall` | `false` | Create VMs that are open to the internet. Not recommended. |
| `region` | `us-sea` | Must support Metadata and Cloud Firewalls. |
| `type` | `g6-standard-4` | Linode plan (8 GB, 4 vCPU). |
| `image` | `linode/ubuntu24.04` | Must support cloud-init. |
| `packages` | | Extra apt packages. Docker, git, curl, jq, build tools are always installed. |
| `registry-mirror` | | https URL of a Docker registry mirror, against anonymous Docker Hub pull limits. It becomes part of your image supply chain. |
| `runner-version` | latest | Pin an `actions/runner` version. |
| `max-age-minutes` | `120` | Lifetime (15 to 10080) before any reaper deletes the VM. Set it above your longest job plus provisioning. |
| `max-vms` | `12` | Refuse to start when this many tagged VMs already exist. A guard against loops and accidents, not a security control. |
| `online-timeout-seconds` | `600` | How long to wait for every runner. |
| `allow-extra-labels` | `false` | See "Security model". |
| `tag` | `ephemeral-runner` | Linode tag marking VMs owned by this tool. Use the same value in `reap`. Must not start with `ttl-` or `run-`. |

Outputs: `labels` (JSON, job name to runner label) and `attempt`.

### `down`

Inputs `linode-token`, `github-token`. Deletes this run's VMs (tag
`run-<repository id>-<run id>`, whatever base `tag` they carry) and runner registrations
named `er-<repository id>-<run id>-...`. VMs go first, because they bill. It keeps going
past individual failures, reports all of them, and is safe to run again.

### `reap`

Inputs `linode-token`, `github-token` (optional), `default-ttl-minutes` (`120`), `tag`.
Deletes tagged VMs older than their own `ttl-N` tag, so one reaper can serve repositories
with different job lengths. With a `github-token` and `actions: write` permission it also
cancels this repository's runs whose VM expired, so a run waiting for a runner that no longer
exists does not sit in the queue for a day. Schedule it every 30 minutes
([`examples/reaper.yml`](examples/reaper.yml)).

## Sharing one Linode account across repositories

Everything is named by repository and run, never by project:

| Thing | Name |
|---|---|
| VM label and runner name | `er-<repository id>-<run id>-<attempt>-<nonce>-<job>` (the nonce is 6 random hex characters, new for every `up` call) |
| Tags on every VM | `ephemeral-runner`, `run-<repository id>-<run id>`, `ttl-<minutes>` |

`max-vms` counts every tagged VM in the account, and any repository's reaper may delete any
expired VM because the expiry travels with the VM. Give each repository its own
`github-token`; a single Linode token serves all of them. Two `up` calls in one run (a matrix,
a reusable workflow) get different nonces, so they cannot collide, and a failing call deletes
only its own VMs.

## Failure handling

- **Retries.** Every call is retried up to five times with exponential backoff and jitter on
  network errors, 408/425/5xx, rate limits (429, or a GitHub 403 that says so) and Linode's
  "busy" reply, honouring `Retry-After` (up to a minute). A create call is only replayed
  blindly when it provably did not run (a rate limit, Linode's load-balancer HTML 400, a
  connection that never opened); after any other transient failure the tool checks what the
  server actually did, with the same retry budget, so a lost response never produces a
  duplicate VM or a stuck runner registration. While waiting for runners to come online, a
  GitHub outage between polls is ridden out until the timeout instead of destroying VMs
  that are already billing; a bad token still fails at once.
- **Cleanup.** `down` deletes VMs and deregisters runners independently, so one failure never
  skips the rest, and the cleanup job runs on failure and cancellation.
- **Cancel and timeout.** `up` runs as the step's own process, so a cancel (SIGINT) makes it
  delete what it created, ignoring the SIGTERM that follows. GitHub gives a cancelled step
  about ten seconds in total, so treat that as best effort: the `always()` cleanup job and the
  reaper are the guarantee. A force-cancelled run skips even those, until the reaper runs.
- **Re-runs.** *Re-run failed jobs* sends jobs to the hosted fallback if provisioning had
  succeeded in the earlier attempt, and provisions again if it had failed. *Re-run all jobs*
  provisions new VMs.
- **Provisioning fails** (quota, bad token, bootstrap error): the run is red and the VMs are
  deleted. Start a manual run with `runner=github` to build anyway.

## Security model

- Secrets reach a job only through the workflow file. **Anyone who can push a branch can edit
  a workflow and read the repository secrets** (the `LINODE_TOKEN` and `RUNNER_ADMIN_TOKEN`
  too). Fork pull requests and Dependabot do not receive them. So treat write access as the
  trust boundary, and note that an Administration token is effectively repository admin.
  An Environment can narrow that, but not with the example as written: its `runners` job
  runs on every event, and GitHub checks an Environment's branch rules for every job that
  names it, so a push to a branch the Environment refuses would fail that job on the hosted
  path too. To use one, put `environment:` only on a provisioning job that is skipped when
  the target is `github`, and let your jobs run when it is `success` or `skipped`
  (`if: ${{ !cancelled() && needs.choose.result == 'success' && contains(fromJSON('["success","skipped"]'), needs.provision.result) }}`).
  That variant has not been run here; try it on a branch first.
- **Fork pull requests** always use hosted runners and have no secrets, so they cannot
  provision anything. GitHub's guidance is not to use self-hosted runners with public
  repositories because a fork pull request can ask for one; the approval setting is your
  control, and you should read workflow changes before approving a run.
- **Runner labels.** Each runner is registered with one label that is unique to its run,
  its `up` call and its job; the random part cannot be guessed from the public run id, so
  another workflow cannot queue a job for it. The tool refuses to continue if an online
  runner carries any other label (for example `self-hosted`), because another job could then
  claim it while it is idle. Set `allow-extra-labels: true` only if you accept that.
- **The VMs.** SSH is disabled on first boot and the root password is random and discarded.
  The `runner` user has passwordless `sudo`, as on hosted runners. The VM holds no token of
  yours; the just-in-time runner config is consumed by its single job. Outbound traffic is
  open, as on hosted runners, so a job can still send its own data anywhere.
- **Network.** Provisioning refuses to start without a Cloud Firewall. Bind service-container
  ports to `127.0.0.1` as well.
- **Tokens.** Both tokens appear only in the `up`, `down` and `reap` steps. The runner
  release lookup uses the low-privilege `api-token`, never the admin token. Redirects are not
  followed, and tokens are scrubbed from error messages.
- **Supply chain.** The runner tarball is verified against the release's published SHA-256,
  which comes from the same GitHub API response, so it checks integrity but not
  authenticity. Pin `runner-version` if you want a fixed runner. Pin this repository's
  actions to a full commit SHA.

## Cost and limits

- Billing is per started hour per VM. Cancelled and failed runs still bill an hour per VM.
- Use a `concurrency` group per workflow and ref (as the example does); different branches
  and tags each provision their own VMs. Set a **billing alert** on the Linode account;
  `max-vms` only guards accidents.
- On a private repository the `choose`, `runners` (which waits while the VMs boot, up to the
  online timeout) and cleanup jobs use hosted minutes too, which can outweigh the minutes
  saved for short jobs.
- The reaper is a scheduled workflow, and GitHub may delay or drop those under load, so its
  30 minutes is best effort. A short `max-age-minutes` and a billing alert are the real
  limits.
- Linode accounts have their own limit on the number of instances; exceeding it fails
  provisioning with Linode's error message.
- Linux x64 only. GitHub Enterprise Server is not supported.

## Debugging a VM that never comes online

VMs have no SSH and are deleted on failure, so their logs disappear. To reproduce a bootstrap
failure, print the cloud-config and boot one VM by hand:

    python3 ephemeral_runners.py user-data debug

Paste the output into **Add User Data** when creating a Linode in Cloud Manager (use a region
with Metadata, `linode/ubuntu24.04`, a firewall), then read `/var/log/cloud-init-output.log`
from the Lish console. The runner step at the end fails because the config is a placeholder;
everything before it is exercised. Delete the VM afterwards.

## Development

    python3 -m unittest discover -s tests -v

The tests run against in-memory Linode and GitHub fakes with fault injection (timeouts, 5xx,
429, lost responses, interrupts); nothing touches the network.

## Not yet verified against the real services

These were checked against documentation and source, not against live accounts: that
`runner_group_id: 1` is accepted for a user-owned repository, that `firewall_id` together
with `interface_generation: legacy_config` works on your account, that deleting a VM that is
still booting is accepted (it is retried if Linode answers "busy"), that the bootstrap's
packages and runner install succeed on `linode/ubuntu24.04` end to end, and that a freshly
registered just-in-time runner carries only its own label, and that the `docker-compose-v2`
package installs next to `docker.io` on that image. The first live run is the test of all of
these.

## License

[MIT](LICENSE).
