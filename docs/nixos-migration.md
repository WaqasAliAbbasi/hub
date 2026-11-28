# NixOS migration

Moving the hub box from Ubuntu (`cloud-init.yml` + `ops/` + a root-equivalent `deploy` user)
to NixOS with a locked-down deploy path. Blue/green: a new box is built in its **final**
shape, rehearsed until it is boring, then traffic moves to it. The old box is not modified
(beyond swapping SSH keys) and stays powered off as a fallback until it's retired.

Started 2026-11-27. Tick items off here as they land, so any session can pick up where the
last one stopped.

## Why

- **The box drifts from the repo.** `cloud-init.yml` is frozen after day one, `ops/provision.sh`
  can add things but never remove them, and nothing records hand edits.
- **`deploy` is root.** Membership of the `docker` group is root-equivalent, its single key
  sits in the secrets of four repos, and any of them can overwrite any app. One leaked
  Actions secret, or one compromised action in any app's workflow, is root on the box.
- **CI holds the key to every app's secrets** (`SOPS_AGE_KEY`) and pipes plaintext over SSH.
- **Rebuilding is a runbook, not a command.** `docs/disaster-recovery.md` is six manual steps.

The ownership split stays exactly as the README describes it: hub owns the box and the
platform; each app's repo owns its app. Only the door between them changes.

## Target design

| Layer | Defined in | Applied by |
|---|---|---|
| Server, Primary IPs, firewall, DNS, Spaces | `terraform/` | `make apply` (rare) |
| The OS: users, sshd, Docker, timers, the deploy door | `flake.nix`, `hosts/hub/` | comin, pulling hub's `main` |
| Platform stacks (Traefik, socket-proxy, Dozzle) | `stacks/*/compose.yml` | systemd units declared in Nix |
| Platform secrets | sops files here, encrypted to you + the box | sops-nix → `/run/secrets` (tmpfs) |
| Apps: `hub.yml`, `secrets.enc.env` | **each app's own repo** | the app's CI, through the deploy door |
| App secrets | the app's repo, encrypted to you + the **hub key** | decrypted only by the box, at deploy |
| Data | `/srv/<app>/data` | restic → Spaces hourly; auto-restored on a fresh box |

Hub stays public: it holds the door and the rules, not the apps. Apps stay plain Docker
images run by `docker compose`, so their repos work locally, StudentBase keeps "migrate
while the old release serves", and if NixOS ever stops being a good bet, the exit is cheap.

### The deploy door

```
app CI                                     box
──────                                     ───
build + push image (unchanged)
opkssh login github     (GitHub vouches for the repo; no stored key)
ssh <app>@hub ── stdin: hub.yml ─────────► the login for that repo can run one thing:
                 (tag filled in)            `sudo hub-deploy <its app>`. No shell, no
                 + secrets.enc.env          forwarding, not in `docker`. hub-deploy, as root:
                   (still encrypted)         1. takes a per-app lock
                                             2. reads hub.yml (refusing what it can't say)
                                             3. decrypts secrets with the hub key
                                             4. writes compose.yml, pull → migrate (old
                                                release serving) → up -d
                                             5. writes the app's Traefik routes
                                             6. keeps the release in /srv/<app>/.release
◄──────────────── log + exit code ─────────
wait for /health to report the new SHA
```

- **No deploy keys.** CI proves which repo (and which environment) it is with GitHub's OIDC
  token, via opkssh. Registering an app is an entry in `hosts/hub/apps.nix` (repo, a pinned
  uid, its hostnames), which creates its login, binds it to that repo's `production`
  environment (deployable from `main` only), and limits it to `hub-deploy studentbase`. A compromised repo can't touch
  another app.
- **The hub key** is a permanent age key, created once, its private half stored here encrypted
  to you and delivered to every box by sops-nix. It is not tied to one server: rebuilds,
  new servers and OS upgrades keep it. Its public half is `hosts/hub/keys/hub.age.pub` in
  this (public) repo; a new app copies it once into its `.sops.yaml` beside your key, and
  never again.
- **Secrets never touch CI in plaintext**, and no CI holds a decryption key. `SOPS_AGE_KEY` and
  `HUB_SSH_KEY` are deleted everywhere. You still read and edit every secret with `sops`.
