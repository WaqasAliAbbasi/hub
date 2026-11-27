"""hub-deploy: the deploy door (docs/nixos-migration.md, "The deploy door").

An app's CI logs in as that app's user, whose forced command is
`sudo hub-deploy <app>`; sudo allows that one argument and nothing else. stdin is
a tar stream holding `compose.yml` (image tags already filled in) and, if the app
has secrets, `secrets.enc.env`, still encrypted. As root, this:

  1. takes a per-app lock;
  2. refuses anything the policy below doesn't allow (it fails closed: the
     running release keeps serving);
  3. decrypts the secrets with the hub key;
  4. pulls, runs the app's pre-deploy service (a migration) while the old
     release serves, then `up -d`;
  5. keeps the release, still encrypted, in /srv/<app>/.release.

The policy allows only what's listed, rather than refusing what's known to be
bad: a compose key or Traefik label nobody thought about is refused, not passed.
It runs on `docker compose config`, compose's own reading of the file, so it
checks what compose will do rather than what a second parser thinks the file
says. The raw file is checked first only for what `config` itself would act on:
files it reads (env_file, include, extends) and the top-level shape.
"""

import fcntl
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
BUNDLE_FILES = {"compose.yml", "secrets.enc.env"}


class Refused(Exception):
    """The deploy breaks policy. Nothing was changed."""


# ------------------------------------------------------------------ raw checks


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

TOP_KEYS = {"name", "services", "networks", "volumes"}

# Everything an app's service may say. Anything else, from `privileged` and
# `ports` to keys compose adds next year, is refused.
SERVICE_KEYS = {
    "image",
    "restart",
    "command",
    "entrypoint",
    "environment",
    "env_file",
    "labels",
    "networks",
    "volumes",
    "depends_on",
    "healthcheck",
    "profiles",
    "user",
    "working_dir",
    "mem_limit",
    "mem_reservation",
    "cpus",
    "security_opt",
    "stop_grace_period",
    "stop_signal",
    "init",
    "read_only",
    "tmpfs",
    "expose",
}


def _extension(key):
    return isinstance(key, str) and key.startswith("x-")


def check_raw(text, app):
    """Checks on the file as written, before compose reads anything it names."""
    try:
        doc = yaml.load(text, Loader=_StrictLoader)  # noqa: S506 (a SafeLoader)
    except yaml.YAMLError as e:
        raise Refused(f"compose.yml is not valid YAML: {e}") from None
    if not isinstance(doc, dict):
        raise Refused("compose.yml must be a mapping")
    for key in doc:
        if key not in TOP_KEYS and not _extension(key):
            raise Refused(f"top-level `{key}` is not allowed")
    if doc.get("name") != app:
        raise Refused(f"`name:` must be {app!r}")
    services = doc.get("services")
    if not isinstance(services, dict) or not services:
        raise Refused("`services:` must list at least one service")
    for name, svc in services.items():
        if not isinstance(svc, dict):
            raise Refused(f"service {name}: must be a mapping")
        for key in svc:
            if key not in SERVICE_KEYS and not _extension(key):
                raise Refused(f"service {name}: `{key}` is not allowed")
        # The one file compose may read on the app's behalf: its own secrets.
        env_file = svc.get("env_file")
        if env_file is not None and env_file not in (".env", [".env"]):
            raise Refused(f"service {name}: env_file may only be `.env`")


# ------------------------------------------------------- policy on compose's view

NAME = r"[a-z0-9][a-z0-9-]*"
HOST = r"Host\(`[a-z0-9.-]+`\)"
# Matchers allowed after `&&`. Host-free on purpose: only the leading Host() part
# decides which hostnames a router answers for.
MATCHER = r"(?:Path|PathPrefix|PathRegexp|Method|Header|HeaderRegexp|Query|QueryRegexp)\(`[^`]*`(?:\s*,\s*`[^`]*`)?\)"
MIDDLEWARE_TYPES = {
    "headers",
    "redirectregex",
    "redirectscheme",
    "stripprefix",
    "stripprefixregex",
    "addprefix",
    "compress",
    "ratelimit",
    "inflightreq",
    "buffering",
    "ipallowlist",
}
FILE_MIDDLEWARES = {"admin-auth@file", "security-headers@file"}


def _own(name, app):
    """Router, service and middleware names are the app's own: `app` or `app-*`.
    Traefik's names are global, so a clash would knock out another app's route."""
    return name == app or name.startswith(app + "-")


