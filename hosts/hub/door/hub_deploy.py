"""hub-deploy: the deploy door (docs/design.md, "The deploy door").

An app's CI logs in as that app's user, whose forced command is
`sudo hub-deploy <app>`; sudo allows that one argument and nothing else. stdin is
a tar stream holding `hub.yml` (image tags already filled in) and, if the app
has secrets, `secrets.enc.env`, still encrypted. As root, this:

  1. takes a per-app lock;
  2. reads hub.yml, refusing anything it doesn't describe (it fails closed: the
     running release keeps serving);
  3. decrypts the secrets with the hub key, refusing them unless they name this
     app (HUB_APP);
  4. writes the compose file itself, pulls, runs the app's pre-deploy service (a
     migration) while the old release serves, then `up -d`; if the new release
     doesn't start or answer, puts the old one back;
  5. writes the app's Traefik routes;
  6. keeps the release, still encrypted, in /srv/<app>/.release.

A deploy that fails sends a push to your phone (alert).

As root only (see USAGE at the bottom), it also retires an app, and on a fresh
box restores every app's data and redeploys its kept release.

An app doesn't send a compose file. It sends hub.yml, a manifest that can only say
safe things: which images, their environment, where under ./data they keep state,
and which of the app's own hostnames route to which port. The door writes the
compose file and the Traefik routes from it, so every setting that matters
(networks, mounts, security_opt, router names, rules) is the door's to choose and
can't be got wrong by an app. Traefik reads app routes only from the files written
here; its Docker provider only sees the platform's own stacks (stacks/traefik).
"""

import datetime
import fcntl
import http.client
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import time

import yaml

CONFIG_PATH = "@config@"

MAX_BUNDLE = 1 << 20  # the whole tar stream
MAX_FILE = 256 << 10  # each file in it
BUNDLE_FILES = {"hub.yml", "secrets.enc.env"}

# The profile the door puts the app's pre-deploy service (apps.nix preDeploy)
# behind, so `up -d` never starts it.
PRE_DEPLOY_PROFILE = "pre-deploy"
SECRETS_FILE = "secrets.env"
FAILED_LOG = "failed-release.log"
# The key in every app's secrets.enc.env naming the app it belongs to. Every app's
# secrets are encrypted to the same hub key, so without it any app's door would
# decrypt any other app's file sent in its bundle (check_secrets_app).
SECRETS_APP_KEY = "HUB_APP"
# Each service's process cap unless hub.yml sets `pids_limit`: one box, and a fork
# bomb in one container mustn't exhaust the pids every other app needs.
DEFAULT_PIDS_LIMIT = 512


class Refused(Exception):
    """The deploy breaks policy. Nothing was changed."""


class Failed(Exception):
    """The new release didn't start or answer. Says what is running now."""


# ---------------------------------------------------------------- reading hub.yml


class _StrictLoader(yaml.SafeLoader):
    """YAML with duplicate keys refused, so no key hides behind another."""


def _no_duplicates(loader, node, deep=False):
    seen = set()
    for key_node, _ in node.value:
        key = loader.construct_object(key_node, deep=deep)
        if key in seen:
            raise Refused(f"duplicate key {key!r} (line {key_node.start_mark.line + 1})")
        seen.add(key)
    return loader.construct_mapping(node, deep)


_StrictLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _no_duplicates)


def load_yaml(text):
    try:
        # No anchors or aliases: nothing in hub.yml needs them, and an alias can
        # expand a small file into a huge document.
        for event in yaml.parse(text, Loader=yaml.SafeLoader):
            if isinstance(event, yaml.AliasEvent) or getattr(event, "anchor", None):
                raise Refused("hub.yml may not use YAML anchors or aliases")
        return yaml.load(text, Loader=_StrictLoader)  # noqa: S506 (a SafeLoader)
    except yaml.YAMLError as e:
        raise Refused(f"hub.yml is not valid YAML: {e}") from None


# Names the door builds other names from. No `--`: the door joins names with it
# (`<app>--<service>`), so a joined name can only be split one way.
NAME = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
ENV_KEY = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
# A path component under ./data: no `.` or `..`, nothing hidden.
DATA_PART = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9._-]*")
PATH_PREFIX = re.compile(r"/[A-Za-z0-9._~/-]*")
DURATION = re.compile(r"(?:\d+(?:\.\d+)?(?:ns|us|ms|s|m|h))+")
MEMORY = re.compile(r"\d+[bkmg]?")
USER = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*(?::[A-Za-z0-9_][A-Za-z0-9_.-]*)?")
SIGNAL = re.compile(r"SIG[A-Z0-9+]+")
# Loose on purpose (compose and the registry have the last word on what an image
# reference is); it only keeps out whitespace, `$`, and a leading `-`. _image adds
# the rules that matter.
IMAGE = re.compile(r"[a-z0-9][A-Za-z0-9._/:@-]*")
# The registry the box holds a credential for (door/default.nix, ghcr-auth). It reads
# every private package its account can, so an app may pull only its own from there
# (apps.nix `images`); anything else is pulled anonymously.
CREDENTIALED_REGISTRY = "ghcr.io"

RESTART = {"always", "unless-stopped", "on-failure", "no"}
DEPENDS = {"started": "service_started", "healthy": "service_healthy", "completed": "service_completed_successfully"}
# Platform names, kept off every app's services so none can stand in for one.
RESERVED = {"socket-proxy", "traefik", "dozzle"}


def _mapping(where, node, required=(), optional=()):
    if not isinstance(node, dict):
        raise Refused(f"{where}: must be a mapping")
    for key in node:
        if key not in required and key not in optional:
            raise Refused(f"{where}: `{key}` is not allowed")
    for key in required:
        if key not in node:
            raise Refused(f"{where}: `{key}` is required")
    return node


def _str(where, value, pattern=None):
    if isinstance(value, bool) or not isinstance(value, str):
        hint = " (quote it: YAML reads yes/no/on/off as booleans)" if isinstance(value, bool) else ""
        raise Refused(f"{where}: must be a string{hint}")
    if "\0" in value or (pattern and not pattern.fullmatch(value)):
        raise Refused(f"{where}: {value!r} is not allowed")
    return value


