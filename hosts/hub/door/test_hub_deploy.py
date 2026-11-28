"""Tests for hub-deploy's policy. Run in the Nix build (door/default.nix), so the
system doesn't build if one fails; locally: `python3 -m unittest` in this dir.

testdata/ holds snapshots of the real apps' compose files: they must pass. Every
refusal the policy promises is one mutation of them that must fail. The config
side runs the real `docker compose config`, so these test what compose will do.
"""

import json
import os
import subprocess
import tempfile
import unittest
from unittest import mock

import yaml

import hub_deploy as hd
from hub_deploy import Refused

DOCKER = os.environ.get("DOCKER", "docker")
HERE = os.path.dirname(os.path.abspath(__file__))

HOSTS = {
    "studentbase": ["studentbase.app", "www.studentbase.app", "api.studentbase.app"],
    "life": ["life.waqasali.dev"],
    "woodshed": ["woodshed.waqasali.dev"],
    "freshrss": ["read.waqasali.dev"],
}


def fixture(app):
    with open(os.path.join(HERE, "testdata", f"{app}.yml")) as f:
        # What CI does before sending it.
        return f.read().replace("${IMAGE_TAG}", "sha-abc").replace("${PRE_DEPLOY_IMAGE_TAG}", "sha-abc-migrate")


def check(text, app, env="X=1\n"):
    """The whole policy, as hub-deploy runs it, in a throwaway /srv/<app>."""
    hd.check_raw(text, app)
    with tempfile.TemporaryDirectory() as srv:
        app_dir = os.path.join(srv, app)
        os.makedirs(os.path.join(app_dir, "data"))
        with open(os.path.join(app_dir, "compose.yml"), "w") as f:
            f.write(text)
        with open(os.path.join(app_dir, ".env"), "w") as f:
            f.write(env)
        hd.check_env(env)
        result = subprocess.run(
            [DOCKER, "compose", "--project-name", app, "--project-directory", app_dir,
             "-f", os.path.join(app_dir, "compose.yml"), "--profile", "*", "config", "--format", "json"],
            env={"PATH": os.environ.get("PATH", ""), "HOME": os.environ.get("HOME", srv)}, capture_output=True, text=True,
        )
        if result.returncode != 0:
            raise Refused(f"compose config failed: {result.stderr}")
        binds = hd.check_config(json.loads(result.stdout), app, HOSTS[app], app_dir)
        hd.check_binds(binds, os.path.join(app_dir, "data"), [])
        return binds


def mutate(app, fn):
    """The fixture with fn(doc) applied."""
    doc = yaml.safe_load(fixture(app))
    fn(doc)
    return yaml.safe_dump(doc, sort_keys=False)


def web(doc):
    return doc["services"]["web"]


class RealAppsPass(unittest.TestCase):
    def test_each_app(self):
        for app in HOSTS:
            with self.subTest(app=app):
                check(fixture(app), app)


