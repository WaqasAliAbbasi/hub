# Adding a new project

An app is its own repo with a `hub.yml` and a deploy workflow, plus **one entry in
hub's `hosts/hub/apps.nix`**. That entry is the whole registration: it creates the app's
login on the box, binds it to the repo's `production` environment, and limits it to
`hub-deploy <app>`. There are no deploy keys and no secrets in CI.

Checklist, in order (the first push deploys, so it comes last):

- [ ] the app's repo exists, with a `production` environment limited to `main` (step 1)
- [ ] its entry in `apps.nix`, and its `hub.yml` in `hosts/hub/door/testdata/`, merged here and applied by comin (step 1)
- [ ] `hub.yml` and the deploy workflow in the app's repo (steps 2, 3)
- [ ] if it has secrets: `secrets.enc.env` containing **`HUB_APP=<app>`**; the door refuses the deploy without it (step 4)
- [ ] push to `main` (step 6)

## 1. Register it in apps.nix

In `hosts/hub/apps.nix`, add the app. This is a hub change: commit it to `main` (signed),
and comin applies it within a minute.

```nix
myproject = {
  repo = "WaqasAliAbbasi/myproject";
  repoId = 123456789;                       # gh api repos/WaqasAliAbbasi/myproject --jq .id
  uid = 2105;                               # pinned; unused; never 33 or 999
  hosts = [ "myproject.waqasali.dev" ];     # every Host() its routers may answer for
  # images = [ "ghcr.io/waqasaliabbasi/myproject" ];  # the default
  # preDeploy = "migrate";                  # optional, see step 5
};
```

- `repoId` matters: GitHub's OIDC `sub` carries the owner and repo **ids**, so a
  re-created repo of the same name can't inherit the login.
- `uid` is the login's uid (group `door`, gid 2100). Pick an unused one; the assertion in
  `configuration.nix` keeps 33 (FreshRSS data) and 999 (Postgres data) free.
- `hosts` is an allowlist. A route in this app's `hub.yml` may only name these
  hostnames, so one app can't claim another's.
- `images` is an allowlist too, for ghcr.io only: the box's GHCR token can read every
  private package, so an app may run only its own. It defaults to
  `ghcr.io/waqasaliabbasi/<app>`; an app with a second package lists both. Images from
  other registries are pulled anonymously and aren't limited. Every image needs a tag
  or a digest.

The app's repo needs a GitHub **environment named `production`**, with a deployment
branch policy that allows only `main`. The reusable workflow runs its job in that
environment, and the token's `sub` proves it.

## 2. hub.yml

An app doesn't send the box a compose file. It sends `hub.yml`, a manifest that can only
say safe things; the door writes the compose file and the Traefik routes from it. At
`hub.yml` in the app's repo:

```yaml
name: myproject

services:
  web:
    image: ghcr.io/waqasaliabbasi/myproject:${IMAGE_TAG}
    environment:
      PORT: 3000
    data:
      /app/data: .            # /srv/myproject/data, backed up
    routes:
      - hosts: [myproject.waqasali.dev]
        port: 3000
    mem_limit: 512m
```

- `name:` must equal the app key in `apps.nix`.
- The image tag is the literal `${IMAGE_TAG}`; the workflow substitutes the git SHA it
  built. A rollback is re-running an old workflow run. Every other `$` in the file is
  literal: the door escapes it, so compose never interpolates.
- `*.waqasali.dev` is a wildcard record already pointing at the box, so Traefik obtains
  the certificate with no DNS change.

### What a service can say

That's the whole list: any other key is refused, and so are YAML anchors and duplicate keys.

