# Disaster recovery

Everything here is rebuildable from the repo and two backups *except one thing*: your
age key. It decrypts the host key, the hub key and `RESTIC_PASSWORD`, so if it's gone,
every backup in Spaces is unreadable forever. Keep it somewhere durable, separate from
this laptop.

## What to keep in your password manager

**Your age key**, at sops' macOS default:

```
~/Library/Application Support/sops/age/keys.txt
```

(On Linux, `~/.config/sops/age/keys.txt`.) It decrypts every `*.enc*` file here:

| File | Contents |
|---|---|
| `terraform/secrets.enc.env` | Hetzner + DigitalOcean tokens, Spaces keys (also the state backend's) |
| `hosts/hub/ssh_host_ed25519_key.enc` | the box's SSH host key — installed at rebuild, and what sops-nix decrypts with |
| `hosts/hub/secrets.enc.yaml` | the permanent hub key, the GHCR read token |
| `stacks/backup/secrets.enc.env` | `RESTIC_PASSWORD`, which encrypts every backup |
| `stacks/traefik/admin-users.enc` | admin basic-auth users |
| `projects/*/secrets.enc.env` | each project's own secrets |

**Your admin SSH key**, `~/.ssh/id_ed25519` (public half: `hosts/hub/keys/admin.pub`),
and its passphrase. It is the only key that logs in as root on the box, and it signs the
commits comin deploys. Losing it locks you out of the running box (recoverable through
Hetzner's console) and stops host changes from deploying (recoverable by adding a new key
to `hosts/hub/keys/admin.pub` and the repo's signing setup).

Nothing else. The box's host key and the hub key live encrypted in git; `RESTIC_PASSWORD`
is inside the backup secret, which the age key opens. CI holds no key at all — it proves
its identity with GitHub's OIDC token.

## Verify the backup restores

A pasted key that was never tested is not a backup. Against the restored file, not the
one already in place:

```sh
SOPS_AGE_KEY_FILE=/path/to/restored/keys.txt sops -d terraform/secrets.enc.env
```

## Lost the laptop, box still running

```sh
git clone https://github.com/WaqasAliAbbasi/hub.git && cd hub
mkdir -p "$HOME/Library/Application Support/sops/age" ~/.ssh
install -m 600 <restored-age-key>   "$HOME/Library/Application Support/sops/age/keys.txt"
install -m 600 <restored-admin-key> ~/.ssh/id_ed25519
make ssh                     # confirms the key logs in as root
```

Install `terraform`, `sops`, `age`, `docker`, `rsync`. Nothing on the box changed, so
there's nothing to redeploy. `make apply` and `make ip` work again once the age key is
in place, because they decrypt `terraform/secrets.enc.env`.

## Lost the box

The Primary IPs survive the server, and DNS and the pinned host key point at them, so a
rebuild keeps every address and needs no secret or DNS change:

```sh
make apply                   # recreate the server on the same Primary IPs
bin/install-box <ip>         # ERASES it and installs NixOS; <ip> must be what ssh.waqasali.dev resolves to
```

The installer asks before trusting the bootstrap and kexec SSH host keys. Verify each
fingerprint through Hetzner's web console before accepting it. The kexec installer has
a root autologin; this prints its current fingerprint:

```sh
ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub
```

Do not accept an unverified fingerprint: the permanent private host key is sent only
after these checks and can decrypt the hub and application secrets.

Then first boot does the rest, in order, with no clicks:

1. Platform stacks (Traefik, Dozzle) start.
2. `hub-restore` runs if `/srv/.restored` doesn't exist: for each app in `apps.nix`, it
   restores `/srv/<app>/data` and `.release` from the newest snapshot that holds them,
   puts each SQLite database's consistent copy in place, and rebuilds each Postgres from the `pg_dumpall` in that snapshot (keeping the copied
   data directory if the dump won't load). It refuses to restore over data already there.
3. `hub-redeploy` runs (once, `/srv/.redeployed`): every kept release is deployed through
   the door, policy check included.

Backups don't run until `/srv/.restored` exists, so an empty fresh box never becomes the
newest snapshot.

Watch it:

```sh
ssh root@ssh.waqasali.dev 'systemctl status hub-restore hub-redeploy; journalctl -u hub-restore -u hub-redeploy -n 50'
curl -sS https://woodshed.waqasali.dev/health
```

- **Planned** (stop apps → back up → rebuild): no data loss.
- **Unplanned**: everything since the last hourly backup, up to an hour.
- **Not backed up, on purpose**: Traefik's `acme` volume (reissued in minutes),
  StudentBase's Redis (a cache), life's `audio` volume (podcasts that expire), logs.

## Restoring by hand

If the automatic restore failed part-way, or you want one snapshot, run it on the box.
The backup credentials are already decrypted in `/run/secrets`:

```sh
ssh root@ssh.waqasali.dev
set -a; . /run/secrets/backup_env; set +a; export HOME=/root

restic snapshots                                  # find the snapshot
restic restore latest --target / --dry-run -vv    # paths are absolute: /srv/<app>/data
restic restore latest --target /                  # or a specific snapshot id
```

Restored as root, so `/srv/<app>/data` keeps its numeric owner (uid 1000 for app data,
33 for FreshRSS, 999 for Postgres). A hand restore takes databases as restic copied
them, live, which can be torn. The consistent copies are in the same snapshot, and
`hub-restore` uses them for you: each SQLite database at the same path under
`/srv/platform/backup/sqlite/` (so `life/data/life.db`; put it in place and delete the
live `-wal` and `-shm`), and each Postgres as a dump at
`/srv/platform/backup/pg-dumps/<app>-postgres-1/dump.sql`. Then redeploy through the door, or remove the markers and let the units retry:

```sh
rm -f /srv/.restored /srv/.redeployed
systemctl start hub-restore.service
systemctl start hub-redeploy.service
```

`hub-restore` still refuses to write over data that's already there.

## Lost both

Same as above, **provided the age key survived somewhere**. If it didn't, the Hetzner and
DigitalOcean accounts need their own credential resets, and every backup in Spaces is
unreadable forever — which is the whole reason the age key is tier one.