class Refusals(unittest.TestCase):
    def refused(self, text, app="life", pattern=None, env="X=1\n"):
        with self.assertRaises(Refused) as ctx:
            check(text, app, env)
        if pattern:
            self.assertRegex(str(ctx.exception), pattern)

    def service_key(self, key, value, pattern=None):
        self.refused(mutate("life", lambda d: web(d).__setitem__(key, value)), pattern=pattern or key)

    # Escapes from the container.
    def test_privileged(self):
        self.service_key("privileged", True)

    def test_host_namespaces(self):
        for key in ("network_mode", "pid", "ipc", "userns_mode"):
            with self.subTest(key=key):
                self.service_key(key, "host")

    def test_cap_add(self):
        self.service_key("cap_add", ["SYS_ADMIN"])

    def test_devices(self):
        self.service_key("devices", ["/dev/sda:/dev/sda"])

    def test_security_opt_weakened(self):
        self.service_key("security_opt", ["seccomp:unconfined"], "security_opt")

    def test_security_opt_missing(self):
        self.refused(mutate("life", lambda d: web(d).pop("security_opt")), pattern="security_opt")

    def test_ports(self):
        self.service_key("ports", ["8080:3000"])

    def test_build(self):
        self.service_key("build", ".")

    def test_container_name(self):
        self.service_key("container_name", "studentbase-web-1")

    def test_volumes_from(self):
        self.service_key("volumes_from", ["platform-traefik-1"])

    def test_unknown_key(self):
        self.service_key("label_file", "/etc/shadow")

    # Mounts.
    def test_docker_socket(self):
        self.refused(mutate("life", lambda d: web(d)["volumes"].append("/var/run/docker.sock:/sock")), pattern="outside")

    def test_host_path(self):
        self.refused(mutate("life", lambda d: web(d)["volumes"].append("/etc:/host-etc:ro")), pattern="outside")

    def test_dotdot(self):
        self.refused(mutate("life", lambda d: web(d)["volumes"].append("./data/../../studentbase/data:/x")),
                     pattern="outside")

    def test_env_bind(self):
        self.refused(mutate("life", lambda d: web(d)["volumes"].append("./.env:/x")), pattern="outside")

    def test_nested_binds(self):
        def fn(d):
            d["services"]["other"] = dict(web(d), labels=[], volumes=["./data/x:/x"])
        self.refused(mutate("life", fn), pattern="nest")

    def test_symlink_in_data(self):
        with tempfile.TemporaryDirectory() as srv:
            data = os.path.join(srv, "data")
            os.mkdir(data)
            os.symlink("/", os.path.join(data, "x"))
            with self.assertRaisesRegex(Refused, "symlink"):
                hd.check_binds([os.path.join(data, "x")], data, [])

    def test_nests_with_running_release(self):
        with tempfile.TemporaryDirectory() as srv:
            data = os.path.join(srv, "data")
            with self.assertRaisesRegex(Refused, "nest"):
                hd.check_binds([os.path.join(data, "x")], data, [data])

    def test_bind_propagation(self):
        def fn(d):
            web(d)["volumes"] = [{"type": "bind", "source": "./data", "target": "/app/state",
                                  "bind": {"propagation": "rshared"}}]
        self.refused(mutate("life", fn), pattern="bind options")

    # Volumes and networks that belong to someone else.
    def test_volume_renamed(self):
        self.refused(mutate("life", lambda d: d["volumes"].__setitem__("audio", {"name": "platform_acme"})),
                     pattern="volume audio")

    def test_volume_external(self):
        self.refused(mutate("life", lambda d: d["volumes"].__setitem__("audio", {"external": True})),
                     pattern="volume audio")

    def test_volume_driver_opts(self):
        opts = {"driver_opts": {"type": "none", "o": "bind", "device": "/"}}
        self.refused(mutate("life", lambda d: d["volumes"].__setitem__("audio", opts)), pattern="volume audio")

    def test_socket_proxy_network(self):
        def fn(d):
            d["networks"]["socket-proxy"] = {"external": True}
            web(d)["networks"].append("socket-proxy")
        self.refused(mutate("life", fn), pattern="external network")

    def test_socket_proxy_service_name(self):
        self.refused(mutate("life", lambda d: d["services"].__setitem__("socket-proxy", d["services"].pop("web"))),
                     pattern="reserved")

    def test_socket_proxy_alias(self):
        def fn(d):
            web(d)["networks"] = {"edge": {"aliases": ["socket-proxy"]}}
        self.refused(mutate("life", fn), pattern="reserved")

    def test_network_renamed(self):
        def fn(d):
            d["networks"]["mine"] = {"name": "studentbase_default"}
            web(d)["networks"].append("mine")
        self.refused(mutate("life", fn), pattern="name")

    # Files compose would read.
    def test_env_file_elsewhere(self):
        self.service_key("env_file", "/etc/shadow", "env_file")

    def test_include(self):
        self.refused("include: [/etc/other.yml]\n" + fixture("life"), pattern="include")

    def test_extends(self):
        self.service_key("extends", {"file": "/srv/studentbase/compose.yml", "service": "web"})

    def test_duplicate_keys(self):
        text = fixture("life").replace("    env_file: .env\n", "    env_file: .env\n    env_file: .env\n", 1)
        self.refused(text, pattern="duplicate")

    def test_name_mismatch(self):
        self.refused(mutate("life", lambda d: d.__setitem__("name", "studentbase")), pattern="name")

    def test_compose_settings_in_secrets(self):
        self.refused(fixture("life"), env="COMPOSE_PROFILES=*\n", pattern="COMPOSE_PROFILES")

    # Traefik: other apps' traffic, and things Traefik can reach.
    def label(self, label, pattern=None):
        self.refused(mutate("life", lambda d: web(d)["labels"].append(label)), pattern=pattern)

    def test_other_apps_host(self):
        self.label("traefik.http.routers.life-x.rule=Host(`studentbase.app`)", "studentbase.app")

    def test_host_free_rule(self):
        self.label("traefik.http.routers.life-x.rule=PathPrefix(`/`)", "must start with Host")

    def test_or_after_and(self):
        self.label("traefik.http.routers.life-x.rule=Host(`life.waqasali.dev`) && Path(`/a`) || PathPrefix(`/`)",
                   "inside parentheses")

    def test_hostregexp(self):
        self.label("traefik.http.routers.life-x.rule=HostRegexp(`.+`)", "must start with Host")

    def test_other_apps_router_name(self):
        self.label("traefik.http.routers.studentbase-web.rule=Host(`life.waqasali.dev`)", "named life")

    def test_route_to_other_service(self):
        self.label("traefik.http.routers.life.service=dozzle@docker", "own services")

    def test_route_to_internal(self):
        self.label("traefik.http.routers.life.service=api@internal", "own services")

    def test_server_url(self):
        self.label("traefik.http.services.life.loadbalancer.server.url=http://socket-proxy:2375", "not allowed")

    def test_forwardauth(self):
        self.label("traefik.http.middlewares.life-a.forwardauth.address=http://socket-proxy:2375", "middleware type")

    def test_tcp_router(self):
        self.label("traefik.tcp.routers.life.rule=HostSNI(`*`)", "not allowed")

    def test_other_label(self):
        self.label("com.docker.compose.project=studentbase", "not allowed")

    def test_entrypoints(self):
        self.label("traefik.http.routers.life.entrypoints=internal", "not allowed")