| Key | Meaning |
|---|---|
| `image` | required |
| `mem_limit` | required, e.g. `512m`: one box, and no runaway container should OOM its neighbours |
| `pids_limit` | the most processes and threads the service may run; 512 by default, up to 8192 |
| `command`, `entrypoint` | a string or a list of strings |
| `environment` | a mapping. Quote `yes`/`no`/`true`: YAML reads them as booleans |
| `secrets: true` | the service gets the app's decrypted `secrets.enc.env` (step 4) |
| `depends_on` | `{other: started \| healthy \| completed}` |
| `healthcheck` | `test`, `interval`, `timeout`, `retries`, `start_period`, `start_interval` |
| `restart` | `always` (the default), `unless-stopped`, `on-failure` or `"no"` |
| `user`, `working_dir`, `cpus`, `init`, `read_only`, `stop_grace_period`, `stop_signal` | as in compose |
| `data` | `{<path in container>: <dir under ./data>}`; `.` is `./data` itself. Backed up |
| `volumes` | `{<path in container>: <name>}`, the named volume `<app>_<name>`. **Not** backed up |
| `tmpfs` | a list of paths in the container |
| `routes` | a list of `{hosts, port, path?, priority?}` |

A route's `hosts` must be in the app's `apps.nix` `hosts`. `path` is a plain prefix
(`/api`), and `priority` a number (higher wins). Security headers apply to every
route; there is no auth in front of it, so an app handles its own login.

What the door sets, whatever the app says:

- every service is on the app's own network, and only a service with `routes` also
  joins `edge-<app>`, a network only Traefik shares, under the name `<app>--<service>`
  that Traefik routes to: a database without routes is unreachable from Traefik, and
  nothing of the app is reachable from other projects;
- `no-new-privileges` on every service; no published ports, capabilities, devices,
  host namespaces, labels, or builds;
- bind mounts only under `./data`, never nested (counting the running release's
  mounts) and never through a symlink;
- the Traefik routers: `Host()` rules on the app's own hostnames, TLS from Let's Encrypt,
  on `websecure`, to the app's own services. Traefik reads app routes only from these
  files; labels, in compose or baked into an image, route nothing.

The door's tests in `hosts/hub/door/` run every real app's `hub.yml` through the real
`docker compose config`, and each refusal is a test.

For running the app locally, keep a `compose.yml` of your own if it helps; the box never
reads it.

### Networks and isolation

Every app's services share a network of their own, and routed services also sit on
`edge-<app>`, which hub creates for each app in `apps.nix` and attaches Traefik to. No
two apps share a network, so a project can't reach its neighbours' containers or take
over their service names. It still shares the box: the kernel, the Docker daemon, CPU
and memory. So an untrusted workload (an agent with a shell, user-submitted code) still
wants more thought than registering it.

### Writing to ./data

hub-deploy creates a missing `/srv/<app>/data` owned by uid 1000. Restored data keeps
its original numeric owner (Postgres 999, FreshRSS 33). If an image runs as a different
non-root user and can't write to a fresh `./data`, set `user: "1000:1000"` on the
service; the symptom is a permission error looping under `restart: always`.

A `data` directory that doesn't exist yet is created by Docker, as root. If a non-root
image needs to write a subdirectory such as `./data/uploads`, mount `.` and let the app
create the subdirectory itself, or create it once by hand.

## 3. Deploy workflow

In the app's repo, at `.github/workflows/deploy.yml`:

```yaml
name: deploy

on:
  push:
    branches: [main]

# Deploys onto one box: queue, don't cancel, so two merges can't race.
concurrency:
  group: deploy-myproject
  cancel-in-progress: false

jobs:
  deploy:
    uses: WaqasAliAbbasi/hub/.github/workflows/deploy.yml@main
    with:
      project: myproject
      host: myproject.waqasali.dev
    permissions:
      contents: read
      packages: write   # push the image
      id-token: write   # the OIDC token that opens the door
```

No secrets. The workflow builds and pushes the image, logs in with `opkssh` using the
OIDC token, sends `hub.yml` and `secrets.enc.env` (still encrypted) over SSH as its
app login, and the login's forced command does the rest.

### `/health`

For a built app, the workflow waits until `https://<host>/health` returns JSON whose
`sha` is the commit it just built. Bake the SHA in last in the Dockerfile:

```dockerfile
ARG GIT_SHA=dev
ENV GIT_SHA=$GIT_SHA
```