def _int(where, value, lo, hi):
    if isinstance(value, bool) or not isinstance(value, int) or not lo <= value <= hi:
        raise Refused(f"{where}: must be a whole number from {lo} to {hi}")
    return value


def _list(where, value, item):
    if not isinstance(value, list):
        raise Refused(f"{where}: must be a list")
    return [item(f"{where}[{i}]", v) for i, v in enumerate(value)]


def _dict(where, value):
    """A mapping whose keys the caller checks."""
    if not isinstance(value, dict):
        raise Refused(f"{where}: must be a mapping")
    return value


def _bool(where, value):
    if not isinstance(value, bool):
        raise Refused(f"{where}: must be true or false")
    return value


def _abs_path(where, value):
    _str(where, value)
    parts = value.split("/")
    if not value.startswith("/") or any(p in (".", "..") for p in parts) or "//" in value:
        raise Refused(f"{where}: {value!r} must be an absolute path, without . or ..")
    return value


def _command(where, value):
    """A string (run by compose's shell-style split) or a list of strings."""
    if isinstance(value, list):
        return _list(where, value, _str)
    return _str(where, value)


def _env_value(where, value):
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return str(value)
    return _str(where, value)


def _route(where, node, hosts):
    _mapping(where, node, required=("hosts", "port"), optional=("path", "priority"))
    route = {"hosts": _list(f"{where}.hosts", node["hosts"], _str), "port": _int(f"{where}.port", node["port"], 1, 65535)}
    if not route["hosts"]:
        raise Refused(f"{where}.hosts: must name at least one hostname")
    for host in route["hosts"]:
        if host not in hosts:
            raise Refused(f"{where}.hosts: {host} is not one of this app's hostnames (apps.nix)")
    if "path" in node:
        route["path"] = _str(f"{where}.path", node["path"], PATH_PREFIX)
    if "priority" in node:
        route["priority"] = _int(f"{where}.priority", node["priority"], 1, 1_000_000)
    return route


def _image(where, value, images):
    _str(where, value, IMAGE)
    name, _, digest = value.partition("@")
    first, _, rest = name.partition("/")
    tag = name.rfind(":") > name.rfind("/")
    repo = name[:name.rfind(":")] if tag else name
    # Without a tag or digest, Docker also takes a reference as an image id (or a
    # prefix of one), which can be any image already on the box, another app's too.
    if not (tag or digest) or name.startswith("sha256:"):
        raise Refused(f"{where}: {value!r} must name a tag or a digest")
    registry = first if rest and ("." in first or ":" in first or first == "localhost") else None
    if registry and registry.split(":")[0].lower() == CREDENTIALED_REGISTRY:
        if registry != CREDENTIALED_REGISTRY or repo not in images:
            raise Refused(f"{where}: {value!r} is not one of this app's images "
                          f"({', '.join(images) or 'none'}; apps.nix `images`)")
    return value


def _healthcheck(where, node):
    _mapping(where, node, required=("test",),
             optional=("interval", "timeout", "retries", "start_period", "start_interval"))
    test = _command(f"{where}.test", node["test"])
    if isinstance(test, list) and (not test or test[0] not in ("CMD", "CMD-SHELL", "NONE")):
        raise Refused(f"{where}.test: a list must start with CMD, CMD-SHELL or NONE")
    check = {"test": test}
    for key in ("interval", "timeout", "start_period", "start_interval"):
        if key in node:
            check[key] = _str(f"{where}.{key}", node[key], DURATION)
    if "retries" in node:
        check["retries"] = _int(f"{where}.retries", node["retries"], 0, 100)
    return check


SERVICE_FIELDS = (
    "command", "entrypoint", "environment", "secrets", "depends_on", "healthcheck", "user",
    "working_dir", "restart", "cpus", "pids_limit", "init", "read_only", "stop_grace_period",
    "stop_signal", "data", "volumes", "tmpfs", "routes",
)


def _service(where, node, spec):
    hosts = spec["hosts"]
    # mem_limit is required: one box, and no runaway container should OOM its neighbours.
    _mapping(where, node, required=("image", "mem_limit"), optional=SERVICE_FIELDS)
    svc = {
        "image": _image(f"{where}.image", node["image"], spec.get("images", [])),
        "mem_limit": _str(f"{where}.mem_limit", node["mem_limit"], MEMORY),
        "pids_limit": _int(f"{where}.pids_limit", node.get("pids_limit", DEFAULT_PIDS_LIMIT), 1, 8192),
        "restart": _str(f"{where}.restart", node.get("restart", "always")),
        "secrets": _bool(f"{where}.secrets", node.get("secrets", False)),
        "routes": [],
        "data": {},
        "volumes": {},
    }
    if svc["restart"] not in RESTART:
        raise Refused(f"{where}.restart: must be one of {', '.join(sorted(RESTART))}")
    for key in ("command", "entrypoint"):
        if key in node:
            svc[key] = _command(f"{where}.{key}", node[key])
    if "environment" in node:
        env = _dict(f"{where}.environment", node["environment"])
        svc["environment"] = {_str(f"{where}.environment", k, ENV_KEY): _env_value(f"{where}.environment.{k}", v)
                              for k, v in env.items()}
    if "depends_on" in node:
        deps = _dict(f"{where}.depends_on", node["depends_on"])
        svc["depends_on"] = {}
        for dep, cond in deps.items():
            _str(f"{where}.depends_on", dep, NAME)
            if _str(f"{where}.depends_on.{dep}", cond) not in DEPENDS:
                raise Refused(f"{where}.depends_on.{dep}: must be one of {', '.join(DEPENDS)}")
            svc["depends_on"][dep] = cond
    if "healthcheck" in node:
        svc["healthcheck"] = _healthcheck(f"{where}.healthcheck", node["healthcheck"])
    if "user" in node:
        svc["user"] = _str(f"{where}.user", node["user"], USER)
    if "working_dir" in node:
        svc["working_dir"] = _abs_path(f"{where}.working_dir", node["working_dir"])
    if "cpus" in node:
        cpus = node["cpus"]
        if isinstance(cpus, bool) or not isinstance(cpus, (int, float)) or not 0 < cpus <= 64:
            raise Refused(f"{where}.cpus: must be a number from 0 to 64")
        svc["cpus"] = cpus
    for key in ("init", "read_only"):
        if key in node:
            svc[key] = _bool(f"{where}.{key}", node[key])
    if "stop_grace_period" in node:
        svc["stop_grace_period"] = _str(f"{where}.stop_grace_period", node["stop_grace_period"], DURATION)
    if "stop_signal" in node:
        svc["stop_signal"] = _str(f"{where}.stop_signal", node["stop_signal"], SIGNAL)

    # Mounts, each keyed by where it appears in the container.
    targets = set()

    def target(key, path):
        _abs_path(key, path)
        if path in targets:
            raise Refused(f"{key}: {path} is mounted twice")
        targets.add(path)
        return path

    if "data" in node:
        for path, rel in _dict(f"{where}.data", node["data"]).items():
            target(f"{where}.data", path)
            rel = _str(f"{where}.data.{path}", rel)
            if rel != "." and not all(DATA_PART.fullmatch(p) for p in rel.split("/")):
                raise Refused(f"{where}.data.{path}: {rel!r} must be `.` or a relative path under ./data")
            svc["data"][path] = rel
    if "volumes" in node:
        for path, name in _dict(f"{where}.volumes", node["volumes"]).items():
            target(f"{where}.volumes", path)
            svc["volumes"][path] = _str(f"{where}.volumes.{path}", name, NAME)
    if "tmpfs" in node:
        svc["tmpfs"] = [target(f"{where}.tmpfs", p) for p in _list(f"{where}.tmpfs", node["tmpfs"], _str)]

    if "routes" in node:
        svc["routes"] = _list(f"{where}.routes", node["routes"], lambda w, r: _route(w, r, hosts))
    return svc