def check_rule(rule, hosts):
    """A router rule is `Host(..) [|| Host(..)]* [&& <matchers>]`: it can narrow
    its hosts, never widen them. Every hostname must be one the app owns."""
    hosts_part = rf"\(?\s*{HOST}(?:\s*\|\|\s*{HOST})*\s*\)?"
    m = re.fullmatch(rf"\s*(?P<head>{hosts_part})\s*(?:&&\s*(?P<rest>.+?))?\s*", rule)
    if not m:
        raise Refused(f"rule {rule!r}: must start with Host(`...`), optionally && more matchers")
    head, rest = m.group("head"), m.group("rest")
    outside = re.sub(HOST, "", head)
    if outside.count("(") != outside.count(")"):
        raise Refused(f"rule {rule!r}: unbalanced parentheses")
    for host in re.findall(r"Host\(`([a-z0-9.-]+)`\)", head):
        if host not in hosts:
            raise Refused(f"rule {rule!r}: {host} is not one of this app's hostnames")
    if rest is None:
        return
    # What's left may only AND more conditions on. A `||` at the top level
    # would match those conditions on every host.
    depth = 0
    for token in re.findall(rf"{MATCHER}|\|\||&&|!|\(|\)|\s+|.", rest):
        if token.isspace() or re.fullmatch(MATCHER, token) or token in ("&&", "!"):
            continue
        if token == "(":
            depth += 1
        elif token == ")":
            depth -= 1
            if depth < 0:
                raise Refused(f"rule {rule!r}: unbalanced parentheses")
        elif token == "||":
            if depth == 0:
                raise Refused(f"rule {rule!r}: `||` after `&&` must be inside parentheses")
        else:
            raise Refused(f"rule {rule!r}: {token!r} is not an allowed matcher")
    if depth != 0:
        raise Refused(f"rule {rule!r}: unbalanced parentheses")


def check_labels(svc_name, labels, app, hosts):
    for key, value in labels.items():
        value = str(value)
        if key == "traefik.enable":
            if value not in ("true", "false"):
                raise Refused(f"service {svc_name}: traefik.enable must be true or false")
            continue
        m = re.fullmatch(rf"traefik\.http\.(routers|services|middlewares)\.({NAME})\.(.+)", key)
        if not m:
            raise Refused(f"service {svc_name}: label {key} is not allowed")
        kind, name, rest = m.groups()
        if not _own(name, app):
            raise Refused(f"service {svc_name}: {kind[:-1]} {name!r} must be named {app} or {app}-*")
        if kind == "routers":
            if rest == "rule":
                check_rule(value, hosts)
            elif rest == "priority":
                if not value.isdigit():
                    raise Refused(f"service {svc_name}: {key} must be a number")
            elif rest == "tls":
                if value != "true":
                    raise Refused(f"service {svc_name}: {key} must be true")
            elif rest == "tls.certresolver":
                if value != "le":
                    raise Refused(f"service {svc_name}: {key} must be `le`")
            elif rest == "service":
                # Only the app's own services: `dozzle@docker` or `api@internal`
                # would hand this hostname a route into something else.
                if "@" in value or not _own(value, app):
                    raise Refused(f"service {svc_name}: {key} must be one of this app's own services")
            elif rest == "middlewares":
                for mw in (v.strip() for v in value.split(",")):
                    if mw not in FILE_MIDDLEWARES and ("@" in mw or not _own(mw, app)):
                        raise Refused(f"service {svc_name}: middleware {mw!r} is not allowed")
            else:
                raise Refused(f"service {svc_name}: label {key} is not allowed")
        elif kind == "services":
            # Only a port on this container: `server.url` could point Traefik at
            # anything it can reach, the socket proxy included.
            if rest == "loadbalancer.server.port":
                if not value.isdigit():
                    raise Refused(f"service {svc_name}: {key} must be a number")
            elif rest == "loadbalancer.server.scheme":
                if value not in ("http", "https"):
                    raise Refused(f"service {svc_name}: {key} must be http or https")
            else:
                raise Refused(f"service {svc_name}: label {key} is not allowed")
        else:  # middlewares
            if rest.split(".", 1)[0] not in MIDDLEWARE_TYPES:
                raise Refused(f"service {svc_name}: middleware type in {key} is not allowed")


def check_config(config, app, hosts, app_dir):
    """Checks on `docker compose --profile '*' config --format json`. Returns the
    bind-mount sources, for check_binds."""
    data_dir = os.path.join(app_dir, "data")

    networks = config.get("networks") or {}
    for key, net in networks.items():
        extra = set(net) - {"name", "external", "internal", "ipam"}
        if extra or net.get("ipam") not in (None, {}):
            raise Refused(f"network {key}: only `external: true` (edge) or `internal` may be set")
        if net.get("external"):
            # edge is the only shared network. socket-proxy above all is not one.
            if key != "edge" or net.get("name") != "edge":
                raise Refused(f"network {key}: the only external network allowed is edge")
        elif net.get("name") != f"{app}_{key}":
            raise Refused(f"network {key}: may not set its own name")

    volumes = config.get("volumes") or {}
    for key, vol in volumes.items():
        # No `name:` (another project's volume, e.g. platform_acme), no
        # `external`, no driver_opts (a bind mount by another name).
        if set(vol) != {"name"} or vol["name"] != f"{app}_{key}":
            raise Refused(f"volume {key}: may not set name, external, driver or driver_opts")

    binds = []
    for name, svc in config["services"].items():
        for key in svc:
            if key not in SERVICE_KEYS:
                raise Refused(f"service {name}: `{key}` is not allowed")
        if svc.get("security_opt") != ["no-new-privileges:true"]:
            raise Refused(f"service {name}: security_opt must be exactly [no-new-privileges:true]")
        for net in svc.get("networks") or {}:
            if net not in networks:
                raise Refused(f"service {name}: network {net} is not declared")
        check_labels(name, svc.get("labels") or {}, app, hosts)
        for vol in svc.get("volumes") or []:
            kind = vol.get("type")
            if kind == "bind":
                if vol.get("bind") not in (None, {}, {"create_host_path": True}):
                    raise Refused(f"service {name}: bind options on {vol['target']} are not allowed")
                source = os.path.normpath(vol["source"])
                if source != data_dir and not source.startswith(data_dir + os.sep):
                    raise Refused(f"service {name}: bind mount {vol['source']} is outside ./data")
                binds.append(source)
            elif kind == "volume":
                if vol.get("source") not in volumes:
                    raise Refused(f"service {name}: volume {vol.get('source')} is not declared")
                if vol.get("volume") not in (None, {}, {"nocopy": True}):
                    raise Refused(f"service {name}: volume options on {vol['target']} are not allowed")
            elif kind != "tmpfs":
                raise Refused(f"service {name}: {kind} mounts are not allowed")
    return binds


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


