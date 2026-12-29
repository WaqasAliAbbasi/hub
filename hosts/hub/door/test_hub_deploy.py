"""Tests for hub-deploy's door. Run in the Nix build (door/default.nix), so the
system doesn't build if one fails; locally: `python3 -m unittest` in this dir.

testdata/ holds the real apps' hub.yml files: they must pass, and the compose
file the door writes from each must be one the real `docker compose config`
accepts and reads as intended. Every refusal is one mutation of them that must fail.
"""

import itertools
import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from unittest import mock

import yaml

import hub_deploy as hd
from hub_deploy import Refused

DOCKER = os.environ.get("DOCKER", "docker")
HERE = os.path.dirname(os.path.abspath(__file__))

SPECS = {
    "studentbase": {"hosts": ["studentbase.app", "www.studentbase.app", "api.studentbase.app"],
                    "preDeploy": "migrate", "images": ["ghcr.io/waqasaliabbasi/studentbase"]},
    "life": {"hosts": ["life.waqasali.dev"], "images": ["ghcr.io/waqasaliabbasi/life"]},
    "woodshed": {"hosts": ["woodshed.waqasali.dev"], "images": ["ghcr.io/waqasaliabbasi/woodshed"]},
    "freshrss": {"hosts": ["read.waqasali.dev"], "images": ["ghcr.io/waqasaliabbasi/freshrss"]},
    "warden": {"hosts": ["warden.waqasali.dev"], "images": ["ghcr.io/waqasaliabbasi/warden"]},
    "mailbox": {"hosts": ["mailbox.waqasali.dev"], "images": ["ghcr.io/waqasaliabbasi/mailbox"]},
}


def fixture(app):
    with open(os.path.join(HERE, "testdata", f"{app}.yml")) as f:
        # What CI does before sending it.
        return f.read().replace("${IMAGE_TAG}", "sha-abc").replace("${PRE_DEPLOY_IMAGE_TAG}", "sha-abc-migrate")


def parse(text, app="life"):
    return hd.parse_manifest(text, app, SPECS[app])


def compose_config(manifest, app, up_only=False):
    """The compose file the door writes for manifest, as `docker compose` reads it,
    with the throwaway /srv it was written in shown as /srv."""
    with tempfile.TemporaryDirectory() as srv:
        app_dir = os.path.join(srv, app)
        os.makedirs(os.path.join(app_dir, "data"))
        path = os.path.join(app_dir, "compose.yml")
        compose = hd.render_compose(manifest, app, SPECS[app], app_dir)
        with open(path, "w") as f:
            yaml.safe_dump(compose, f, sort_keys=False)
        with open(os.path.join(app_dir, hd.SECRETS_FILE), "w") as f:
            f.write("SECRET=1\n")
        result = subprocess.run(
            [DOCKER, "compose", "--project-name", app, "--project-directory", app_dir, "-f", path,
             *([] if up_only else ["--profile", "*"]), "config", "--format", "json"],
            env={"PATH": os.environ.get("PATH", ""), "HOME": os.environ.get("HOME", srv)},
            capture_output=True, text=True,
        )
        if result.returncode != 0:
            raise AssertionError(f"compose config failed: {result.stderr}")
        return json.loads(result.stdout.replace(srv, "/srv"))


def render(app, text=None):
    manifest = parse(fixture(app) if text is None else text, app)
    return manifest, compose_config(manifest, app)


def mutate(fn, app="life"):
    """The fixture with fn(doc) applied."""
    doc = yaml.safe_load(fixture(app))
    fn(doc)
    return yaml.safe_dump(doc, sort_keys=False)


def web(doc):
    return doc["services"]["web"]