def parse_manifest(text, app, spec):
    """hub.yml, checked and normalised. Everything it may say is listed above;
    anything else is refused, not passed on."""
    doc = _mapping("hub.yml", load_yaml(text), required=("name", "services"))
    if doc["name"] != app:
        raise Refused(f"hub.yml: `name:` must be {app!r}")
    services = _dict("services", doc["services"])
    if not services:
        raise Refused("services: must list at least one service")
    manifest = {}
    for name, node in services.items():
        _str("services", name, NAME)
        if name in RESERVED:
            raise Refused(f"service {name}: name is reserved for the platform")
        manifest[name] = _service(f"service {name}", node, spec)
    for name, svc in manifest.items():
        for dep in svc.get("depends_on", {}):
            if dep not in manifest:
                raise Refused(f"service {name}: depends on {dep}, which isn't a service")
    pre = spec.get("preDeploy")
    if pre:
        if pre not in manifest:
            raise Refused(f"apps.nix names {pre} as the pre-deploy service, but hub.yml has no such service")
        if manifest[pre]["routes"]:
            raise Refused(f"service {pre}: the pre-deploy service can't have routes")
    return manifest


# ------------------------------------------------------- what the door writes


def _escape(value):
    """compose interpolates `$` everywhere; hub.yml's values are literal."""
    if isinstance(value, str):
        return value.replace("$", "$$")
    if isinstance(value, list):
        return [_escape(v) for v in value]
    if isinstance(value, dict):
        return {k: _escape(v) for k, v in value.items()}
    return value


def edge_network(app):
    """The network between the app's routed services and Traefik, and nothing else:
    created for each app in apps.nix, with Traefik attached (hosts/hub/stacks.nix).
    Never one network for all apps: there, every service's name is a DNS name, so an
    app's `postgres` could answer another app's lookups of its own `postgres`."""
    return f"edge-{app}"


def edge_alias(app, service):
    """The name Traefik reaches a routed service by on its edge network. Unique, and
    no app can claim another's: names can't contain `--`, and only the door sets aliases."""
    return f"{app}--{service}"


def bind_sources(manifest, data_dir):
    return sorted({os.path.normpath(os.path.join(data_dir, rel))
                   for svc in manifest.values() for rel in svc["data"].values()})


def render_compose(manifest, app, spec, app_dir):
    """The compose file the door runs. Nothing in it comes from hub.yml unchecked,
    and everything that matters to isolation is set here, not by the app."""
    data_dir = os.path.join(app_dir, "data")
    pre = spec.get("preDeploy")
    services, volumes = {}, set()
    routed = False
    for name, svc in manifest.items():
        out = {"image": svc["image"]}
        for key in ("command", "entrypoint", "environment", "healthcheck", "user", "working_dir",
                    "cpus", "init", "read_only", "stop_grace_period", "stop_signal", "tmpfs"):
            if key in svc:
                out[key] = svc[key]
        if svc["secrets"]:
            out["env_file"] = [os.path.join(app_dir, SECRETS_FILE)]
        if "depends_on" in svc:
            out["depends_on"] = {dep: {"condition": DEPENDS[cond]} for dep, cond in svc["depends_on"].items()}
        out["restart"] = "no" if name == pre else svc["restart"]
        if name == pre:
            out["profiles"] = [PRE_DEPLOY_PROFILE]
        mounts = []
        for target, rel in svc["data"].items():
            mounts.append({"type": "bind", "source": os.path.normpath(os.path.join(data_dir, rel)),
                           "target": target, "bind": {"create_host_path": True}})
        for target, vol in svc["volumes"].items():
            volumes.add(vol)
            mounts.append({"type": "volume", "source": vol, "target": target})
        if mounts:
            out["volumes"] = mounts
        # Every service is on the app's own network. Only a routed one joins the app's
        # edge network, which only Traefik shares, under a name only the door hands out.
        out["networks"] = {"default": {}}
        if svc["routes"]:
            routed = True
            out["networks"]["edge"] = {"aliases": [edge_alias(app, name)]}
        out["mem_limit"] = svc["mem_limit"]
        out["pids_limit"] = svc["pids_limit"]
        out["security_opt"] = ["no-new-privileges:true"]
        services[name] = out
    compose = {"name": app, "services": services}
    if routed:
        compose["networks"] = {"edge": {"external": True, "name": edge_network(app)}}
    if volumes:
        compose["volumes"] = {v: {} for v in sorted(volumes)}
    return _escape(compose)


