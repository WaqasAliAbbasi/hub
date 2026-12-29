# Design

How the box is put together and why. The README is the overview; this is the detail
behind it. `docs/new-project.md` adds an app, `docs/disaster-recovery.md` rebuilds the box.

## Layers

| Layer | Defined in | Applied by |
|---|---|---|
| Server, Primary IPs, firewall, DNS, Spaces | `terraform/` | `make apply` (rare) |
| The OS: users, sshd, Docker, timers, the deploy door | `flake.nix`, `hosts/hub/` | comin, pulling hub's `main` |
| Platform stacks (Traefik, socket-proxy, Dozzle) | `stacks/*/compose.yml` | a systemd unit each (`hosts/hub/stacks.nix`) |
| Platform secrets | sops files here, encrypted to you + the box | sops-nix → `/run/secrets` (in memory) |
| Apps: `hub.yml`, `secrets.enc.env` | **each app's own repo** | the app's CI, through the deploy door |
| App secrets | the app's repo, encrypted to you + the **hub key** | decrypted only by the box, at deploy |
| Data | `/srv/<app>/data` | restic → Spaces hourly; restored by itself on a fresh box |

Apps are plain Docker images run by `docker compose`, so their repos work locally and,
if NixOS ever stops being a good bet, leaving it is cheap.

## The deploy door

CI logs in as the app's own user with opkssh (GitHub's OIDC token proves the repo and its
`production` environment; no stored key). That login's forced command is
`sudo hub-deploy <app>`, and sudo allows nothing else. On stdin it sends `hub.yml` (image
tags filled in) and `secrets.enc.env`, still encrypted. `hub-deploy`, as root
(`hosts/hub/door/hub_deploy.py`):

1. takes a per-app lock;
2. reads `hub.yml`, refusing anything it doesn't describe;
3. decrypts the secrets with the hub key, refusing them unless `HUB_APP` names this app;
4. writes the compose file, pulls, runs the pre-deploy service (a migration) while the
   old release serves, then `up -d`. If the new release doesn't start, or a routed port
   doesn't answer steadily, the old one is started again;
5. writes the app's Traefik routes;
6. keeps the release, still encrypted, in `/srv/<app>/.release`.

It fails closed: on any refusal or error the running release keeps serving, or is put
back. A migration isn't undone, so it must suit the release before it too. The failed
release's last log lines are in `/srv/<app>/failed-release.log`, and a failed deploy
alerts your phone (`hosts/hub/alerts.nix`). Traefik and Dozzle alert but aren't put back.
So does `hub-watch`, within two hours, if backups fail or the box isn't running hub's
`main` (a rewritten history, an unsigned commit, a failed build).

**Generated, not checked.** An app can't send a compose file, only `hub.yml`, which can
say only safe things (`docs/new-project.md` has the full list). The door writes the rest:

- every service gets `no-new-privileges` and the app's own network; only a routed
  service joins `edge-<app>`, shared with Traefik alone, under the alias
  `<app>--<service>` (names can't contain `--`, so no app can take another's);
- ghcr.io images only from the app's own repositories (apps.nix `images`), since the
  box's token reads every private package; every image needs a tag or digest;
- bind mounts only under `./data`, never nested or through a symlink;
- no ports, capabilities, devices, host namespaces, labels, builds, `env_file`,
  `include` or `extends`: there's no way to say them;
- every `$` is escaped, so compose interpolates nothing; secrets go in `secrets.env`,
  which compose never reads for its own settings;
- routes are a file per app in Traefik's file-provider directory: `Host()` on the app's
  own hostnames only. Traefik's Docker provider sees only the platform's stacks, so a
  label, in compose or baked into an image, routes nothing.

The tests in `hosts/hub/door/` run every real app's `hub.yml` through the real
`docker compose config` and cover each refusal. They run in the Nix build, so the system
doesn't build while one fails.

As root only: `hub-deploy --retire <app>` (for an app already removed from `apps.nix`:
`down`, decrypted secrets removed, archived to `/srv/.retired/<app>-<timestamp>`), and
`--restore` / `--redeploy`, which systemd runs on a fresh box.

## Who can become root

| Path | Root? |
|---|---|
| An app's CI | **no**: a GitHub-verified repo, one command, one app, policy-checked |
| Your SSH key | yes, deliberately; it's the only key `root` accepts |
| A merge to hub's `main` | yes, through comin, which deploys only commits signed by your key or GitHub's web-flow key, and only fast-forwards; `main` takes only signed commits and can't be force-pushed or deleted. So: GitHub write access to hub |
| A container escape (kernel bug) | `no-new-privileges`, and the box reboots into patched kernels by itself |

