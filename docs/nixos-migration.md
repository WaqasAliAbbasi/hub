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
| Apps: `compose.yml`, `secrets.enc.env` | **each app's own repo** | the app's CI, through the deploy door |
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
ssh <app>@hub ── stdin: compose.yml ─────► the login for that repo can run one thing:
                 (tag filled in)            `sudo hub-deploy <its app>`. No shell, no
                 + secrets.enc.env          forwarding, not in `docker`. hub-deploy, as root:
                   (still encrypted)         1. takes a per-app lock
                                             2. runs the policy check
                                             3. decrypts secrets with the hub key
                                             4. pull → migrate (old release serving) → up -d
                                             5. keeps the release in /srv/<app>/.release
◄──────────────── log + exit code ─────────
wait for /health to report the new SHA
```

- **No deploy keys.** CI proves which repo (and which environment) it is with GitHub's OIDC
  token, via opkssh. Registering an app is one line in hub, e.g.
  `studentbase = "WaqasAliAbbasi/StudentBase";`, which creates its login, binds it to that
  repo, and limits it to `hub-deploy studentbase`. A compromised repo can't touch another app.
- **The hub key** is a permanent age key, created once, its private half stored here encrypted
  to you and delivered to every box by sops-nix. It is not tied to one server: rebuilds,
  new servers and OS upgrades keep it. The box publishes its public half at
  `https://hub.waqasali.dev/.well-known/age-recipient`; a new app copies it once into its
  `.sops.yaml` beside your key, and never again.
- **Secrets never touch CI in plaintext**, and no CI holds a decryption key. `SOPS_AGE_KEY` and
  `HUB_SSH_KEY` are deleted everywhere. You still read and edit every secret with `sops`.
- **Image pulls** use one read-only packages token on the box (a sops secret), so a rebuilt
  box can redeploy everything by itself.

**Policy check**, run on every deploy before anything starts. It refuses:
- `privileged`; host `network`, `pid`, `ipc` or `userns`; `cap_add`; `devices`
- `security_opt` that disables seccomp or AppArmor
- the Docker socket, and the `socket-proxy` network
- any bind mount outside the app's own `./data`, other than `.env`
- published `ports` (everything goes through Traefik)
- `build:` (images only)

It fails closed, and the running release keeps serving.

### Who can become root

| Path | Today | New box |
|---|---|---|
| CI's key → `deploy` → Docker | yes, and any repo can hit any app | **no**: GitHub-verified repo, one command, one app, policy-checked |
| Your SSH key → `root` | yes | yes, deliberately, and the only key |
| Merge to hub `main` → comin applies it | — | branch protection; signed commits verified by comin |
| Container escape via kernel bug | `no-new-privileges` | same, plus weekly kernel patches |

### Deleting the box

`make apply` creates the server on the **same Primary IPs** (DNS never changes), and
nixos-anywhere installs it with the host SSH key stored here (encrypted to you), so sops-nix
can decrypt the hub key and platform secrets on first boot. Then, in order:

1. Platform stacks start.
2. A `restore` unit runs `restic restore latest` if `/srv/.restored` doesn't exist. That
   brings back every `/srv/<app>/data` **and** `/srv/<app>/.release`.
3. A `redeploy` unit reapplies every stored release through the same door logic.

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
- **AI writes Nix less reliably than shell.** Mitigated by looking options up in the pinned
  nixpkgs itself (`bin/nix eval` of `options.<path>`: type, default, description, which
  module declares it), evaluating and building locally with `bin/nix`, and a full build in CI
  before anything merges.
- **opkssh's GitHub Actions support** was read from a mirror of its docs. Verify against the
  official repo in Phase 2; the fallback is per-app SSH keys bound by forced command.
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

- **Signing on `main`** (Phase 2). Only you and Renovate merges change hub now, so signing
  your own commits and trusting GitHub's merge key in comin is likely enough.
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
      archived; its last snapshot (`07bd050f`, that morning) ages out of restic retention
      within ~3 months. README and `docs/new-project.md` no longer mention it.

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
- [x] CI: `.github/workflows/nixos.yml` builds the whole system on every PR. Runs once pushed.

### Phase 2: Platform, door, secrets (nothing on the box changes)