def render_routes(manifest, app):
    """The app's Traefik routes, for the file provider. None if it has none.
    Router and service names are built from the app's and services' names with
    `--`, so they can't clash with another app's."""
    routers, backends = {}, {}
    for name, svc in manifest.items():
        for i, route in enumerate(svc["routes"]):
            backend = f"{app}--{name}--{route['port']}"
            backends[backend] = {"loadBalancer": {"servers": [
                {"url": f"http://{edge_alias(app, name)}:{route['port']}"}]}}
            rule = " || ".join(f"Host(`{h}`)" for h in route["hosts"])
            if "path" in route:
                rule = f"({rule}) && PathPrefix(`{route['path']}`)"
            router = {"rule": rule, "entryPoints": ["websecure"], "tls": {"certResolver": "le"},
                      "service": backend}
            if "priority" in route:
                router["priority"] = route["priority"]
            routers[f"{app}--{name}--{i}"] = router
    if not routers:
        return None
    return {"http": {"routers": routers, "services": backends}}


def check_secrets_app(app, ciphertext, plaintext):
    """The secrets were written for this app: they hold HUB_APP=<app>, encrypted.
    Every app's secrets.enc.env decrypts with the one hub key, so without this an
    app's CI could send another app's file (from its repo, or a kept release) and
    have its own containers handed the plaintext. sops's MAC covers every encrypted
    value and their order, so the value can't be swapped, dropped or forged without
    the file failing to decrypt; the ciphertext check keeps it encrypted, and so
    under that MAC, whatever sops's metadata says."""
    def values(text):
        return [line.split("=", 1)[1] for line in text.splitlines()
                if line.startswith(SECRETS_APP_KEY + "=")]
    fix = f"add {SECRETS_APP_KEY}={app} to it (sops secrets.enc.env)"
    sealed, found = values(ciphertext), values(plaintext)
    if not found:
        raise Refused(f"secrets.enc.env has no {SECRETS_APP_KEY}: {fix}")
    if len(sealed) != 1 or len(found) != 1 or not sealed[0].startswith("ENC["):
        raise Refused(f"secrets.enc.env must hold {SECRETS_APP_KEY} once, encrypted: {fix}")
    if found[0] != app:
        raise Refused(f"secrets.enc.env belongs to {found[0]} ({SECRETS_APP_KEY}={found[0]}), not {app}")


def check_binds(binds, data_dir, mounted_now):
    """A container can write anything under a directory it mounts, symlinks
    included. If one service mounts ./data and another ./data/x, the first can
    swap x for a symlink to / before the second is created, and Docker follows
    it. So no bind source may sit under another, counting the mounts of the
    containers running now (the old release), and none may already be a symlink."""
    sources = sorted(set(binds) | set(mounted_now))
    for a in sources:
        for b in sources:
            if b.startswith(a + os.sep):
                raise Refused(f"bind mounts {a} and {b} nest; mount one or the other")
    for source in binds:
        path = data_dir
        for part in os.path.relpath(source, data_dir).split(os.sep):
            if part == ".":
                continue
            path = os.path.join(path, part)
            if os.path.islink(path):
                raise Refused(f"{path} is a symlink")


# -------------------------------------------------------------------- the deploy


def log(msg):
    print(f"hub-deploy: {msg}", flush=True)


def alert(cfg, title, message):
    """A push to your phone (hosts/hub/alerts.nix). Best effort: it mustn't change
    how the deploy itself ends."""
    try:
        subprocess.run([cfg["alert"], title, message], env={"PATH": "/var/empty"}, check=True, timeout=30)
    except (OSError, subprocess.SubprocessError) as e:
        log(f"couldn't send an alert: {e}")


def read_bundle(stream):
    raw = stream.read(MAX_BUNDLE + 1)
    if len(raw) > MAX_BUNDLE:
        raise Refused(f"bundle is over {MAX_BUNDLE} bytes")
    files = {}
    try:
        # Read into memory, never extracted: no paths, links or modes reach the disk.
        with tarfile.open(fileobj=io.BytesIO(raw), mode="r:") as tar:
            for member in tar:
                name = member.name.removeprefix("./")
                if name not in BUNDLE_FILES or not member.isfile() or name in files:
                    raise Refused(f"unexpected entry in bundle: {member.name}")
                if member.size > MAX_FILE:
                    raise Refused(f"{name} is over {MAX_FILE} bytes")
                files[name] = tar.extractfile(member).read().decode()
    except (tarfile.TarError, UnicodeDecodeError) as e:
        raise Refused(f"bundle is not a tar of text files: {e}") from None
    if "hub.yml" not in files:
        raise Refused("bundle has no hub.yml")
    return files


