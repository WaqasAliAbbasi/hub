# Hub

One small server hosting all my side projects, on NixOS. The OS is declared in this
repo and the box applies it by itself; each app lives in its own repo and deploys
through a locked door. Adding a project is an entry here and a `hub.yml` there —
no DNS change, no certificate step, and no stored SSH key in CI.

![App repos deploy through a keyless door into the hub server, where Traefik routes *.waqasali.dev to each app, backed up hourly with restic.](docs/cover.png)

## How it works

```
Hetzner cx33 (4 vCPU / 8 GB, fsn1) — Primary IPs 2.31.71.76 / 2a01:4f8:c015:1d73::1
NixOS 26.11, declared in flake.nix + hosts/hub/, applied by comin from this repo
│
├── platform stacks        stacks/{traefik,dozzle}, one systemd unit each
│     traefik              :80 :443 — routes the door writes, auto Let's Encrypt
│
├── /srv/<app>/            owned by each app's own repo, deployed through the door
│     compose.yml          written by the door from the app's hub.yml
│     .release/            kept, still encrypted, so a fresh box can redeploy it
│     data/                anything stateful; restic backs it up
│
└── restic → Spaces        hourly; a fresh box restores and redeploys itself
```

`*.waqasali.dev` is a wildcard DNS record pointing at Primary IPs that outlive the
server, so a new subdomain works the moment an app's route names it, and rebuilding the
box never changes DNS. Traefik routes apps by the files the deploy door writes, and the
platform's own stacks by Docker label (through a filtered socket proxy), and obtains a
certificate per host over HTTP-01. The apex `waqasali.dev` stays on GitHub Pages.

The ownership split is deliberate: **hub owns the box and the platform; each app's repo
owns its app.** Shipping an app never means running Terraform or editing this repo.

## Layout

| Path | Owns | Changes |
|---|---|---|
| `terraform/` | Server, Primary IPs, firewall, DNS, the Spaces bucket | Rarely |
| `flake.nix`, `hosts/hub/` | The OS: users, sshd, Docker, timers, platform stacks, the deploy door, comin | Occasionally |
| `stacks/` | Platform services (Traefik, Dozzle) as compose files, plus the backup script | Occasionally |
| `projects/freshrss/` | One off-the-shelf image deployed from here (no repo of its own) | Rarely |
| Each app's own repo | That app's `hub.yml`, its deploy workflow, its (encrypted) secrets | Constantly |

`docs/design.md` is how it's put together and why, plus upkeep and open issues.
`docs/new-project.md` is how to add an app; `docs/disaster-recovery.md` is how to
rebuild the box.

## Deploying

**A host change** is a commit to `main`. comin polls every 60 seconds and switches the
box to it. It only deploys a commit signed by my SSH key or by GitHub's web-flow key,
and only a fast-forward of what it last deployed, so `main` is the source of truth and
an old signed commit can't roll the box back. Branch protection on `main` requires
signed commits and forbids force-pushes and deletion.

**An app deploy** goes through the door, with no deploy key:

```
app CI                                     box
──────                                     ───
build + push image (unchanged)
opkssh login github     (GitHub vouches for the repo; no stored key)
ssh <app>@hub ── stdin: hub.yml ─────────► the login for that repo can run one thing:
                 (tag filled in)            `sudo hub-deploy <its app>`. No shell, no
                 + secrets.enc.env          forwarding, not in `docker`. hub-deploy, as
                   (still encrypted)        root, takes a per-app lock, reads hub.yml,
                                            decrypts secrets with the hub key, writes
                                            the compose file, pulls → migrates while
                                            the old release serves → `up -d`, writes
                                            the routes, and keeps the release.
◄──────────────── log + exit code ─────────
wait for /health to report the new SHA
```