- [ ] Pre-generate the new box's host key and the hub key; commit both encrypted to you; add
      the hub key's recipient to `.sops.yaml` here and in every app repo with secrets;
      `sops updatekeys`. (Harmless to the old flow: CI's key still decrypts.)
- [ ] Serve the hub key's public half at `/.well-known/age-recipient`.
- [ ] Platform stacks as systemd units; their secrets via sops-nix (replaces `make sync`/`up`).
- [ ] Verify opkssh's GitHub Actions support against its official repo, and whether nixpkgs
      packages it.
- [ ] The door: the app registry (name → repo), a login per app bound to its repo by opkssh,
      `hub-deploy` and its sudo rules, sshd restrictions, the policy check, per-app locks,
      `.release` kept per app. GHCR read token as a sops secret.
- [ ] Retiring through the door: `hub-deploy --retire` (stop, delete the decrypted `.env`,
      archive to `/srv/.retired/<app>-<timestamp>`, the same rules as `retire.yml`), which
      replaces `retire.yml` and its use of `HUB_SSH_KEY`.
- [ ] `restore` and `redeploy` units for a fresh box.
- [ ] Backups hourly, including `/srv/*/.release`; `forget --prune` split out to daily.
- [ ] comin; branch protection on `main`; settle signing.
- [ ] New `deploy.yml` (build → push → opkssh → door → wait for SHA), prepared but not
      switched on. App repos grant it `id-token: write` and a `production` environment.
- [ ] `/health` reports the commit SHA in StudentBase, life and woodshed.

### Phase 3: New box (old box untouched)

- [ ] Terraform: `hcloud_primary_ip` v4 + v6 (`auto_delete = false`) and
      `hcloud_server.hub_nixos` (cx33, fsn1, same firewall). Put the IPv6 /64 in the config.
- [ ] Install with nixos-anywhere (`--build-on remote`, host key via `--extra-files`).
- [ ] Pin the old `hub-admin` **public** key in Terraform so the old server still plans clean.
- [ ] Point `HUB_SSH_HOST` at a hostname (e.g. `ssh.waqasali.dev`, already covered by the
      wildcard) so it never needs changing again.

### Phase 4: Rehearse

- [ ] Fresh boot restores the latest snapshot by itself; platform stacks start.
- [ ] Deploy each app through the door; copy `platform_acme` from the old box so
      certificates work before DNS moves.
- [ ] `curl --resolve <host>:443:<new-ip>` for every hostname.
- [ ] `getent passwd 33 999` shows no NixOS account owning container data.
- [ ] Refused: `privileged: true`, a host bind mount, the `socket-proxy` network, `ports:`,
      and life's identity deploying as `studentbase`.
- [ ] A failing migration leaves the old release serving.
- [ ] Delete the new box and rebuild it from nothing; every app comes back with no clicks.
      This is the test that matters.

### Phase 5: Cut over (about 15 minutes, at a quiet hour; tell StudentBase users)

1. Old box: `docker compose stop` in every `/srv/<app>`; take a final `pg_dumpall`.
2. New box: stop the apps; `rsync -aHAX --numeric-ids` each `/srv/<app>/data` from the old
   box; start them.
3. Terraform: wildcard, StudentBase and oalevelnotes records → the Primary IPs. TTL is 300s.
4. Merge the new `deploy.yml`; delete `HUB_SSH_KEY` and `SOPS_AGE_KEY` from every repo.
5. Check every hostname; deploy each app once through CI.
6. Power off the old box. **Don't delete it.**

Rollback: power the old box on, revert DNS and `deploy.yml`, rsync back anything written since.

### Phase 6: Retire (1–2 weeks later)

- [ ] Remove the old server and `hcloud_ssh_key.hub-admin` from Terraform (`prevent_destroy`
      has to be commented out first).
- [ ] Delete `cloud-init.yml`, `ops/`, the `sync`/`up`/`provision` make targets, CI's age
      recipient (then `sops updatekeys`), `~/hub-ci-keys`, and the old CI key from the
      password manager.
- [ ] Renovate: automerge weekly `flake.lock` updates once CI's build passes.
- [ ] Rewrite `README.md` and `docs/disaster-recovery.md` for the new world.

### Every six months

- [ ] NixOS release upgrade (May, November): a reviewed PR, release notes read.
- [ ] Rebuild drill: build a fresh box blue/green, move to it, delete the old one.