class Deploy:
    def __init__(self, cfg, app, spec=None):
        self.cfg = cfg
        self.app = app
        self.spec = cfg["apps"][app] if spec is None else spec
        self.dir = os.path.join(cfg["srv"], app)
        self.data = os.path.join(self.dir, "data")
        # A clean environment: nothing from the caller reaches compose.
        self.env = {"PATH": "/var/empty", "HOME": "/root", "DOCKER_CONFIG": cfg["dockerConfig"]}

    def run(self, *args, capture=False):
        cmd = [self.cfg["docker"], "compose", "--project-name", self.app,
               "--project-directory", self.dir, "-f", os.path.join(self.dir, "compose.yml"), *args]
        if capture:
            result = subprocess.run(cmd, env=self.env, capture_output=True, text=True)
            if result.returncode != 0:
                print(result.stderr, end="", flush=True)
                raise subprocess.CalledProcessError(result.returncode, cmd)
            return result.stdout
        # stdout and stderr both go back to CI.
        subprocess.run(cmd, env=self.env, check=True, stderr=subprocess.STDOUT)

    def prepare_dirs(self):
        for path in (self.cfg["srv"], self.dir):
            if os.path.islink(path):
                raise Refused(f"{path} is a symlink")
        os.makedirs(self.dir, mode=0o755, exist_ok=True)
        if not os.path.lexists(self.data):
            # Owned by the uid the apps' containers run as (see `apps` in Nix).
            os.mkdir(self.data, 0o755)
            os.chown(self.data, self.cfg["dataUid"], self.cfg["dataGid"])
        elif os.path.islink(self.data):
            raise Refused(f"{self.data} is a symlink")

    def decrypt(self, ciphertext):
        work = os.path.join(self.dir, ".incoming")
        shutil.rmtree(work, ignore_errors=True)
        os.mkdir(work, 0o700)
        enc = os.path.join(work, "secrets.enc.env")
        with open(enc, "w") as f:
            f.write(ciphertext)
        env = {"PATH": "/var/empty", "HOME": "/var/empty", "SOPS_AGE_KEY_FILE": self.cfg["hubKey"]}
        result = subprocess.run(
            [self.cfg["sops"], "decrypt", "--input-type", "dotenv", "--output-type", "dotenv", enc],
            env=env, capture_output=True, text=True,
        )
        shutil.rmtree(work)
        if result.returncode != 0:
            raise Refused("secrets.enc.env does not decrypt with the hub key; is it in the repo's .sops.yaml?")
        return result.stdout

    def containers(self):
        """Ids of this app's containers, running or not."""
        return subprocess.run(
            [self.cfg["docker"], "ps", "-aq", "--filter", f"label=com.docker.compose.project={self.app}"],
            env=self.env, check=True, capture_output=True, text=True,
        ).stdout.split()

    def mounted_now(self):
        """Bind sources of this app's containers as they exist right now."""
        ids = self.containers()
        if not ids:
            return []
        out = subprocess.run([self.cfg["docker"], "inspect", *ids], env=self.env, check=True,
                             capture_output=True, text=True).stdout
        return [m["Source"] for c in json.loads(out) for m in c.get("Mounts", []) if m.get("Type") == "bind"]

    def install(self, name, content, mode):
        """Put a file in place, keeping the old one as <name>.prev for restore()."""
        path = os.path.join(self.dir, name)
        if os.path.lexists(path):
            os.replace(path, path + ".prev")
        if content is not None:
            fd = os.open(path + ".new", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
            with os.fdopen(fd, "w") as f:
                f.write(content)
            os.replace(path + ".new", path)

    # What a deploy replaces, and puts back if it fails.
    MANAGED = ("compose.yml", SECRETS_FILE)

    def restore(self):
        for name in self.MANAGED:
            path = os.path.join(self.dir, name)
            if os.path.lexists(path + ".prev"):
                os.replace(path + ".prev", path)
            elif os.path.lexists(path):
                os.remove(path)

    def deploy(self, files):
        manifest = parse_manifest(files["hub.yml"], self.app, self.spec)
        wants_secrets = [name for name, svc in manifest.items() if svc["secrets"]]
        if wants_secrets and "secrets.enc.env" not in files:
            raise Refused(f"service {wants_secrets[0]}: `secrets: true`, but the bundle has no secrets.enc.env")
        compose = render_compose(manifest, self.app, self.spec, self.dir)
        routes = render_routes(manifest, self.app)
        binds = bind_sources(manifest, self.data)
        self.prepare_dirs()
        check_binds(binds, self.data, self.mounted_now())
        secrets = None
        if "secrets.enc.env" in files:
            secrets = self.decrypt(files["secrets.enc.env"])
            check_secrets_app(self.app, files["secrets.enc.env"], secrets)
        log("policy check passed")

        self.install("compose.yml", yaml.safe_dump(compose, sort_keys=False), 0o644)
        self.install(SECRETS_FILE, secrets, 0o600)
        try:
            log("pulling images")
            self.run("--profile", "*", "pull", "--quiet")
            pre = self.spec.get("preDeploy")
            if pre:
                log(f"running {pre} while the current release serves")
                self.run("run", "--rm", "-T", pre)
            # Again, just before containers are created: the old release has been
            # running all this time.
            check_binds(binds, self.data, self.mounted_now())
        except (Refused, subprocess.CalledProcessError):
            self.restore()
            raise

        log("starting the new release")
        try:
            self.up()
            self.wait_until_answering(manifest)
        except (Failed, subprocess.CalledProcessError) as e:
            self.roll_back(e)
        self.install_routes(routes)
        self.keep_release(files)
        for name in self.MANAGED:
            path = os.path.join(self.dir, name + ".prev")
            if os.path.lexists(path):
                os.remove(path)
        log("deployed")

    def up(self):
        self.run("up", "-d", "--remove-orphans", "--wait", "--wait-timeout", "300")

    def roll_back(self, error):
        """Start the previous release again. Its pre-deploy step isn't undone: the old
        release already served through the new one's. No check_binds: deploy() has
        checked that neither release's mounts sit under the other's, so the new one
        can't have swapped a directory the old one mounts."""
        why = str(error) if isinstance(error, Failed) else "it didn't start"
        log(f"the new release failed: {why}")
        self.keep_failed_logs()
        if not os.path.lexists(os.path.join(self.dir, "compose.yml.prev")):
            raise Failed(f"{why}, and there is no previous release to go back to")
        self.restore()
        log("starting the previous release again")
        try:
            self.up()
        except subprocess.CalledProcessError:
            raise Failed(f"{why}, and the previous release didn't start again either: it may be down") from None
        raise Failed(f"{why}. The previous release is running again")

    def keep_failed_logs(self):
        """The failed containers' last lines, which going back throws away. In a file
        only root reads, never CI's output: some apps' CI logs are public."""
        try:
            logs = self.run("logs", "--no-color", "--tail", "200", capture=True)
            path = os.path.join(self.dir, FAILED_LOG)
            with open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
                f.write(logs)
            log(f"its last log lines are in {path} on the box")
        except (OSError, subprocess.CalledProcessError) as e:
            log(f"couldn't keep its logs: {e}")

    ANSWER_TIMEOUT = 90
    ANSWER_INTERVAL = 5

    def wait_until_answering(self, manifest):
        """`up --wait` is satisfied by a container that is merely running, even
        between two crashes, unless its image has a healthcheck. So every routed port
        must also answer, twice in a row."""
        routes = [(name, r) for name, svc in manifest.items() for r in svc["routes"]]
        deadline = time.monotonic() + self.ANSWER_TIMEOUT
        streak = 0
        while True:
            silent = [f"{name}:{r['port']}" for name, r in routes if not self.answers(name, r)]
            streak = 0 if silent else streak + 1
            if streak == 2 or not routes:
                return
            if time.monotonic() > deadline:
                raise Failed(f"{', '.join(silent) or 'it'} didn't answer steadily within {self.ANSWER_TIMEOUT}s")
            time.sleep(self.ANSWER_INTERVAL)

    def answers(self, service, route):
        """Whether a routed port answers HTTP, with anything but a server error. Asked
        on the container's own address: Traefik still has the old release's routes."""
        ids = subprocess.run(
            [self.cfg["docker"], "ps", "-q", "--filter", f"label=com.docker.compose.project={self.app}",
             "--filter", f"label=com.docker.compose.service={service}"],
            env=self.env, check=True, capture_output=True, text=True,
        ).stdout.split()
        if not ids:
            return False
        inspected = subprocess.run([self.cfg["docker"], "inspect", *ids], env=self.env,
                                   capture_output=True, text=True)
        if inspected.returncode != 0:
            return False  # it went away in between
        for container in json.loads(inspected.stdout):
            network = container["NetworkSettings"]["Networks"].get(edge_network(self.app)) or {}
            if not network.get("IPAddress"):
                return False
            conn = http.client.HTTPConnection(network["IPAddress"], int(route["port"]), timeout=5)
            try:
                conn.request("GET", route.get("path", "/"), headers={"Host": route["hosts"][0]})
                if conn.getresponse().status >= 500:
                    return False
            except (OSError, http.client.HTTPException):
                return False
            finally:
                conn.close()
        return True

    def install_routes(self, routes):
        """The app's file in Traefik's dynamic directory, which it watches. Written
        to a name Traefik skips (not .yml), then renamed, so it never reads half a file."""
        path = os.path.join(self.cfg["routesDir"], f"app-{self.app}.yml")
        if routes is None:
            if os.path.lexists(path):
                os.remove(path)
            return
        tmp = path + ".new"
        with open(tmp, "w") as f:
            yaml.safe_dump(routes, f, sort_keys=False)
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)

    def keep_release(self, files):
        """What a fresh box redeploys from: the bundle as it arrived, secrets
        still encrypted."""
        release = os.path.join(self.dir, ".release")
        new = release + ".new"
        shutil.rmtree(new, ignore_errors=True)
        os.mkdir(new, 0o700)
        for name, content in files.items():
            with open(os.path.join(new, name), "w") as f:
                f.write(content)
        with open(os.path.join(new, "deployed-at"), "w") as f:
            f.write(time.strftime("%Y-%m-%dT%H:%M:%SZ\n", time.gmtime()))
        shutil.rmtree(release, ignore_errors=True)
        os.replace(new, release)