## A fresh box

`make apply` creates the server on the **same Primary IPs** (DNS never changes), and
`bin/install-box` installs NixOS with the host key stored here (encrypted to you), so
sops-nix decrypts the hub key and platform secrets on first boot. Then, in order:

1. Platform stacks start.
2. `hub-restore` (once, until `/srv/.restored` exists): for each app in `apps.nix`, the
   newest snapshot holding its data, restoring `/srv/<app>/data` and `.release`. Each
   SQLite database is replaced by its `VACUUM INTO` copy from that snapshot (restic
   copies a database and its `-wal` one after the other, so the live pair can be from
   different moments, and malformed). Each Postgres is rebuilt from the `pg_dumpall` in that same snapshot, not from the
   data directory restic copied while it ran. If loading the dump fails, the copied
   directory is kept instead. It refuses to restore over data that's already there.
3. `hub-redeploy` (once, `/srv/.redeployed`) deploys every kept release through the door,
   policy check included.

Backups don't run until the box is restored, so an empty fresh box never becomes the
newest snapshot.

## Why these choices

| Choice | Over | Because |
|---|---|---|
| NixOS | bootc + quadlets | `/etc` is merged rather than declared, so drift returns; Podman, not Docker |
| NixOS | Ubuntu + doco-cd | fixes deploys but leaves the host imperative. **The fallback** if NixOS goes badly |
| A door into the box's own Nix | Dokku, Coolify, Dokploy, CapRover | app state lives in their database, not git; no per-app scoped credentials |
| Push through a locked door | comin pulling apps too | apps would have to live in hub, or the box would need keys to private repos |
| opkssh (GitHub OIDC) | per-app SSH keys | nothing to mint, copy, rotate or leak |
| A permanent hub key on the box | GitHub secrets, or pushing secrets from the laptop | GitHub secrets can't be read back; pushing is a manual step on every change |
| compose under systemd | compose2nix, quadlet-nix, Arion | apps keep compose as their source of truth, and migrate-while-serving |
| comin | deploy-rs, Colmena | push tools need SSH into the box for host changes too |
| sops-nix | agenix | secrets were already sops dotenv files |
| rootful Docker, root only | rootless Docker, `userns-remap` | rootless loses client IPs through its port forwarding; remapping shifts the uids of existing data |

## Risks

- **NixOS releases are mandatory twice a year** (May, November). Each is supported about
  seven months and removes options. Read the release notes; expect fixes.
- **Nix governance.** The hedge is the design: apps are plain images.
- **Slow iteration**: the build runs x86 under emulation on the Mac. `make test-door`
  (~2s), `make check` (~3s) and `make show UNIT=…` cover most edits; `make build` before
  pushing. Look options up in the pinned nixpkgs (`bin/nix eval` of `options.<path>`)
  rather than from memory.
- **`hub-deploy` is our own security-critical code.** Keep it small; every refusal has a test.
- **uid collisions.** Container data keeps its numeric owner (FreshRSS 33, Postgres 999).
  Every account's uid is pinned, and an assertion keeps 33 and 999 free.
- **SSH is open to the internet**, because CI has to reach it: keys and GitHub identities
  only, fail2ban, and every CI login is a forced command.

## Upkeep

- **Every six months**: the NixOS release upgrade as a reviewed PR, release notes read.
- **Every six months**: a rebuild drill. Last done 2026-11-28: about 14 minutes down,
  of which the restore took 44s and the redeploy 54s. On the box, stop every app
  container except Postgres (the backup dumps it running), `systemctl start
  backup.service`, check the snapshot has each app's `data` and `.release`, the
  SQLite copies and the dump, then stop Postgres. From here,
  `terraform apply -replace=hcloud_server.hub` (through `sops exec-env
  terraform/secrets.enc.env`; the plan should touch only the server), then
  `bin/install-box`. Watch `hub-restore` and `hub-redeploy`, then check every
  hostname. If disko's `mkfs` can't find a `/dev/disk/by-partlabel/…` path, that's
  a race; rerun `bin/install-box` against the installer it left running.
- **Monthly**: Renovate's PR, and one for each major. Security fixes come when published.
- **Weekly**: Renovate's `flake.lock` update. Both merge themselves once CI passes, which
  deploys; majors of Terraform providers and of hub's own actions don't.
  `bin/smoke-stacks` is what vouches for the images here.

## Open

- **Your age key in the Secure Enclave** (optional). `age-plugin-se` would keep it in the
  Mac's security chip behind Touch ID, with the current key as a break-glass copy in the
  password manager. Check that sops loads age plugins first.