class RealApps(unittest.TestCase):
    def test_each_app_renders_valid_compose(self):
        for app in SPECS:
            with self.subTest(app=app):
                manifest, config = render(app)
                for name, svc in config["services"].items():
                    self.assertEqual(svc["security_opt"], ["no-new-privileges:true"])
                    self.assertEqual(svc["pids_limit"], hd.DEFAULT_PIDS_LIMIT)
                    self.assertNotIn("labels", svc)
                    self.assertNotIn("ports", svc)
                    self.assertEqual(set(svc["networks"]) - {"default", "edge"}, set())
                    self.assertEqual("edge" in svc["networks"], bool(manifest[name]["routes"]))
                if "edge" in config.get("networks", {}):
                    # The app's own network to Traefik, never one shared with other apps:
                    # on a shared one, a service named `postgres` would answer for
                    # another app's `postgres`.
                    self.assertEqual(config["networks"]["edge"]["name"], f"edge-{app}")
                    self.assertTrue(config["networks"]["edge"]["external"])

    def test_studentbase(self):
        manifest, config = render("studentbase")
        svcs = config["services"]
        self.assertEqual(svcs["web"]["networks"]["edge"]["aliases"], ["studentbase--web"])
        self.assertNotIn("edge", svcs["postgres"]["networks"])
        self.assertEqual(svcs["migrate"]["profiles"], ["pre-deploy"])
        self.assertEqual(svcs["migrate"]["restart"], "no")
        self.assertEqual(svcs["web"]["depends_on"]["postgres"]["condition"], "service_healthy")
        [mount] = svcs["postgres"]["volumes"]
        self.assertEqual((mount["type"], mount["source"], mount["target"]),
                         ("bind", "/srv/studentbase/data/postgres", "/var/lib/postgresql/data"))
        # compose config reads env_file into environment.
        self.assertEqual(svcs["web"]["environment"]["SECRET"], "1")
        self.assertNotIn("SECRET", svcs["redis"].get("environment") or {})
        # `up -d` doesn't start the pre-deploy service.
        self.assertNotIn("migrate", compose_config(manifest, "studentbase", up_only=True)["services"])

        routes = hd.render_routes(manifest, "studentbase")["http"]
        self.assertEqual(routes["routers"]["studentbase--web--0"], {
            "rule": "Host(`api.studentbase.app`)", "entryPoints": ["websecure"],
            "tls": {"certResolver": "le"}, "service": "studentbase--web--8080", "priority": 100,
        })
        self.assertEqual(routes["routers"]["studentbase--web--1"]["rule"],
                         "Host(`studentbase.app`) || Host(`www.studentbase.app`)")
        self.assertEqual(routes["services"]["studentbase--web--3000"],
                         {"loadBalancer": {"servers": [{"url": "http://studentbase--web:3000"}]}})

    def test_life_volume_and_data(self):
        _, config = render("life")
        mounts = {m["target"]: m for m in config["services"]["web"]["volumes"]}
        self.assertEqual(mounts["/app/state"]["source"], "/srv/life/data")
        self.assertEqual(mounts["/app/audio"]["type"], "volume")
        # The same volume the old compose file made, so the podcasts survive.
        self.assertEqual(config["volumes"]["audio"]["name"], "life_audio")
        self.assertEqual(config["services"]["web"]["environment"]["PORT"], "3000")

    def test_dollars_are_literal(self):
        text = mutate(lambda d: web(d)["environment"].update(X="${HOME}", Y="$$a"))
        _, config = render("life", text)
        env = config["services"]["web"]["environment"]
        # Not interpolated: config writes a literal `$` back out escaped, as `$$`.
        self.assertEqual((env["X"], env["Y"]), ("$${HOME}", "$$$$a"))

    def test_path(self):
        text = mutate(lambda d: web(d)["routes"].append(
            {"hosts": ["life.waqasali.dev"], "port": 9000, "path": "/admin"}))
        router = hd.render_routes(parse(text), "life")["http"]["routers"]["life--web--1"]
        self.assertEqual(router["rule"], "(Host(`life.waqasali.dev`)) && PathPrefix(`/admin`)")
        self.assertNotIn("middlewares", router)

    def test_no_routes(self):
        text = mutate(lambda d: web(d).pop("routes"))
        manifest, config = render("life", text)
        self.assertIsNone(hd.render_routes(manifest, "life"))
        self.assertEqual(list(config["networks"]), ["default"])