CI proves which repo and environment it is with GitHub's OIDC token (opkssh); nothing
is minted, copied, or leaked. Each app is registered in `hosts/hub/apps.nix` — repo,
its numeric id, a pinned uid, its hostnames — which creates its login, binds it to that
repo's `production` environment (which you restrict to `main` in GitHub), and limits it
to `hub-deploy <app>`. A compromised repo can't touch another app, nor its secrets:
every app's `secrets.enc.env` names its app (`HUB_APP`), and the door decrypts none
for any other.

An app doesn't send a compose file. It sends `hub.yml`, a manifest that can only say
safe things (images, environment, state under `./data`, routes to its own hostnames),
and the door writes the compose file and Traefik routes from it. So there's no
`privileged`, host namespace, socket mount or published port to refuse: there's no way
to say one. Anything else in the manifest is refused, and the running release keeps
serving.

## Setup and rebuilding

Prerequisites: `terraform`, `sops`, `age`, `docker` (for `bin/nix` and
`bin/install-box`), `dig`, `rsync`, and a Hetzner Cloud token plus a DigitalOcean token
with DNS and Spaces access.

Secrets are committed encrypted; you need the age key that decrypts them (see
`docs/disaster-recovery.md`), not a fresh one. The Terraform tokens live in
`terraform/secrets.enc.env` (a `.example` beside it lists the keys):

```sh
make init
make plan
make apply        # create/update the server, Primary IPs, firewall, DNS, bucket
```

Then install the OS. This **erases the server's disk**, installs NixOS from the repo,
and on first boot restores every app's data from restic and redeploys its kept release:

```sh
bin/install-box 2.31.71.76     # refuses unless the IP is what ssh.waqasali.dev resolves to
```

`bin/install-box` builds on the server itself (it's x86_64, unlike this Mac) and
installs the box's host key from this repo, so sops-nix can decrypt the hub key and
platform secrets on first boot. It asks before trusting each bootstrap/kexec SSH host
key: verify the fingerprint through Hetzner's console before accepting it (see
`docs/disaster-recovery.md`). From then on the box updates itself; `make apply` is
only for the cloud layer.

The whole system can be built locally without installing anything, in a Linux
container: `bin/nix build .#nixosConfigurations.hub.config.system.build.toplevel`.

## Everyday commands

```sh
make check     # evaluate the whole system: types, options, assertions (no build)
make build     # build everything, as CI does
make test-door # the deploy door's policy tests, natively (~2s)
make show UNIT=backup.service   # read a generated unit; ETC=ssh/sshd_config for /etc
make ssh       # shell on the box (root)
make ps        # what is running
make logs      # tail traefik
make disk      # disk usage, and when Docker cleanup last ran
make prune     # run the weekly Docker cleanup now
make ip        # the box's public IPv4
```

## Secrets

Every credential is committed here, sops-encrypted. `.sops.yaml` is public-key
material, and three recipients matter:

| Recipient | Decrypts | Held by |
|---|---|---|
| your age key | everything in this repo | you, and your password manager |
| the **hub key** (`hosts/hub/keys/hub.age.pub`) | app secrets under `projects/` | the box, via `/run/secrets` |
| the box's **host key** (age form) | the box's own secrets under `hosts/hub/` and `stacks/` | only the box |

The hub key is permanent — it survives rebuilds and OS upgrades — and is what lets the
box decrypt each app's secrets at deploy while CI never sees plaintext or a key. The
box's host key is pre-generated and stored in this repo (encrypted to you), so a rebuilt
box has the same one. App repos add the hub key to their own `.sops.yaml`.

Files:

| File | Holds | Used by |
|---|---|---|
| `terraform/secrets.enc.env` | Hetzner + DigitalOcean tokens, account-level Spaces keys | Terraform |
| `hosts/hub/secrets.enc.yaml` | the hub key, the GHCR read token | sops-nix on the box |
| `stacks/backup/secrets.enc.env` | scoped `hub-backup` Spaces key, restic repo + password | the backup timer |
| `projects/*/secrets.enc.env` | each project's own secrets | the box, at deploy |