# ------------------------------------------------- root only: retire, restore, redeploy
#
# sudo lets an app's login run `hub-deploy <app>` and nothing else, so these are
# reachable only as root: your own key (retire), or systemd on a fresh box.

APP_NAME = re.compile(r"[a-z0-9][a-z0-9-]*")


def retire(cfg, app):
    """Stop an app and archive /srv/<app> to /srv/.retired/<app>-<timestamp>.
    The same rules as the retired workflow: only once it's gone from apps.nix (so
    nothing can deploy it back), archived not deleted, decrypted secrets removed."""
    if not APP_NAME.fullmatch(app) or app == "platform":
        raise Refused(f"{app!r} is not an app name")
    if app in cfg["apps"]:
        raise Refused(f"{app} is still in apps.nix: merge its removal first, so nothing deploys it back")
    d = Deploy(cfg, app, spec={})
    if not os.path.isfile(os.path.join(d.dir, "compose.yml")):
        raise Refused(f"{d.dir}/compose.yml not found: nothing to retire (already done?)")
    log(f"removing {app}'s routes")
    d.install_routes(None)
    log(f"stopping {app}")
    # No -v: named volumes are kept, like everything else here. The secrets file
    # is still needed at this point, since compose won't parse a file whose
    # env_file is missing.
    d.run("down", "--remove-orphans")
    if d.containers():
        raise Refused(f"containers labelled {app} are still there after down")
    if os.path.lexists(os.path.join(d.dir, SECRETS_FILE)):
        os.remove(os.path.join(d.dir, SECRETS_FILE))
    retired = os.path.join(cfg["srv"], ".retired")
    os.makedirs(retired, mode=0o700, exist_ok=True)
    dest = os.path.join(retired, f"{app}-{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}")
    os.rename(d.dir, dest)
    log(f"archived to {dest}")
    log(f"  undo: mv {dest} {d.dir}, put it back in apps.nix, redeploy")
    log(f"  delete: rm -rf {dest}")


def _restic_time(t):
    """restic prints nanoseconds; Python parses up to microseconds."""
    m = re.fullmatch(r"(.*T\d\d:\d\d:\d\d)(?:\.(\d+))?(Z|[+-]\d\d:\d\d)", t)
    if not m:
        raise ValueError(f"unexpected restic time {t!r}")
    frac = (m.group(2) or "0")[:6].ljust(6, "0")
    tz = "+00:00" if m.group(3) == "Z" else m.group(3)
    return datetime.datetime.fromisoformat(f"{m.group(1)}.{frac}{tz}")


def pick_restores(snapshots, apps, srv="/srv"):
    """For each app, the newest snapshot that holds its data, so an app missing
    from the newest snapshot still comes back from the last one that had it."""
    picks = {}
    for app in apps:
        want = f"{srv}/{app}/data"
        holding = [s for s in snapshots if want in s.get("paths", [])]
        if holding:
            picks[app] = max(holding, key=lambda s: _restic_time(s["time"]))
    return picks


# Where stacks/backup/run.sh leaves each running Postgres's pg_dumpall, by
# container name (compose's <app>-<service>-1), before every snapshot.
PG_DUMPS = "platform/backup/pg-dumps"


def is_postgres(image):
    """The images run.sh dumps: postgres:<tag> or <registry>/.../postgres:<tag>."""
    name = image.partition("@")[0]
    return name.rfind(":") > name.rfind("/") and name[:name.rfind(":")].rsplit("/", 1)[-1] == "postgres"


def postgres_services(manifest):
    return sorted(name for name, svc in manifest.items() if is_postgres(svc["image"]))


def pg_dump_dir(cfg, app, service):
    return os.path.join(cfg["srv"], PG_DUMPS, f"{app}-{service}-1")


def _role_line(user):
    """How pg_dumpall writes the CREATE ROLE for `user`: quoted unless it's a
    plain lowercase identifier."""
    ident = user if re.fullmatch(r"[a-z_][a-z0-9_$]*", user) else '"' + user.replace('"', '""') + '"'
    return f"CREATE ROLE {ident};\n".encode()