class Refusals(unittest.TestCase):
    def refused(self, text, pattern, app="life"):
        with self.assertRaisesRegex(Refused, pattern):
            parse(text, app)

    def test_compose_keys(self):
        # Everything that would escape the container or reach outside the app:
        # hub.yml has no way to say any of it.
        for key, value in [
            ("privileged", True), ("network_mode", "host"), ("pid", "host"), ("ipc", "host"),
            ("userns_mode", "host"), ("cap_add", ["SYS_ADMIN"]), ("devices", ["/dev/sda"]),
            ("security_opt", ["seccomp:unconfined"]), ("ports", ["8080:3000"]), ("build", "."),
            ("container_name", "x"), ("volumes_from", ["platform-traefik-1"]), ("labels", ["a=b"]),
            ("networks", ["socket-proxy"]), ("env_file", "/etc/shadow"), ("label_file", "/etc/shadow"),
            ("extends", {"file": "/srv/studentbase/compose.yml", "service": "web"}),
            ("profiles", ["x"]), ("hostname", "socket-proxy"), ("x-anything", 1),
        ]:
            with self.subTest(key=key):
                self.refused(mutate(lambda d: web(d).__setitem__(key, value)), f"`{key}` is not allowed")

    def test_top_level_keys(self):
        for key in ("include", "networks", "volumes", "x-common"):
            with self.subTest(key=key):
                self.refused(mutate(lambda d: d.__setitem__(key, {})), f"`{key}` is not allowed")

    def test_name_mismatch(self):
        self.refused(mutate(lambda d: d.__setitem__("name", "studentbase")), "must be 'life'")

    def test_other_apps_host(self):
        self.refused(mutate(lambda d: web(d)["routes"][0].__setitem__("hosts", ["studentbase.app"])),
                     "not one of this app's hostnames")

    def test_rule_injection(self):
        for path in ["/x`) || PathPrefix(`/", "x", "/a b", "/${x}"]:
            with self.subTest(path=path):
                self.refused(mutate(lambda d: web(d)["routes"][0].__setitem__("path", path)), "path")

    def test_route_keys(self):
        for key, value in [("url", "http://socket-proxy:2375"), ("service", "api@internal"),
                           ("entryPoints", ["internal"]), ("rule", "HostRegexp(`.+`)"),
                           ("middlewares", ["dozzle@docker"])]:
            with self.subTest(key=key):
                self.refused(mutate(lambda d: web(d)["routes"][0].__setitem__(key, value)), f"`{key}`")

    def test_data_outside(self):
        for rel in ["..", "../studentbase", "/etc", "x/../..", ".hidden", "a//b", ""]:
            with self.subTest(rel=rel):
                self.refused(mutate(lambda d: web(d)["data"].__setitem__("/x", rel)), "under ./data")

    def test_bad_targets(self):
        for target in ["relative", "/a/../b", "/a//b"]:
            with self.subTest(target=target):
                self.refused(mutate(lambda d: web(d)["data"].__setitem__(target, "x")), "absolute path")

    def test_mounted_twice(self):
        self.refused(mutate(lambda d: web(d)["volumes"].__setitem__("/app/state", "other")), "mounted twice")

    def test_volume_name(self):
        for name in ["platform_acme", "/", "a--b", "Audio"]:
            with self.subTest(name=name):
                self.refused(mutate(lambda d: web(d)["volumes"].__setitem__("/app/audio", name)), "not allowed")

    def test_service_names(self):
        for name, pattern in [("a--b", "not allowed"), ("Web", "not allowed"), ("-x", "not allowed"),
                              ("socket-proxy", "reserved"), ("traefik", "reserved")]:
            with self.subTest(name=name):
                self.refused(mutate(lambda d: d["services"].__setitem__(name, d["services"].pop("web"))), pattern)

    def test_unsubstituted_image(self):
        self.refused(fixture("life").replace("life:sha-abc", "life:${IMAGE_TAG}"), "image")

    def test_other_apps_image(self):
        # The box's GHCR credential reads every private package; an app gets only its own.
        for image in ["ghcr.io/waqasaliabbasi/studentbase:sha-abc",
                      "ghcr.io/waqasaliabbasi/studentbase@sha256:" + "a" * 64,
                      "ghcr.io/waqasaliabbasi/life-other:sha-abc",
                      "ghcr.io/someone-else/private:1",
                      "GHCR.IO/waqasaliabbasi/life:sha-abc",
                      "ghcr.io:443/waqasaliabbasi/life:sha-abc"]:
            with self.subTest(image=image):
                self.refused(mutate(lambda d: web(d).__setitem__("image", image)), "image")

    def test_image_needs_tag_or_digest(self):
        # A bare name or an id can resolve to an image already on the box, another app's
        # included, by its id rather than its name.
        for image in ["redis", "abc123def456", "sha256:" + "a" * 64]:
            with self.subTest(image=image):
                self.refused(mutate(lambda d: web(d).__setitem__("image", image)), "image")

    def test_public_images(self):
        for image in ["redis:8-alpine", "docker.io/library/postgres:17", "quay.io/x/y:1",
                      "postgres@sha256:" + "a" * 64, "localhost:5000/x:1"]:
            with self.subTest(image=image):
                parse(mutate(lambda d: web(d).__setitem__("image", image)))

    def test_mem_limit_required(self):
        self.refused(mutate(lambda d: web(d).pop("mem_limit")), "`mem_limit` is required")

    def test_pids_limit(self):
        for value in (0, -1, 8193, "512", True, None):
            with self.subTest(value=value):
                self.refused(mutate(lambda d: web(d).update(pids_limit=value)), "pids_limit")
        _, config = render("life", mutate(lambda d: web(d).update(pids_limit=2048)))
        self.assertEqual(config["services"]["web"]["pids_limit"], 2048)

    def test_env(self):
        self.refused(mutate(lambda d: web(d)["environment"].__setitem__("A-B", "x")), "environment")
        self.refused(mutate(lambda d: web(d)["environment"].__setitem__("FLAG", True)), "quote it")

    def test_restart_unquoted_no(self):
        self.refused(mutate(lambda d: web(d).__setitem__("restart", False)), "quote it")

    def test_depends_on(self):
        self.refused(mutate(lambda d: web(d).__setitem__("depends_on", {"nope": "started"})), "isn't a service")
        self.refused(mutate(lambda d: web(d).__setitem__("depends_on", {"web": "ready"})), "must be one of")

    def test_duplicate_keys(self):
        text = fixture("life").replace("    secrets: true\n", "    secrets: true\n    secrets: true\n", 1)
        self.refused(text, "duplicate")

    def test_anchors(self):
        text = fixture("life").replace("  web:\n", "  web: &web\n", 1) + "  other: *web\n"
        self.refused(text, "anchors")

    def test_pre_deploy(self):
        self.refused(mutate(lambda d: d["services"].pop("migrate"), "studentbase"),
                     "no such service", "studentbase")
        self.refused(mutate(lambda d: d["services"]["migrate"].__setitem__(
            "routes", [{"hosts": ["studentbase.app"], "port": 1}]), "studentbase"), "can't have routes", "studentbase")


