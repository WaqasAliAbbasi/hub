# Adding a new project

An app is its own repo with a `compose.yml` and a deploy workflow, plus **one entry in
hub's `hosts/hub/apps.nix`**. That entry is the whole registration: it creates the app's
login on the box, binds it to the repo's `production` environment, and limits it to
`hub-deploy <app>`. There are no deploy keys and no secrets in CI.

## 1. Register it in apps.nix

In `hosts/hub/apps.nix`, add the app. This is a hub change: commit it to `main` (signed),
and comin applies it within a minute.

```nix
myproject = {
  repo = "WaqasAliAbbasi/myproject";
  repoId = 123456789;                       # gh api repos/WaqasAliAbbasi/myproject --jq .id
  uid = 2105;                               # pinned; unused; never 33 or 999
  hosts = [ "myproject.waqasali.dev" ];     # every Host() its routers may answer for
  # preDeploy = "migrate";                  # optional, see step 5
};
```

- `repoId` matters: GitHub's OIDC `sub` carries the owner and repo **ids**, so a
  re-created repo of the same name can't inherit the login.
- `uid` is the login's uid (group `door`, gid 2100). Pick an unused one; the assertion in
  `configuration.nix` keeps 33 (FreshRSS data) and 999 (Postgres data) free.
- `hosts` is an allowlist. A Traefik router of this app may only name these hostnames,
  so one app can't claim another's.

The app's repo needs a GitHub **environment named `production`**, with a deployment
branch policy that allows only `main`. The reusable workflow runs its job in that
environment, and the token's `sub` proves it.

## 2. Compose file

At `compose.yml` in the app's repo:

```yaml
name: myproject

services:
  web:
    image: ghcr.io/waqasaliabbasi/myproject:${IMAGE_TAG}
    restart: always
    volumes:
      - ./data:/app/data
    labels:
      - traefik.enable=true
      - traefik.http.routers.myproject.rule=Host(`myproject.waqasali.dev`)
      - traefik.http.routers.myproject.tls.certresolver=le
      - traefik.http.services.myproject.loadbalancer.server.port=3000
    networks:
      - edge
    mem_limit: 512m
    security_opt:
      - no-new-privileges:true

networks:
  edge:
    external: true
```

- `name:` must equal the app key in `apps.nix`.
- The image tag is the literal `${IMAGE_TAG}`; the workflow substitutes the git SHA it
  built. A rollback is re-running an old workflow run.
- State under `./data`; the backup walks `/srv/*/data`, and a named volume is invisible
  to it.
- `mem_limit` on every service: one box, no HA, and no runaway container should OOM its
  neighbours.
- `*.waqasali.dev` is a wildcard record already pointing at the box, so Traefik obtains
  the certificate with no DNS change.

### What the door allows

`hub-deploy` policy-checks the compose file before starting anything, and **fails
closed**. In particular it refuses:

- `privileged`, host `network`/`pid`/`ipc`/`userns`, `cap_add`, `devices`, disabling
  seccomp or AppArmor, and missing `no-new-privileges`;
- the Docker socket, the `socket-proxy` network, and that reserved name as a service
  name or network alias;
- any bind mount outside `./data` (other than the managed `.env`), and nested or
  symlinked binds;
- published `ports` — everything goes through Traefik;
- `build:` (images only), `env_file` other than `.env`, `include`, `extends`;
- named volumes or networks that set `name`, `external` (other than `edge`) or driver
  options;
- Traefik labels it doesn't recognise or that are baked into an image instead of the
  Compose file, router/service/middleware names other than `<app>` or `<app>-*`,
  routes to another app's hostnames, `server.url`, and `forwardauth`.
- any `COMPOSE_*`/`DOCKER_*` variables in the secrets file.

The checks run on `docker compose config`, and the refusals are covered by tests in
`hosts/hub/door/`.

### Networks and isolation

Internal networks you declare in the app's own compose are fine (a database off `edge`,
for example). But `edge` is the **only** external network the door allows. A whole
project that must not see its neighbours — an agent with a shell, user-submitted code —
is **not supported through the door yet**: it would need a hub change (create a shared
network, attach Traefik to it, extend the door's allowlist). Until that exists, don't
register an untrusted workload.

### Writing to ./data

hub-deploy creates a missing `/srv/<app>/data` owned by uid 1000. Restored data keeps
its original numeric owner (Postgres 999, FreshRSS 33). If an image runs as a different
non-root user and can't write to a fresh `./data`, set `user: "1000:1000"` on the
service; the symptom is a permission error looping under `restart: always`.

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
OIDC token, sends `compose.yml` and `secrets.enc.env` (still encrypted) over SSH as its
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

Commit them encrypted beside the compose file. In the app repo, add the **hub key** —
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
sops secrets.enc.env        # or: sops updatekeys secrets.enc.env
```

The workflow sends `secrets.enc.env` as is (the default `secrets-path`); the box
decrypts it with the hub key to `/srv/<app>/.env` at 0600 before `up -d`, so
`env_file: .env` just works. CI never sees plaintext and holds no decryption key.

If you're migrating an old app, delete its `HUB_SSH_HOST`, `HUB_SSH_KEY` and
`SOPS_AGE_KEY` repo secrets; none are used any more.

## 5. Pre-deploy step (schema migrations, mostly)

A service the door runs **to completion** between pulling and `up -d`. A non-zero exit
aborts the deploy with production untouched. Because the previous release is still
serving, a migration must be backwards-compatible: expand/contract, never a rename in
one step.

Declare the service in the app's compose, behind a profile so `up -d` never starts it:

```yaml
  migrate:
    image: ghcr.io/waqasaliabbasi/myproject:${PRE_DEPLOY_IMAGE_TAG}
    command: ["./bin/migrate"]
    profiles: [migrate]
    env_file: .env
    depends_on:
      postgres:
        condition: service_healthy
    restart: "no"
```

and name it in `apps.nix`:

```nix
  preDeploy = "migrate";
```

(The profile is required: `up -d` would otherwise start it a second time, concurrently
with the app it just migrated.)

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

   It stops the containers (`down`, volumes kept), deletes the decrypted `.env`, and
   moves `/srv/<project>` to `/srv/.retired/<project>-<timestamp>`. It refuses while the
   app is still in `apps.nix`, so a deploy can't recreate it mid-retire.
3. Clean up outside the box: DNS records, OAuth apps, API keys, repo secrets.

Retiring is deliberately manual and archives instead of deleting. To undo, `mv` the
folder back, restore the `apps.nix` entry, and redeploy. The archive is outside the
backup glob, so new snapshots skip it; delete it by hand once you're sure.