```sh
make secrets FILE=stacks/backup/secrets.enc.env   # opens $EDITOR, re-encrypts on save
```

sops finds your private key at its macOS default,
`~/Library/Application Support/sops/age/keys.txt`, with no flags. **Back it up to your
password manager.** It decrypts everything here, including the host key, the hub key and
`RESTIC_PASSWORD`; nothing else has a copy. Losing it means every backup in Spaces is
unreadable forever.

On the box, sops-nix decrypts its secrets into `/run/secrets`, which is in memory.

## Backups

`restic` runs hourly against every `/srv/*/data` and `/srv/*/.release`. Databases are
copied consistently first, since restic reading a file mid-write can tear it: a
`pg_dumpall` of any running Postgres, and a `VACUUM INTO` copy of every SQLite database
under `/srv/*/data` (found by its header, so a new app needs nothing). One snapshot holds the whole box at one
moment. Retention is 24 hourly / 7 daily / 4 weekly / 3 monthly, applied daily and
grouped by tag so adding an app doesn't fork the group. The scoped `hub-backup` Spaces
key is separate from the one authenticating Terraform's state backend.

Neither backups nor the restore marker exists on a box that hasn't been restored yet,
so an empty fresh box never becomes the newest snapshot.

A fresh box restores itself in order: platform stacks start, `hub-restore` restores each
app's data and `.release` from the newest snapshot that has it (its databases from their
consistent copies in that snapshot), then `hub-redeploy`
deploys every kept release through the door, policy check included. No clicks. Manual
restore is in `docs/disaster-recovery.md`.

## Sizing

| Workload | Reserved |
|---|---|
| Docker daemon + Traefik | ~0.2 GB |
| StudentBase web + api | ~1.0 GB |
| Postgres | ~0.4 GB |
| Redis (capped `maxmemory 150mb`) | ~0.2 GB |
| Dozzle | ~0.05 GB |
| FreshRSS | ~0.3 GB |
| **Subtotal** | **~2.2 GB** |

Running on a Hetzner **CX33** (4 vCPU / 8 GB, fsn1) for headroom — builds, Postgres
restores and traffic spikes all want it. Single box, no HA: reboots are downtime, on
purpose.

## Known tradeoffs

- **Only the socket proxy holds the Docker socket.** Dozzle talks to a GET-only filtered
  API (`socket-proxy` in `stacks/traefik/compose.yml`, on an `--internal` network);
  Traefik has no Docker access at all, since every route is a file.
- **Dozzle isn't on the internet.** It can read every container's logs and environment,
  so it listens only on the box's loopback, reached by `make dozzle` (an SSH tunnel as
  root, who sees all of that anyway).
- **Inside an app, nothing authenticates.** Each app's routed services share
  `edge-<app>` with Traefik alone, so no app can reach another's containers, or Dozzle.
  Within one app,
  though, any service can reach any other (`docs/new-project.md`).
- **Backups are versioned, not immutable.** The box's readwrite Spaces key could
  `restic forget` everything; bucket versioning keeps deleted objects recoverable for 30
  days. The same key can still purge versions via the raw S3 API — Spaces has no object
  lock.
- **`hub-deploy` is our own security-critical code.** Small, policy-checked, and covered
  by tests for every refusal, but not a product. The alternative — a `deploy` user in
  the `docker` group with a key in every repo — was root-equivalent from any app.
- **Real users share the box with experiments.** StudentBase's traffic runs alongside
  side-project containers being actively broken. Mitigated by `mem_limit` on every
  service plus restore-tested backups.

## Adding a project

See `docs/new-project.md`. In short: register it in `hosts/hub/apps.nix`, give it a
`hub.yml`, and have its workflow call
`WaqasAliAbbasi/hub/.github/workflows/deploy.yml@main` with `id-token: write`.