class Binds(unittest.TestCase):
    def test_nested_in_one_release(self):
        text = mutate(lambda d: d["services"].__setitem__("other", {
            "image": "x:1", "mem_limit": "1m", "data": {"/x": "x"}}))
        binds = hd.bind_sources(parse(text), "/srv/life/data")
        with self.assertRaisesRegex(Refused, "nest"):
            hd.check_binds(binds, "/srv/life/data", [])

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


def sealed(app):
    """An app's secrets.enc.env as FakeDeploy.decrypt reads it."""
    return f"HUB_APP=ENC[{app}]\nSECRET=ENC[1]\nsops_mac=ENC[x]\n"


class FakeDeploy(hd.Deploy):
    """The deploy with docker and sops replaced: records compose commands."""

    ANSWER_INTERVAL = 0
    ANSWER_TIMEOUT = 0.05

    def __init__(self, cfg, app, fail_on=None, answering=lambda: True, fail_times=99):
        super().__init__(cfg, app)
        self.calls, self.fail_on, self.answering, self.fail_times = [], fail_on, answering, fail_times

    def run(self, *args, capture=False):
        self.calls.append(args)
        if self.fail_on and self.fail_on in args and self.fail_times > 0:
            self.fail_times -= 1
            raise subprocess.CalledProcessError(1, ["docker", "compose", *args])
        return ""

    def decrypt(self, ciphertext):
        """sops, roughly: each `ENC[x]` value decrypts to x."""
        return re.sub(r"ENC\[(.*)\]", r"\1", ciphertext)

    def mounted_now(self):
        return []

    def answers(self, service, route):
        return self.answering()