and serve `{"ok": true, "sha": "<GIT_SHA>"}`. For a `build: false` project (an
off-the-shelf image), only the status of `health-path` is checked.

## 4. Secrets (only if the app needs them)

Commit them encrypted beside `hub.yml`. In the app repo, add the **hub key** —
public half at `hosts/hub/keys/hub.age.pub` in this repo — as a second recipient:

```yaml
# .sops.yaml in the app repo
creation_rules:
  - path_regex: \.enc\.env$
    age: >-
      age1ewmzg…,      # you
      age1s7dnd…       # the hub key (hosts/hub/keys/hub.age.pub)
```

Then create or re-key it:

```sh
echo 'HUB_APP=<app>' > secrets.enc.env && sops -e -i secrets.enc.env   # a new file, named first
sops secrets.enc.env        # add the rest; or: sops updatekeys secrets.enc.env
```

It must hold `HUB_APP=<app>` (the app's name in `apps.nix`), encrypted like any other
value; the door refuses a file without it, or one naming another app. Every app's
secrets decrypt with the same hub key, so this is what stops one app's CI from sending
another app's `secrets.enc.env` and having the box decrypt it into its own containers.
sops's MAC covers the value, so it can't be changed without the file failing to decrypt.
The containers see it as one more variable.

The workflow sends `secrets.enc.env` as is (the default `secrets-path`); the box
decrypts it with the hub key to `/srv/<app>/secrets.env` at 0600 before `up -d`, and
each service with `secrets: true` gets it as its environment. CI never sees plaintext
and holds no decryption key. It's only ever the containers' environment: compose
doesn't read it for its own settings.

## 5. Pre-deploy step (schema migrations, mostly)

A service the door runs **to completion** between pulling and `up -d`. A non-zero exit
aborts the deploy with production untouched. Because the previous release is still
serving, a migration must be backwards-compatible: expand/contract, never a rename in
one step.

Declare the service in the app's `hub.yml`:

```yaml
  migrate:
    image: ghcr.io/waqasaliabbasi/myproject:${PRE_DEPLOY_IMAGE_TAG}
    command: ["./bin/migrate"]
    secrets: true
    depends_on:
      postgres: healthy
    mem_limit: 512m
```

and name it in `apps.nix`:

```nix
  preDeploy = "migrate";
```

The door puts that service behind a profile, so `up -d` never starts it a second time,
and sets `restart: "no"`: a migration that fails stays failed and fails the deploy. It
can't have routes.

If the migration tooling can't ship in the runtime image — usually it's a devDependency
stripped from it — add a Dockerfile stage and pass it as `pre-deploy-target` to the
workflow:

```yaml
    with:
      pre-deploy-target: migrate   # built as :sha-<sha>-migrate
```

It's substituted as `${PRE_DEPLOY_IMAGE_TAG}` and requires `build: true`; omit it and
that variable resolves to the app image, so either shape substitutes cleanly.

## 6. First deploy

Push to `main`. It builds the image, pushes it, goes through the door, and waits for
`/health` to report the commit. The app is live at `https://<host>` with a Let's Encrypt
certificate, and every later deploy is a push.

## Retiring a project

1. Remove its entry from `hosts/hub/apps.nix`, commit (signed) and merge. comin removes
   the login; nothing else is torn down yet.
2. As root, archive it:

   ```sh
   ssh root@ssh.waqasali.dev hub-deploy --retire <project>
   ```

   It removes its routes, stops the containers (`down`, volumes kept), deletes the
   decrypted `secrets.env`, and
   moves `/srv/<project>` to `/srv/.retired/<project>-<timestamp>`. It refuses while the
   app is still in `apps.nix`, so a deploy can't recreate it mid-retire.
3. Clean up outside the box: DNS records, OAuth apps, API keys, repo secrets.

Retiring is deliberately manual and archives instead of deleting. To undo, `mv` the
folder back, restore the `apps.nix` entry, and redeploy. The archive is outside the
backup glob, so new snapshots skip it; delete it by hand once you're sure.