- **Image pulls** use one read-only packages token on the box (a sops secret), so a rebuilt
  box can redeploy everything by itself.

**Generated, not checked.** The door used to take each app's `compose.yml` and
allowlist its way back to safety: compose keys, Traefik labels, rules parsed with
regexes, image labels, nested binds, `COMPOSE_*` in `.env`. Each new compose key or
Traefik feature was another way round it. Now an app sends `hub.yml`, which can only say
safe things (images, environment, state under `./data`, named volumes, healthchecks,
and routes to its own hostnames: docs/new-project.md has the whole list), and the
door writes the compose file and the routes itself:

- every service gets `no-new-privileges` and the app's own network; only a routed
  service joins `edge-<app>`, a network it shares with Traefik alone, under the alias
  `<app>--<service>`. Names can't contain `--`, so no app can take another's alias or
  router names. (It was one `edge` for every app until 2026-11-28: there, an app's
  service named `postgres` answered another app's lookups of its own `postgres`);
- images from ghcr.io, which the box holds a token for, only from the app's own
  repositories (apps.nix `images`), and every image with a tag or digest;
- bind mounts only under `./data`, never nested (counting the running release's) or
  through a symlink: the one check that stays, because it's about the disk, not the file;
- no ports, capabilities, devices, host namespaces, labels, builds, `env_file`,
  `include` or `extends`: there's no way to say them;
- every `$` is escaped, so compose interpolates nothing, and the secrets are
  `secrets.env`, which compose never reads for its own settings (`.env` it would);
- routes are a file per app in Traefik's file provider directory
  (`/var/lib/traefik-dynamic/app-<app>.yml`): `Host()` on the app's own hostnames,
  `PathPrefix` from a plain path, TLS, `websecure`, the app's own service. Traefik's
  Docker provider only sees the platform's stacks (`constraints` in `traefik.yml`), so a
  label, in compose or baked into an image, routes nothing.

Tests in `hosts/hub/door/` run every real app's `hub.yml` through the real
`docker compose config` and cover each refusal; they run in the Nix build.

It fails closed, and the running release keeps serving.

### Who can become root

| Path | Today | New box |
|---|---|---|
| CI's key → `deploy` → Docker | yes, and any repo can hit any app | **no**: GitHub-verified repo, one command, one app, policy-checked |
| Your SSH key → `root` | yes | yes, deliberately, and the only key |
| Merge to hub `main` → comin applies it | — | comin deploys only commits signed by your key or GitHub's (so: write access through GitHub); `main` can't be force-pushed or deleted, takes only signed commits, and comin refuses anything but a fast-forward |
| Container escape via kernel bug | `no-new-privileges` | same, plus weekly kernel patches |

### Deleting the box

`make apply` creates the server on the **same Primary IPs** (DNS never changes), and
nixos-anywhere installs it with the host SSH key stored here (encrypted to you), so sops-nix
can decrypt the hub key and platform secrets on first boot. Then, in order:

1. Platform stacks start.
2. `hub-restore` runs if `/srv/.restored` doesn't exist: for each app in `apps.nix`, the
   newest snapshot holding its data (not just the newest snapshot: the old box backed
   each directory up on its own), restoring `/srv/<app>/data` **and** `.release`. It
   refuses to restore over data that's already there.
3. `hub-redeploy` (once, `/srv/.redeployed`) deploys every kept release through the door,
   policy check included. Backups don't run until the box is restored, so an empty fresh
   box never becomes the newest snapshot.

- **Planned** (stop apps → backup → delete): no data loss.
- **Unplanned**: everything since the last backup, i.e. up to an hour.
- **Not backed up, on purpose**: Traefik's `acme` volume (reissued in minutes), StudentBase's
  Redis (a cache), life's `audio` volume (podcasts that expire in 30 days), logs.
- **Precondition**: your age key survives. It decrypts everything here, including the host
  key, the hub key and `RESTIC_PASSWORD`, and every app's secrets.

## Decided, and what was rejected

| Choice | Over | Because |
|---|---|---|
| NixOS | bootc + quadlets | `/etc` is merged rather than declared, so drift returns; Podman not Docker; open Hetzner install bug; no eval-time checking |
| NixOS | Ubuntu + doco-cd | fixes deploys but leaves the host imperative. **The fallback** if NixOS goes badly |
| A door into the box's own Nix | Dokku, Coolify, Dokploy, CapRover | not NixOS-native; app state lives in their database, not git; no per-app scoped credentials; Dokku can't deploy compose files |
| No registration UI | a web UI that mints tokens | a stateful control plane, and the most valuable target on the box, to save a minute a few times a year |
| Push through a locked door | comin pulling apps too | apps would have to live in hub (public, or hub goes private) or the box would need keys to private repos |
| opkssh (GitHub OIDC) | per-app SSH keys | nothing to mint, copy, rotate or leak |
| Box decrypts with a permanent hub key | GitHub secrets | GitHub secrets can't be read back |
| Box decrypts with a permanent hub key | you push secrets from the laptop | a manual step on every secret change |
| compose under systemd | compose2nix / quadlet-nix / Arion | regenerate on every change, apps lose compose as their source of truth, lose migrate-while-serving; Arion's last release is Dec 2024 |
| comin for hub | deploy-rs / Colmena | push tools need SSH into the box for host changes too |
| sops-nix | agenix | secrets are already sops dotenv files |
| rootful Docker, root only | rootless Docker | rootless loses client IPs through its port forwarding (access logs, anything that rate-limits by IP), needs tweaks for :80/:443 |
| rootful Docker | `userns-remap` | shifts container uids on the host, breaking ownership of existing `/srv` data |

## Risks

- **Nix governance.** The Nixpkgs core team (one governance group, not the project)
  disbanded on 2026-08-07, after the 2024 crisis that produced the Lix fork. The project is
  busy: 2,676 PRs merged in the week to 2026-11-27, 26.11 branched off. The hedge is the
  design: apps are plain images, so the exit is cheap.
- **Releases are mandatory twice a year.** Each is supported ~7 months (26.05 until
  2026-12-31) and removes options (26.05 removed 355). Read the release notes; expect fixes.
- **Slow iteration** (the build runs x86 under emulation). `make test-door` (~2s),
  `make check` (evaluate only, ~3s) and `make show UNIT=…`/`ETC=…` (read a generated file
  back, no build) cover most edits; `make build` (~20s once deps are cached) before
  pushing.
- **AI writes Nix less reliably than shell.** Mitigated by looking options up in the pinned
  nixpkgs itself (`bin/nix eval` of `options.<path>`: type, default, description, which
  module declares it), evaluating and building locally with `bin/nix`, and a full build in CI
  before anything merges.
- **opkssh's GitHub Actions support** is confirmed in the official repo (Phase 2), but three
  details aren't documented (see that item). The fallback is per-app SSH keys bound by
  forced command.
- **`hub-deploy` is our own security-critical code.** Its pieces are established (forced
  commands as Dokku and gitolite use them, a one-command sudo rule, rules that mirror the
  Kubernetes Pod Security Standards), but the combination isn't a product. Keep it small;
  rehearsal tests every refusal.
- **Evaluating on an 8 GB box shared with StudentBase.** If it bites, CI builds and pushes to a
  binary cache and comin runs in its no-local-eval mode.
- **uid collisions.** Container-owned data keeps its numeric owner (FreshRSS: 33, Postgres:
  999). NixOS allocates system users downward from 999, so a host service account could end
  up owning StudentBase's database files. Check in rehearsal; pin uids if needed.
- **SSH stays open to the internet**, because CI has to reach it. Keys and GitHub identities
  only, fail2ban, and every CI login is a forced command.

## Facts checked

- 2026-11-27, old box: `deploy` is uid 1000, gid 1000 (`docker` is 983). Ubuntu 26.04,
  Compose 5.4.0. `/srv` is 1000:1000; `/srv/freshrss/data` contents are 33:33;
  `/srv/studentbase/data/postgres` is 999:0.
- StudentBase and life are private repos (their images are private too); woodshed and hub
  are public.
- 2026-11-27, the NixOS build: Docker 29.9.3, Compose 5.6.1 (newer than the old box's 5.4.0),
  buildx 0.31.1.
- age keys. `age1ewmzg…` is the main key (hub and StudentBase). On this Mac it lives at
  `~/Library/Application Support/sops/age/keys.txt`, sops' macOS default, not the
  `~/.config/sops/age/keys.txt` the README and DR doc say. `age1l8nfu…` is CI's
  (`SOPS_AGE_KEY`, `projects/*` and StudentBase). `age1verzaz…` is chezmoi's (dotfiles).
- 2026-11-27, old box `/srv` (after the retirements above): `freshrss`, `life`, `platform`,
  `studentbase`, `woodshed`.

## Open decisions

- **SQLite backups can tear** (pre-existing, both boxes). restic copies `life.db` and its
  `-wal` one after the other while the app writes, so a snapshot can hold the two from
  different moments. The restored copies on 2026-11-28 passed `integrity_check`, but
  that's luck, not design. Likely fix, like Postgres's `pg_dumpall`: `sqlite3 .backup`
  of each app database into the snapshot first.
- **Rebooting for kernel updates.** Resolved 2026-11-28: `reboot-for-kernel.timer`
  reboots at 05:00 HKT (21:00 UTC) when the booted kernel differs from the current
  generation's, and skips while an hourly backup is running. Apps come back by
  themselves.
- **Your own key in the Secure Enclave** (optional, Phase 0). `age-plugin-se` keeps your
  age key in the Mac's security chip behind Touch ID; the current key stays as the
  break-glass copy in Apple Passwords and leaves the disk. Check sops loads age plugins
  first (`sopsy` wraps it if not).

## Phases

### Phase 0: Prep (only SSH keys on the old box change)

- [x] Nix runs in a container, so nothing is installed on the Mac: `bin/nix <args>` (Docker,
      `nixos/nix`, x86_64 like the box, store cached in the `hub-nix` volume). It can build
      the whole system, not just evaluate it.
- [ ] Install the Renovate app on hub; add `.github/renovate.json5` (nix manager on, weekly
      lock maintenance, **no automerge** until after cutover).
- [x] CI's key restored to `~/.ssh/hub_ci` (0600), checked against `ops/provision.sh`; box
      host key added to `~/.ssh/known_hosts` from the pin in `deploy.yml`.
- [x] Personal key `~/.ssh/id_ed25519` created (passphrase in the macOS Keychain), private key
      and passphrase saved to the password manager; its public half is
      `hosts/hub/keys/admin.pub`.
- [x] Old box: that key added to `root` and `deploy` (using CI's key once, `root` via a
      throwaway container), login verified with it alone; `~/.ssh/hub_ci` deleted.
- [x] The previous personal key (`wali@omarchy`, RSA, from the retired Arch machine) removed
      from `root` and `deploy` on 2026-11-27. It was never registered on GitHub. The old box
      now trusts only the new key, plus CI's key on `deploy`.
- [x] `terraform/terraform.tfvars` (gitignored, never committed) held stale credentials that
      outranked the ones `sops exec-env` supplies, breaking Terraform's DigitalOcean calls.
      Deleted 2026-11-27. `make plan` on this Mac still needs the old `hub-admin` public key
      pinned first (Phase 3): `~/.ssh/id_rsa.pub` only existed on the omarchy machine.
- [x] Restore the age key from the password manager and prove it works (2026-11-27). With only
      the restored copy visible to sops, it decrypted all four encrypted files, and the
      restic password from it listed the 82 snapshots in Spaces (newest that morning).
      The password manager holds three age keys; only `age1ewmzg…` is the hub one (see
      *Facts checked*).
- [x] Retired two projects. ynab-mcp was already removed upstream on 2026-11-02 (PR #1) and
      retired with `retire.yml`; its archive in `/srv/.retired` was deleted 2026-11-27.
      `/srv/assistant` (1.8 GB, nothing running) was deleted outright on 2026-11-27, not
      archived; its last snapshot (`07bd050f`, that morning) does **not** age out: restic's
      `--keep-daily 7` keeps the last 7 days *that have snapshots*, so a project that stops
      being backed up keeps its last ones for good. `restic forget --tag assistant` (and
      `ynab-mcp`) removes them, once you're sure. README and `docs/new-project.md` no longer mention it.

### Phase 1: The OS (nothing on the box changes)

- [x] `flake.nix` on the newest stable channel (`nixos-26.05` for now; `nixos-26.11` once it's
      published) with disko. sops-nix and comin join in Phase 2, with their config.
- [x] `hosts/hub/configuration.nix`, parity with `cloud-init.yml` + `ops/`: sshd (keys only),
      fail2ban, journald caps, Docker daemon settings, `edge` + `socket-proxy` networks,
      backup and cleanup timers, nix GC. `root` has only your key. No user but root is in
      `docker`. Checked by reading back the generated files (jail.local, journald.conf,
      daemon.json, sshd settings, timers, firewall), and the whole system builds with
      `bin/nix build` (2026-11-27, 2m42s cold).
- [ ] `system.stateVersion` = the release the box is first installed with (set to 26.05; if
      the install happens on 26.11, change it before installing). Never change it after.
- [x] CI: `.github/workflows/nixos.yml` builds the whole system on every PR. First run passed
      on 2026-11-27 (`cc3eb8d`), building the identical derivation as the local build.

### Phase 2: Platform, door, secrets (nothing on the box changes)

- [x] Pre-generate the new box's host key and the hub key; commit both encrypted to you; add
      the hub key's recipient to `.sops.yaml` here and in every app repo with secrets;
      `sops updatekeys`. (Harmless to the old flow: CI's key still decrypts.) Done
      2026-11-28:
      - Host key: `hosts/hub/ssh_host_ed25519_key.enc` (binary, **you only**; nixos-anywhere
        installs it), public half `hosts/hub/keys/ssh_host_ed25519_key.pub`, as age
        `age1awx5x…`.
      - Hub key: `hub_age_key` in `hosts/hub/secrets.enc.yaml`, encrypted to you + the box's
        host key (its own `.sops.yaml` rule; platform secrets join it). Public half
        `age1s7dnd…` in `hosts/hub/keys/hub.age.pub`.
      - Recipient added to hub's `^projects/` rule, StudentBase's `.sops.yaml`, and a new
        `.sops.yaml` in life (it had none; recipients were only in the file). woodshed has
        no secrets.
      - Checked: values unchanged after `updatekeys`; the host key, converted with
        `ssh-to-age` as sops-nix does, decrypts the hub key and nothing laptop-only; the hub
        key decrypts StudentBase's and life's secrets. Plaintext copies deleted.
- [x] ~~Serve the hub key's public half at `/.well-known/age-recipient`.~~ Dropped 2026-11-28:
      Traefik can't serve a file, so it would need a container of its own to say what the
      public repo already says.
- [x] Platform stacks as systemd units; their secrets via sops-nix (replaces `make sync`/`up`).
      Done 2026-11-28, builds; first real run is rehearsal.
      - `hosts/hub/stacks.nix`: a `stack-<name>` unit per `stacks/<name>/compose.yml`
        (traefik, dozzle), run straight from a store copy that leaves out ciphertext and
        templates. A change reloads (`up -d` recreates only what changed); removing a
        stack runs `down`. `wants` Docker rather than `requires` it, so a Docker restart
        doesn't take the stack down.
      - sops-nix decrypts the box's own secrets into `/run/secrets` (ramfs):
        `hub_age_key`, `traefik_admin_users` (restarts Traefik when it changes),
        `backup_env`. `.sops.yaml` sends `stacks/**` secrets to the box as well as you;
        terraform's and the host key's stay yours alone.
      - The compose files and `run.sh` are shared with the old box unchanged in
        behaviour: the secret paths are `${ADMIN_USERS_FILE:-./admin-users}` and
        `${BACKUP_ENV_FILE:-./.env}`, and only the NixOS units set them.
      - sshd has only the ed25519 host key (no unpinned RSA one); CI rebuilds on any
        change under `stacks/`.
- [x] Verify opkssh's GitHub Actions support against its official repo, and whether nixpkgs
      packages it (2026-11-28). Supported and listed as tested (`docs/github-actions.md`):
      `opkssh login github` with `id-token: write`, no browser. Server: provider line
      `https://token.actions.githubusercontent.com github oidc`, and an `auth_id` line per app
      matching the token's `sub` (e.g. `repo:OWNER/REPO:ref:refs/heads/main`, Go globs).
      nixpkgs 26.05 has **0.14.0**; upstream is 0.20.0, so package it ourselves (or overlay
      the version) rather than run something six releases behind. Not documented, so prove
      in rehearsal: (a) an `environment:production` `sub` matches exactly, (b) the `github`
      client-id column vs. the token's `aud`, (c) sshd's `ForceCommand` in a `Match User`
      block still applies to opkssh logins (it should: sshd applies it whatever the auth
      method).
- [x] The door, 2026-11-28 (`hosts/hub/door/`, `hosts/hub/apps.nix`); builds, first real
      run is rehearsal. opkssh 0.20.0 packaged (eight client-side agent tests skipped: the
      sandbox's temp path is too long for a unix socket). Every account's uid is pinned and
      an assertion keeps 33 and 999 free. Left: retiring. Needs in
      the apps (done 2026-11-28): a `production` environment in StudentBase, life, woodshed
      and hub, deployable from `main` only (StudentBase's empty 2020 `Production` was
      deleted first: names ignore case); `environment: production` on `deploy.yml`'s job;
      StudentBase's routers renamed `sb-*` → `studentbase-*`.
- [x] GHCR read token (2026-11-28): `ghcr_token` in `hosts/hub/secrets.enc.yaml`, a
      **classic** token with only `read:packages` (GHCR doesn't take fine-grained ones; no
      API can mint either, so it's made by hand), no expiry. Checked: those are its only
      scopes, and it lists tags of the private life and StudentBase images. The
      `ghcr-auth` unit writes `/var/lib/hub-deploy/docker/config.json` from it at boot.
- [ ] ~~The door: the app registry (name → repo), a login per app bound to its repo by opkssh,
      `hub-deploy` and its sudo rules, sshd restrictions, the policy check, per-app locks,
      `.release` kept per app. GHCR read token as a sops secret.~~ Split as above.
- [x] Retiring through the door (2026-11-28): `ssh root@<box> hub-deploy --retire <app>`,
      for an app already removed from `apps.nix` (its login is gone with it, so this is
      yours to run, not CI's). Same rules as `retire.yml`: `down` (volumes kept), the
      decrypted `.env` removed, archived to `/srv/.retired/<app>-<timestamp>`.
- [x] `hub-restore` and `hub-redeploy` units for a fresh box (2026-11-28), as in *Deleting
      the box*. Tested: picking snapshots across both backup layouts; retire's refusals.
- [x] Backups hourly (`run.sh backup`), retention daily (`run.sh prune`, now with
      `--keep-hourly 24` and grouped by tags, so adding an app doesn't fork the group).
      One snapshot of every `data`, `.release` and the pg dumps. `run.sh` with no argument
      still does both, nightly, for the old box; a `make sync` there would also give it
      the single-snapshot layout (harmless).
- [x] comin (2026-11-28, `hosts/hub/comin.nix`): polls `main` every 60s and switches;
      `testing-hub` (on top of `main`) is applied with `test`. Deploys a commit only if it
      is signed by your SSH key (`keys/admin.pub`) or GitHub's web-flow key (decided:
      PRs merged in the UI, and Renovate automerge later, deploy by themselves; the cost
      is that GitHub write access is enough). Refuses non-fast-forwards (no rolling back
      to an old signed commit). jj signs hub commits with `~/.ssh/id_ed25519` (repo
      config, `signing.backend = "ssh"`).
- [x] Branch protection on `main` (2026-11-28): no force pushes, no deletion, signed
      commits only, admins included; no PR requirement, so direct pushes still work if
      signed. `~/.ssh/id_ed25519` is registered on GitHub as a signing key.
- [x] New deploy workflow, prepared, not switched on (2026-11-28):
      `.github/workflows/deploy-next.yml`. Build → push → opkssh 0.20.0 (release binary,
      checksum pinned) → `tar compose.yml secrets.enc.env | ssh <app>@ssh.waqasali.dev`
      (host key pinned) → wait until `/health` reports this commit. No SSH key, no age
      key, no GHCR login on the box. It prints the token's `sub` claim (never the token)
      for checking the door's match. At cutover it replaces `deploy.yml` (callers keep
      `deploy.yml@main`; they add `id-token: write` and drop the SSH and age-key secrets);
      StudentBase's `pre-deploy-service` input goes (it's `preDeploy` in `apps.nix`).
      Checked: actionlint clean; a bundle built as the workflow builds it passes
      `hub-deploy`'s reader and raw check. (Built on macOS, `tar` adds `._*` entries,
      which the door refuses: `COPYFILE_DISABLE=1`.)
- [x] `/health` reports the commit as `{"ok": true, "sha": ...}` in StudentBase, life and
      woodshed (new there, ahead of auth), from a `GIT_SHA` build arg baked in last in
      each Dockerfile; both deploy workflows pass it. woodshed's deploy now checks
      `/health` rather than `/`. Checked: life and woodshed images built and queried;
      StudentBase type-checks.

### Phase 3: New box (old box untouched)

- [x] Terraform (2026-11-28, `terraform/hub-next.tf`): Primary IPs `hub-v4` (2.31.71.76) and
      `hub-v6` (2a01:4f8:c015:1d73::/64, the box takes ::1), no auto-delete, delete
      protection on; server `hub-next` (cx33, fsn1, the `hub` firewall), renamed `hub` in
      Phase 6. Terraform names say nothing about the OS on the box, on purpose. Stayed in
      Falkenstein: Singapore is ~4x the price for the same size, and the MCP traffic comes
      from Anthropic's servers, not Hong Kong.
- [x] The old `hub-admin` public key pinned (`terraform/keys/hub-admin-omarchy.pub`, read
      back from state; it's rendered into the old server's `user_data`, so anything else
      means "replace the server"). `make plan` works on this Mac again. The local
      `.terraform` cache pointed at the abandoned K3s state; re-initialised with
      `-reconfigure` (never `-migrate-state`).
- [x] `ssh.waqasali.dev` → the Primary IPs: where `deploy-next.yml` reaches the box. It
      replaces "point `HUB_SSH_HOST` at a hostname": the old deploys keep their secret
      until cutover, and the new workflow doesn't use it.
- [x] While there: the StudentBase CAA record (`letsencrypt.org`), committed in `2cf576e`
      but never applied (DigitalOcean wants the issuer with a trailing dot). Every
      certificate on the domain was already Let's Encrypt.
- [x] Installed 2026-11-28 with `bin/install-box`, on the 26.11 channel (it's branched, the
      release is days away, and rehearsal outlasts that; 26.05 ends 2026-12-31).
      `stateVersion = "26.11"`. First boot: host key is the pinned one, all four secrets
      decrypted, platform stacks up, no backup timer. Two bugs found:
      - `hub-deploy` had no `#!` line (`substitute` to `/dev/stdout` truncated it), so
        `hub-restore` failed with "Exec format error", and the door would have too. Fixed;
        the build now runs the command itself and fails if it doesn't.
      - comin refused every jj commit as unsigned: its go-git (v5.11) drops jj's
        `change-id` header when rebuilding the signed bytes. Reproduced with that go-git;
        fixed with `git.write-change-id-header = false` in hub's jj config (commits
        from 208f72d onwards; earlier ones don't matter, comin only checks the head).

### Phase 4: Rehearse

All on 2026-11-28 unless noted. The apps were deployed by running `hub-deploy` as root
with bundles built as `deploy-next.yml` builds them, pinned to the images the old box
serves; the CI path (opkssh, sudo, forced command) is its own item below.

- [x] Fresh boot restores the latest snapshot by itself; platform stacks start. Each app
      from its own newest snapshot; owners kept (999:0 Postgres, 0:33/33:33 FreshRSS).
      Postgres did ordinary crash recovery on the live-copied data directory; all 22
      tables there, counts matching the old box up to that morning's snapshot. SQLite
      copies pass `integrity_check` (see *Open decisions*: they can still tear).
- [x] Deploy each app through the door: FreshRSS, woodshed, life (rehearsal secrets
      without `NTFY_TOPIC`, so its scheduler's pushes are skipped: its data is frozen at
      the restore, and the phone and Kindle still talk to the old box), StudentBase
      (`migrate` ran: no pending migrations). `platform_acme` copied from the old box
      first; Traefik then requested nothing.
- [x] `curl --resolve <host>:443:2.31.71.76` for every hostname: StudentBase apex, www and
      api (`/health` → `692050b`), life (`28246cd`), woodshed (`ab33857`), FreshRSS (302
      to login), Dozzle (401: admin-auth from sops-nix), oalevelnotes apex and www (301 to
      studentbase.app, path kept). All Let's Encrypt.
- [x] `getent passwd 33 999` shows no account.
- [x] Refused, live: `privileged: true`, a `/` bind mount, the `socket-proxy` network,
      `ports:`, a route for `studentbase.app`. Each with its reason; woodshed kept
      serving the same container and its `compose.yml` was put back.
- [ ] Refused: life's identity deploying as `studentbase` (needs the CI path).
- [x] The CI path: a real `deploy.yml` run. Woodshed (`8d0d4c7`) and life (`4b321ae`)
      deployed through it: the printed `sub` matched the door, opkssh logged in,
      `ForceCommand` and the sudo rule held, and `/health` reported the commit.
      StudentBase's rerun (`dd0e0dd`) was still running, not watched to completion.
- [x] A failing migration (`migrate` made to exit 1) leaves the old release serving: the
      deploy failed with its exit code, the web container kept its ID and start time,
      `compose.yml` was restored, no leftovers.
- [ ] ~~Delete the new box and rebuild it from nothing~~ moved to just after cutover
      (Phase 5, step 7): the box doesn't back up until then (`backups = false` in
      `configuration.nix`), so there's nothing of its own to rebuild from. Its first
      boot restored the old box's data, which tests the restore half.
- [ ] Found in rehearsal, for before cutover: `hub-restore` restores Postgres from its
      live-copied data directory, not from the `pg_dumpall` the backup takes for exactly
      this reason. It recovered cleanly here, but the dump is the safer source.

### Phase 5: Cut over (about 15 minutes, at a quiet hour; tell StudentBase users)

1. Old box: `docker compose stop` in every `/srv/<app>`; take a final `pg_dumpall`.
2. New box: stop the apps; `rsync -aHAX --numeric-ids` each `/srv/<app>/data` from the old
   box; start them.
3. Terraform: wildcard, StudentBase and oalevelnotes records → the Primary IPs. TTL is 300s.
4. Merge the new `deploy.yml`; delete `HUB_SSH_KEY` and `SOPS_AGE_KEY` from every repo.
5. Check every hostname; deploy each app once through CI.
6. Backups move: old box `systemctl disable --now backup.timer`; new box `backups = true`
   (pushed, signed; comin applies it), then run `backup` once by hand and check the
   snapshot. Power off the old box. **Don't delete it.**
7. The test that matters: delete the new box and rebuild it from nothing
   (`make apply`, `bin/install-box`); every app comes back with no clicks. A planned
   delete, so stop the apps and back up first. The old box is still there, powered off.

Rollback: power the old box on, revert DNS and `deploy.yml`, rsync back anything written
since, and turn backups back the other way.

### Phase 6: Retire (1–2 weeks later)

- [x] Remove the old server and `hcloud_ssh_key.hub-admin` from Terraform. Done at
      cutover: the only server is `hub`, and the key is `admin_ed25519`
      (`terraform/server.tf`); no `prevent_destroy` remains.
- [x] Delete `cloud-init.yml`, `ops/`, `retire.yml`, the `sync`/`up`/`platform`/
      `provision`/`prune`/`secrets-ci-init` make targets, and CI's age recipient from
      every `.sops.yaml` (done 2026-11-28).
- [x] Delete `~/hub-ci-keys` (if present) and the old CI key from the password manager
      (done 2026-11-28).
- [ ] Renovate: automerge weekly `flake.lock` updates once CI's build passes.
- [x] Rewrite `README.md`, `docs/disaster-recovery.md` and `docs/new-project.md` for the
      new world (2026-11-28).
- [ ] The door takes `hub.yml` and writes compose and routes itself (2026-11-28; see
      *The deploy door*). Rollout, in order: commit each app's `hub.yml` (its
      `hosts/hub/door/testdata/<app>.yml`) and drop any `compose-path:` from its
      deploy workflow; merge hub; then deploy every app once, straight away. Until an
      app's first deploy through the new door it has **no route** (Traefik's Docker
      provider no longer reads app labels), and its kept `.release` is still a
      `compose.yml` that a fresh-box redeploy skips.

### Every six months

- [ ] NixOS release upgrade (May, November): a reviewed PR, release notes read.
- [ ] Rebuild drill: build a fresh box blue/green, move to it, delete the old one.