class DeployFlow(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = self.tmp.name
        self.routes = os.path.join(root, "routes")
        os.mkdir(self.routes)
        self.cfg = {"apps": SPECS, "srv": os.path.join(root, "srv"), "routesDir": self.routes,
                    "dockerConfig": "/x", "docker": "docker", "dataUid": os.getuid(),
                    "dataGid": os.getgid()}
        os.mkdir(self.cfg["srv"])
        self.dir = os.path.join(self.cfg["srv"], "studentbase")
        self.files = {"hub.yml": fixture("studentbase"), "secrets.enc.env": sealed("studentbase")}

    def tearDown(self):
        self.tmp.cleanup()

    def read(self, *path):
        with open(os.path.join(*path)) as f:
            return f.read()

    def test_deploy(self):
        d = FakeDeploy(self.cfg, "studentbase")
        d.deploy(self.files)
        self.assertIn(("run", "--rm", "-T", "migrate"), d.calls)
        self.assertEqual(d.calls[-1][0], "up")
        self.assertEqual(yaml.safe_load(self.read(self.dir, "compose.yml"))["name"], "studentbase")
        self.assertEqual(self.read(self.dir, "secrets.env"), "HUB_APP=studentbase\nSECRET=1\nsops_mac=x\n")
        self.assertEqual(os.stat(os.path.join(self.dir, "secrets.env")).st_mode & 0o777, 0o600)
        self.assertEqual(sorted(os.listdir(self.dir)), [".release", "compose.yml", "data", "secrets.env"])
        self.assertEqual(sorted(os.listdir(os.path.join(self.dir, ".release"))),
                         ["deployed-at", "hub.yml", "secrets.enc.env"])
        self.assertEqual(os.listdir(self.routes), ["app-studentbase.yml"])
        routes = yaml.safe_load(self.read(self.routes, "app-studentbase.yml"))
        self.assertIn("studentbase--web--0", routes["http"]["routers"])

    def test_failed_migration_puts_everything_back(self):
        os.makedirs(self.dir)
        for name, content in (("compose.yml", "old\n"), ("secrets.env", "OLD=1\n")):
            with open(os.path.join(self.dir, name), "w") as f:
                f.write(content)
        with self.assertRaises(subprocess.CalledProcessError):
            FakeDeploy(self.cfg, "studentbase", fail_on="run").deploy(self.files)
        self.assertEqual(sorted(os.listdir(self.dir)), ["compose.yml", "data", "secrets.env"])
        self.assertEqual(self.read(self.dir, "secrets.env"), "OLD=1\n")
        self.assertEqual(self.read(self.dir, "compose.yml"), "old\n")
        self.assertEqual(os.listdir(self.routes), [])

    def deploy_over_old(self, **kwargs):
        """A deploy that fails once started, over a release that was running."""
        FakeDeploy(self.cfg, "studentbase").deploy(self.files)
        path = os.path.join(self.dir, "compose.yml")
        with open(path, "w") as f:
            f.write("old\n")
        release = self.read(self.dir, ".release", "deployed-at")
        d = FakeDeploy(self.cfg, "studentbase", **kwargs)
        with self.assertRaises(hd.Failed) as e:
            d.deploy(self.files)
        self.assertEqual(self.read(path), "old\n")
        self.assertEqual(sorted(os.listdir(self.dir)), [".release", "compose.yml", "data", "failed-release.log", "secrets.env"])
        self.assertEqual(os.stat(os.path.join(self.dir, "failed-release.log")).st_mode & 0o777, 0o600)
        self.assertEqual(self.read(self.dir, ".release", "deployed-at"), release)
        self.assertEqual([c[0] for c in d.calls if c[0] == "up"], ["up", "up"])
        return str(e.exception)

    def test_release_that_does_not_start_is_rolled_back(self):
        self.assertIn("previous release is running again", self.deploy_over_old(fail_on="up", fail_times=1))

    def test_release_that_does_not_answer_is_rolled_back(self):
        self.assertRegex(self.deploy_over_old(answering=lambda: False), "web:.* didn't answer.*running again")

    def test_release_that_keeps_crashing_is_rolled_back(self):
        # Up at one look, down at the next: `up --wait` calls that healthy.
        looks = itertools.cycle([True, False])
        self.assertIn("steadily", self.deploy_over_old(answering=lambda: next(looks)))

    def test_rollback_that_fails_says_so(self):
        self.assertIn("may be down", self.deploy_over_old(fail_on="up"))

    def test_rollback_without_logs(self):
        real = FakeDeploy.run

        def run(d, *args, **kwargs):
            if args[0] == "logs":
                raise subprocess.CalledProcessError(1, ["docker", "compose", *args])
            return real(d, *args, **kwargs)
        with mock.patch.object(FakeDeploy, "run", run), mock.patch.object(hd, "FAILED_LOG", "x"):
            FakeDeploy(self.cfg, "studentbase").deploy(self.files)
            d = FakeDeploy(self.cfg, "studentbase", answering=lambda: False)
            with self.assertRaisesRegex(hd.Failed, "running again"):
                d.deploy(self.files)

    def test_first_release_has_nothing_to_go_back_to(self):
        with self.assertRaisesRegex(hd.Failed, "no previous release"):
            FakeDeploy(self.cfg, "studentbase", fail_on="up").deploy(self.files)

    def test_alerts(self):
        def run(error):
            def fn():
                raise error
            cfg = {**self.cfg, "lockDir": os.path.join(self.tmp.name, "lock"), "alert": "hub-alert"}
            with mock.patch.object(hd.subprocess, "run") as sent:
                return hd.with_lock(cfg, "life", fn), [c.args[0] for c in sent.call_args_list]
        self.assertEqual(run(hd.Failed("no"))[0], 1)
        for error in (hd.Failed("no"), Refused("no"), subprocess.CalledProcessError(1, ["docker", "pull"])):
            with self.subTest(error=error):
                _, sent = run(error)
                self.assertEqual(len(sent), 1)
                self.assertEqual(sent[0][0], "hub-alert")
                self.assertIn("life", sent[0][1])

    def test_failed_alert_changes_nothing(self):
        hd.alert({"alert": "/nonexistent"}, "t", "m")

    def test_secrets_missing(self):
        with self.assertRaisesRegex(Refused, "no secrets.enc.env"):
            FakeDeploy(self.cfg, "studentbase").deploy({"hub.yml": self.files["hub.yml"]})

    def test_routes_removed(self):
        with open(os.path.join(self.routes, "app-life.yml"), "w") as f:
            f.write("old\n")
        text = mutate(lambda d: web(d).pop("routes"))
        FakeDeploy(self.cfg, "life").deploy({"hub.yml": text, "secrets.enc.env": sealed("life")})
        self.assertEqual(os.listdir(self.routes), [])

    def test_another_apps_secrets(self):
        # Every app's secrets decrypt with the hub key: the door must not hand
        # studentbase's to life's containers because life's CI sent them.
        for secrets, error in (
            (sealed("life"), "belongs to life .*not studentbase"),
            ("SECRET=ENC[1]\n", "has no HUB_APP"),
            ("HUB_APP=studentbase\nSECRET=ENC[1]\n", "once, encrypted"),
            (sealed("life") + "HUB_APP=ENC[studentbase]\n", "once, encrypted"),
        ):
            with self.subTest(secrets=secrets):
                with self.assertRaisesRegex(Refused, error):
                    FakeDeploy(self.cfg, "studentbase").deploy({**self.files, "secrets.enc.env": secrets})
                # Refused before anything was written.
                self.assertFalse(os.path.exists(os.path.join(self.dir, "secrets.env")))
                self.assertEqual(os.listdir(self.routes), [])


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
        files = hd.read_bundle(self.tar([("hub.yml", b"name: x\n", "file"),
                                         ("secrets.enc.env", b"A=b\n", "file")]))
        self.assertEqual(set(files), {"hub.yml", "secrets.enc.env"})

    def test_refused(self):
        for entries in (
            [("hub.yml", "/etc/shadow", "link")],
            [("hub.yml", b"x", "file"), ("./compose.yml", b"x", "file")], [("hub.yml", b"x", "file"), ("../../etc/cron.d/x", b"x", "file")],
            [("hub.yml", b"x", "file"), ("hub.yml", b"y", "file")],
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
            self.snap("both", "2026-11-27T03:01:02.123456789+08:00", "/srv/life/data", "/srv/studentbase/data"),
            self.snap("dumps", "2026-11-27T03:06:00Z", "/srv/platform/backup/pg-dumps"),
            # Newer, but without studentbase.
            self.snap("life", "2026-11-28T10:00:00.000000001Z", "/srv/life/data", "/srv/life/.release"),
        ]
        picks = hd.pick_restores(snapshots, ["life", "studentbase", "woodshed"])
        self.assertEqual({a: s["id"] for a, s in picks.items()}, {"life": "life", "studentbase": "both"})

    def test_timezones_compare_as_instants(self):
        early = self.snap("a", "2026-11-27T10:00:00+08:00", "/srv/x/data")  # 02:00Z
        late = self.snap("b", "2026-11-27T03:00:00Z", "/srv/x/data")
        self.assertEqual(hd.pick_restores([late, early], ["x"])["x"]["id"], "b")


class PostgresDump(unittest.TestCase):
    def test_which_images_are_postgres(self):
        for image in ("postgres:17", "docker.io/library/postgres:17-alpine", "postgres:17@sha256:" + "a" * 64):
            with self.subTest(image=image):
                self.assertTrue(hd.is_postgres(image))
        for image in ("postgres@sha256:" + "a" * 64, "ghcr.io/x/postgres-exporter:1", "redis:8", "localhost:5000/x:1"):
            with self.subTest(image=image):
                self.assertFalse(hd.is_postgres(image))

    def test_studentbase(self):
        manifest = hd.parse_manifest(fixture("studentbase"), "studentbase", SPECS["studentbase"])
        self.assertEqual(hd.postgres_services(manifest), ["postgres"])
        self.assertEqual(hd.pg_dump_dir({"srv": "/srv"}, "studentbase", "postgres"),
                         "/srv/platform/backup/pg-dumps/studentbase-postgres-1")

    def test_only_the_bootstrap_role_is_dropped(self):
        dump = [b"CREATE ROLE other;\n", b"CREATE ROLE prisma;\n", b"ALTER ROLE prisma WITH SUPERUSER;\n",
                b"CREATE ROLE prisma;\n"]
        self.assertEqual(list(hd.without_bootstrap_role(dump, "prisma")),
                         [b"CREATE ROLE other;\n", b"ALTER ROLE prisma WITH SUPERUSER;\n", b"CREATE ROLE prisma;\n"])

    def test_quoted_role(self):
        dump = [b'CREATE ROLE "App";\n', b"CREATE ROLE app;\n"]
        self.assertEqual(list(hd.without_bootstrap_role(dump, "App")), [b"CREATE ROLE app;\n"])


class SqliteRestore(unittest.TestCase):
    def setUp(self):
        self.srv = os.path.realpath(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.srv)
        self.cfg = {"srv": self.srv}
        self.data = os.path.join(self.srv, "life", "data")
        self.copies = os.path.join(self.srv, hd.SQLITE_COPIES, "life", "data")
        os.makedirs(os.path.join(self.data, "sub"))
        os.makedirs(os.path.join(self.copies, "sub"))

    def write(self, path, content, mode=0o644):
        with open(path, "w") as f:
            f.write(content)
        os.chmod(path, mode)

    def read(self, path):
        with open(path) as f:
            return f.read()

    def test_copy_replaces_the_live_files(self):
        db = os.path.join(self.data, "sub", "life.db")
        self.write(db, "torn", 0o640)
        self.write(db + "-wal", "wal")
        self.write(db + "-shm", "shm")
        self.write(os.path.join(self.copies, "sub", "life.db"), "consistent")
        hd.restore_sqlite(self.cfg, "life")
        self.assertEqual(self.read(db), "consistent")
        self.assertEqual(os.stat(db).st_mode & 0o7777, 0o640)
        self.assertFalse(os.path.lexists(db + "-wal"))
        self.assertFalse(os.path.lexists(db + "-shm"))
        self.assertEqual(sorted(os.listdir(os.path.join(self.data, "sub"))), ["life.db"])

    def test_never_through_a_symlink(self):
        outside = os.path.join(self.srv, "outside")
        os.makedirs(outside)
        self.write(os.path.join(outside, "x.db"), "victim")
        os.symlink(os.path.join(outside, "x.db"), os.path.join(self.data, "x.db"))
        os.symlink(outside, os.path.join(self.data, "link"))
        os.makedirs(os.path.join(self.copies, "link"))
        self.write(os.path.join(self.copies, "x.db"), "copy")
        self.write(os.path.join(self.copies, "link", "x.db"), "copy")
        hd.restore_sqlite(self.cfg, "life")
        self.assertEqual(self.read(os.path.join(outside, "x.db")), "victim")
        self.assertEqual(os.listdir(outside), ["x.db"])

    def test_no_copies_in_an_older_snapshot(self):
        shutil.rmtree(os.path.join(self.srv, "platform"))
        self.write(os.path.join(self.data, "life.db"), "as copied")
        hd.restore_sqlite(self.cfg, "life")
        self.assertEqual(self.read(os.path.join(self.data, "life.db")), "as copied")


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