def check_env(text):
    """compose reads COMPOSE_* settings from .env too; the app's secrets file
    doesn't get to change how compose runs."""
    for line in text.splitlines():
        key = line.split("=", 1)[0].strip()
        if key.startswith(("COMPOSE_", "DOCKER_")):
            raise Refused(f"secrets may not set {key}")


# -------------------------------------------------------------------- the deploy


def log(msg):
    print(f"hub-deploy: {msg}", flush=True)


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
    if "compose.yml" not in files:
        raise Refused("bundle has no compose.yml")
    return files


class Deploy:
    def __init__(self, cfg, app):
        self.cfg = cfg
        self.app = app
        self.spec = cfg["apps"][app]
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
            os.chown(self.data, self.cfg["dataUid"], self.cfg["dataUid"])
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

    def mounted_now(self):
        """Bind sources of this app's containers as they exist right now."""
        ids = subprocess.run(
            [self.cfg["docker"], "ps", "-aq", "--filter", f"label=com.docker.compose.project={self.app}"],
            env=self.env, check=True, capture_output=True, text=True,
        ).stdout.split()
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

    def restore(self):
        for name in ("compose.yml", ".env"):
            path = os.path.join(self.dir, name)
            if os.path.lexists(path + ".prev"):
                os.replace(path + ".prev", path)
            elif os.path.lexists(path):
                os.remove(path)

    def deploy(self, files):
        compose = files["compose.yml"]
        check_raw(compose, self.app)
        self.prepare_dirs()
        secrets = None
        if "secrets.enc.env" in files:
            secrets = self.decrypt(files["secrets.enc.env"])
            check_env(secrets)

        self.install("compose.yml", compose, 0o644)
        self.install(".env", secrets, 0o600)
        try:
            config = json.loads(self.run("--profile", "*", "config", "--format", "json", capture=True))
            binds = check_config(config, self.app, self.spec["hosts"], self.dir)
            check_binds(binds, self.data, self.mounted_now())
            log("policy check passed")

            log("pulling images")
            self.run("--profile", "*", "pull", "--quiet")
            pre = self.spec.get("preDeploy")
            if pre:
                if pre in self.run("config", "--services", capture=True).split():
                    raise Refused(f"pre-deploy service {pre} must be behind a profile, or `up -d` starts it too")
                log(f"running {pre} while the current release serves")
                self.run("run", "--rm", "-T", pre)
            # Again, just before containers are created: the old release has been
            # running all this time.
            check_binds(binds, self.data, self.mounted_now())
        except (Refused, subprocess.CalledProcessError):
            self.restore()
            raise

        log("starting the new release")
        self.run("up", "-d", "--remove-orphans", "--wait", "--wait-timeout", "300")
        self.keep_release(files)
        for name in ("compose.yml.prev", ".env.prev"):
            path = os.path.join(self.dir, name)
            if os.path.lexists(path):
                os.remove(path)
        log("deployed")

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


def main(argv):
    with open(CONFIG_PATH) as f:
        cfg = json.load(f)
    if len(argv) != 2 or argv[1] not in cfg["apps"]:
        log("usage: hub-deploy <app>")
        return 2
    app = argv[1]
    # sudo pins the argument already; this catches a rule written wrongly.
    caller = os.environ.get("SUDO_USER")
    if caller not in (None, "root", cfg["apps"][app]["user"]):
        log(f"{caller} may not deploy {app}")
        return 2

    os.makedirs(cfg["lockDir"], mode=0o700, exist_ok=True)
    with open(os.path.join(cfg["lockDir"], f"{app}.lock"), "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            Deploy(cfg, app).deploy(read_bundle(sys.stdin.buffer))
        except Refused as e:
            log(f"refused: {e}")
            log("nothing changed; the current release is still serving")
            return 2
        except subprocess.CalledProcessError as e:
            log(f"failed: {' '.join(e.cmd[1:])} exited {e.returncode}")
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