def without_bootstrap_role(lines, user):
    """The dump, minus the one statement a freshly initialised cluster can't take:
    creating the superuser initdb already made. Its ALTER ROLE (attributes and
    password) stays, so the role ends up as it was."""
    skip = _role_line(user)
    for line in lines:
        if line == skip:
            skip = None
            continue
        yield line


def load_pg_dump(cfg, app, service, svc, dump, env):
    """Initialise an empty cluster in the service's data directories and load the
    dump into it, in a throwaway container with no network. Raises on any error."""
    docker = cfg["docker"]
    data = os.path.join(cfg["srv"], app, "data")
    pg_env = dict(svc.get("environment", {}))
    user = pg_env.get("POSTGRES_USER", "postgres")
    # Only the default databases: the dump creates the rest itself.
    pg_env["POSTGRES_DB"] = "postgres"
    pg_env.setdefault("POSTGRES_PASSWORD", os.urandom(16).hex())  # the dump's ALTER ROLE replaces it
    name = f"hub-restore-{app}-{service}"
    cmd = [docker, "run", "-d", "--rm", "--name", name, "--network", "none"]
    for key, value in pg_env.items():
        cmd += ["-e", f"{key}={value}"]
    for target, rel in svc["data"].items():
        cmd += ["--mount", f"type=bind,source={os.path.normpath(os.path.join(data, rel))},target={target}"]
    subprocess.run([*cmd, svc["image"]], env=env, check=True, stdout=subprocess.DEVNULL)
    try:
        # Over TCP: the entrypoint's initdb server listens only on the socket, so
        # this answers once the real server is up, not during initialisation.
        deadline = time.monotonic() + 300
        while subprocess.run([docker, "exec", name, "pg_isready", "-q", "-h", "127.0.0.1", "-U", user],
                             env=env).returncode != 0:
            if time.monotonic() > deadline:
                raise RuntimeError(f"{name} didn't become ready")
            time.sleep(1)
        psql = subprocess.Popen([docker, "exec", "-i", name, "psql", "-X", "-q", "-v", "ON_ERROR_STOP=1",
                                 "-U", user, "-d", "postgres"], env=env, stdin=subprocess.PIPE,
                                stdout=subprocess.DEVNULL)  # the dump's SELECTs print rows; errors are on stderr
        with open(dump, "rb") as f:
            try:
                psql.stdin.writelines(without_bootstrap_role(f, user))
            except BrokenPipeError:
                pass  # psql stopped on an error; its exit code says so
        psql.stdin.close()
        if psql.wait() != 0:
            raise RuntimeError(f"psql exited {psql.returncode} loading {dump}")
        # A clean shutdown, so the deploy starts on a checkpointed cluster.
        subprocess.run([docker, "stop", "-t", "120", name], env=env, check=True, stdout=subprocess.DEVNULL)
    except BaseException:
        subprocess.run([docker, "rm", "-f", name], env=env, capture_output=True)
        raise


def restore_postgres(cfg, app, manifest, env):
    """Rebuild each Postgres from its pg_dumpall, not the data directory restic
    copied while it ran. The live copy is kept until the load succeeds, and put
    back if it doesn't."""
    data = os.path.join(cfg["srv"], app, "data")
    for service in postgres_services(manifest):
        svc = manifest[service]
        dump = os.path.join(pg_dump_dir(cfg, app, service), "dump.sql")
        dirs = sorted({os.path.normpath(os.path.join(data, rel)) for rel in svc["data"].values()})
        if not dirs:
            continue
        if not os.path.isfile(dump):
            log(f"{app}/{service}: no pg_dumpall in the snapshot; keeping the copied data directory")
            continue
        aside = [d + ".live-copy" for d in dirs]
        for d, a in zip(dirs, aside):
            if os.path.lexists(a):
                raise Refused(f"{a} already exists")
            if os.path.lexists(d):
                os.rename(d, a)
            os.makedirs(d)
        try:
            log(f"{app}/{service}: loading {dump}")
            load_pg_dump(cfg, app, service, svc, dump, env)
        except (subprocess.CalledProcessError, RuntimeError, OSError) as e:
            log(f"{app}/{service}: loading the dump failed ({e}); keeping the copied data directory")
            for d, a in zip(dirs, aside):
                shutil.rmtree(d, ignore_errors=True)
                if os.path.lexists(a):
                    os.rename(a, d)
            continue
        for a in aside:
            shutil.rmtree(a, ignore_errors=True)
        log(f"{app}/{service}: restored from its dump")


# Where stacks/backup/run.sh leaves a consistent copy (`VACUUM INTO`) of every
# SQLite database under /srv/*/data, at the same path below it.
SQLITE_COPIES = "platform/backup/sqlite"


def restore_sqlite(cfg, app):
    """Put each SQLite database's consistent copy in place of the one restic
    copied live (with its -wal, possibly from another moment), keeping the
    database's owner and mode. The app isn't running yet."""
    data = os.path.join(cfg["srv"], app, "data")
    copies = os.path.join(cfg["srv"], SQLITE_COPIES, app, "data")
    for root, _dirs, files in os.walk(copies):
        for name in sorted(files):
            src = os.path.join(root, name)
            dest = os.path.join(data, os.path.relpath(src, copies))
            # Nothing under ./data may lead elsewhere: an app writes there.
            if os.path.realpath(os.path.dirname(dest)) != os.path.dirname(dest) or not os.path.isfile(dest) \
                    or os.path.islink(dest):
                log(f"{app}: {dest} isn't a plain file in the snapshot; leaving its copy unused")
                continue
            st = os.lstat(dest)
            tmp = dest + ".hub-restore"
            shutil.copyfile(src, tmp)
            os.chown(tmp, st.st_uid, st.st_gid)
            os.chmod(tmp, st.st_mode & 0o7777)
            # The live -wal first: left beside the copy, SQLite would replay it into it.
            for suffix in ("-wal", "-shm", "-journal"):
                if os.path.lexists(dest + suffix):
                    os.remove(dest + suffix)
            os.replace(tmp, dest)
            log(f"{app}: {os.path.relpath(dest, data)} restored from its consistent copy")