class Allowed(unittest.TestCase):
    def test_rules(self):
        hosts = ["a.example", "b.example"]
        for rule in [
            "Host(`a.example`)",
            "Host(`a.example`) || Host(`b.example`)",
            "(Host(`a.example`) || Host(`b.example`)) && PathPrefix(`/api`)",
            "Host(`a.example`) && (Path(`/x`) || Path(`/y`))",
            "Host(`a.example`) && !PathPrefix(`/admin`)",
        ]:
            with self.subTest(rule=rule):
                hd.check_rule(rule, hosts)

    def test_file_middleware(self):
        check(mutate("life", lambda d: web(d)["labels"].append("traefik.http.routers.life.middlewares=admin-auth@file")),
              "life")


class Images(unittest.TestCase):
    def inspect(self, image):
        deploy = hd.Deploy({"srv": "/srv", "docker": "docker", "dockerConfig": "/x"}, "life", spec={})
        result = subprocess.CompletedProcess([], 0, stdout=json.dumps([image]))
        with mock.patch.object(hd.subprocess, "run", return_value=result):
            deploy.check_images({"services": {"web": {"image": "example:latest"}}})

    def test_traefik_image_label(self):
        image = {"Config": {"Labels": {"traefik.http.routers.studentbase.rule": "Host(`studentbase.app`)"}}}
        with self.assertRaisesRegex(Refused, "image label"):
            self.inspect(image)

    def test_other_image_metadata(self):
        for image in [
            {},
            {"Config": {"Labels": None}},
            {"Config": {"Labels": {"org.opencontainers.image.source": "example"}}},
        ]:
            with self.subTest(image=image):
                self.inspect(image)


class Bundle(unittest.TestCase):
    def tar(self, entries):
        import io
        import tarfile
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w") as tar:
            for name, content, kind in entries:
                info = tarfile.TarInfo(name)
                if kind == "link":
                    info.type, info.linkname = tarfile.SYMTYPE, content
                else:
                    info.size = len(content)
                tar.addfile(info, io.BytesIO(content) if kind != "link" else None)
        buf.seek(0)
        return buf

    def test_ok(self):
        files = hd.read_bundle(self.tar([("compose.yml", b"name: x\n", "file"),
                                         ("secrets.enc.env", b"A=b\n", "file")]))
        self.assertEqual(set(files), {"compose.yml", "secrets.enc.env"})

    def test_refused(self):
        for entries in (
            [("compose.yml", "/etc/shadow", "link")],
            [("compose.yml", b"x", "file"), ("../../etc/cron.d/x", b"x", "file")],
            [("compose.yml", b"x", "file"), ("compose.yml", b"y", "file")],
            [("secrets.enc.env", b"x", "file")],
        ):
            with self.subTest(entries=[e[0] for e in entries]):
                with self.assertRaises(Refused):
                    hd.read_bundle(self.tar(entries))


class Restore(unittest.TestCase):
    def snap(self, id, time, *paths):
        return {"id": id, "short_id": id, "time": time, "paths": list(paths)}

    def test_newest_snapshot_holding_each_app(self):
        snapshots = [
            # The old box: one snapshot per directory, nightly.
            self.snap("old-life", "2026-11-27T03:01:02.123456789+08:00", "/srv/life/data"),
            self.snap("old-sb", "2026-11-27T03:05:00.5Z", "/srv/studentbase/data"),
            self.snap("old-pg", "2026-11-27T03:06:00Z", "/srv/platform/backup/pg-dumps"),
            # The NixOS box: everything at once, hourly. Newer, but without studentbase.
            self.snap("new", "2026-11-28T10:00:00.000000001Z", "/srv/life/data", "/srv/life/.release"),
        ]
        picks = hd.pick_restores(snapshots, ["life", "studentbase", "woodshed"])
        self.assertEqual({a: s["id"] for a, s in picks.items()}, {"life": "new", "studentbase": "old-sb"})

    def test_timezones_compare_as_instants(self):
        early = self.snap("a", "2026-11-27T10:00:00+08:00", "/srv/x/data")  # 02:00Z
        late = self.snap("b", "2026-11-27T03:00:00Z", "/srv/x/data")
        self.assertEqual(hd.pick_restores([late, early], ["x"])["x"]["id"], "b")


class Retire(unittest.TestCase):
    cfg = {"apps": {"life": {}}, "srv": "/nonexistent", "docker": "docker", "dockerConfig": "/x"}

    def test_still_registered(self):
        with self.assertRaisesRegex(Refused, "still in apps.nix"):
            hd.retire(self.cfg, "life")

    def test_not_an_app(self):
        for name in ("platform", "../etc", ".retired", "", "-x"):
            with self.subTest(name=name), self.assertRaisesRegex(Refused, "not an app name"):
                hd.retire(self.cfg, name)

    def test_nothing_there(self):
        with self.assertRaisesRegex(Refused, "nothing to retire"):
            hd.retire(self.cfg, "gone")


if __name__ == "__main__":
    unittest.main()