def restore(cfg):
    """A fresh box's first boot: bring back every registered app's data and
    .release from restic, its SQLite databases from their consistent copies, and
    its Postgres from the dump, all from the same snapshot. Refuses to restore
    over data that is already there."""
    marker = os.path.join(cfg["srv"], ".restored")
    if os.path.exists(marker):
        log("already restored")
        return
    env = {"PATH": "/var/empty", "HOME": "/root"}
    with open(cfg["backupEnv"]) as f:
        for line in f:
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                key, value = line.split("=", 1)
                env[key] = value
    restic = cfg["restic"]
    out = subprocess.run([restic, "snapshots", "--json", "--retry-lock", "30m"], env=env,
                         check=True, capture_output=True, text=True).stdout
    picks = pick_restores(json.loads(out), cfg["apps"], cfg["srv"])
    for app in cfg["apps"]:
        data = os.path.join(cfg["srv"], app, "data")
        if os.path.isdir(data) and os.listdir(data):
            raise Refused(f"{data} already has data; not restoring over it")
    for app, snap in sorted(picks.items()):
        log(f"restoring {app} from snapshot {snap['short_id']} ({snap['time']})")
        paths = [os.path.join(cfg["srv"], app, p) for p in ("data", ".release")]
        paths.append(os.path.join(cfg["srv"], SQLITE_COPIES, app))  # absent from older snapshots
        includes = [arg for path in paths for arg in ("--include", path)]
        # As root, restic restores numeric owners: container data keeps its uid.
        subprocess.run([restic, "restore", snap["id"], "--target", "/", *includes], env=env, check=True)
        restore_sqlite(cfg, app)
        manifest_path = os.path.join(cfg["srv"], app, ".release", "hub.yml")
        if not os.path.isfile(manifest_path):
            continue  # no kept release from the current door, so nothing says which service is Postgres
        with open(manifest_path) as f:
            manifest = parse_manifest(f.read(), app, cfg["apps"][app])
        dumps = [pg_dump_dir(cfg, app, s) for s in postgres_services(manifest)]
        if dumps:
            # Its dumps from the same snapshot, so they match the data restored above.
            includes = [arg for d in dumps for arg in ("--include", d)]
            subprocess.run([restic, "restore", snap["id"], "--target", "/", *includes], env=env, check=True)
            restore_postgres(cfg, app, manifest, {"PATH": "/var/empty", "HOME": "/root"})
    for app in sorted(set(cfg["apps"]) - set(picks)):
        log(f"no snapshot holds {app}'s data; it starts empty")
    with open(marker, "w") as f:
        f.write(time.strftime("%Y-%m-%dT%H:%M:%SZ\n", time.gmtime()))


def redeploy(cfg):
    """After a restore: deploy every app's kept release through the same door,
    policy check included. One app failing doesn't stop the others."""
    marker = os.path.join(cfg["srv"], ".redeployed")
    if os.path.exists(marker):
        log("already redeployed")
        return 0
    failed = []
    for app in sorted(cfg["apps"]):
        release = os.path.join(cfg["srv"], app, ".release")
        if not os.path.isfile(os.path.join(release, "hub.yml")):
            log(f"{app}: no kept release; it waits for its next CI deploy")
            continue
        files = {}
        for name in BUNDLE_FILES:
            path = os.path.join(release, name)
            if os.path.isfile(path):
                with open(path) as f:
                    files[name] = f.read()
        log(f"{app}: redeploying its kept release")
        if with_lock(cfg, app, lambda: Deploy(cfg, app).deploy(files)) != 0:
            failed.append(app)
    if failed:
        log(f"failed: {', '.join(failed)}")
        return 1
    with open(marker, "w") as f:
        f.write(time.strftime("%Y-%m-%dT%H:%M:%SZ\n", time.gmtime()))
    return 0


def with_lock(cfg, app, fn, alerts=True):
    """Run fn under the app's lock, turning failures into an exit code and an alert."""
    os.makedirs(cfg["lockDir"], mode=0o700, exist_ok=True)
    with open(os.path.join(cfg["lockDir"], f"{app}.lock"), "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            fn()
        except Refused as e:
            log(f"refused: {e}")
            log("nothing changed; whatever was running still is")
            if alerts:
                alert(cfg, f"{app}: deploy refused", "Nothing changed; whatever was running still is.")
            return 2
        except Failed as e:
            log(f"failed: {e}")
            if alerts:
                alert(cfg, f"{app}: deploy failed", f"The new release failed: {e}.")
            return 1
        except subprocess.CalledProcessError as e:
            log(f"failed: {' '.join(str(c) for c in e.cmd[1:])} exited {e.returncode}")
            if alerts:
                alert(cfg, f"{app}: deploy failed",
                      "It failed before the new release started; whatever was running still is.")
            return 1
    return 0


USAGE = """usage:
  hub-deploy <app>            deploy; stdin is a tar of hub.yml [+ secrets.enc.env]
  hub-deploy --retire <app>   stop and archive an app already removed from apps.nix
  hub-deploy --restore        a fresh box: restore every app's data from restic
  hub-deploy --redeploy       a fresh box: deploy every app's kept release"""


def main(argv):
    with open(CONFIG_PATH) as f:
        cfg = json.load(f)
    args = argv[1:]
    caller = os.environ.get("SUDO_USER")

    if args[:1] in (["--retire"], ["--restore"], ["--redeploy"]):
        if os.geteuid() != 0 or caller not in (None, "root"):
            log("only root may do that")
            return 2
        if args == ["--restore"]:
            try:
                restore(cfg)
            except Refused as e:
                log(f"refused: {e}")
                return 2
            return 0
        if args == ["--redeploy"]:
            return redeploy(cfg)
        if len(args) == 2:
            return with_lock(cfg, args[1], lambda: retire(cfg, args[1]), alerts=False)
        log(USAGE)
        return 2

    if len(args) != 1 or args[0] not in cfg["apps"]:
        log(USAGE)
        return 2
    app = args[0]
    # sudo pins the argument already; this catches a rule written wrongly.
    if caller not in (None, "root", cfg["apps"][app]["user"]):
        log(f"{caller} may not deploy {app}")
        return 2

    return with_lock(cfg, app, lambda: Deploy(cfg, app).deploy(read_bundle(sys.stdin.buffer)))


if __name__ == "__main__":
    sys.exit(main(sys.argv))
