"""The parts of the Harbor adapter that need no VM and no stand-in. What reads the task's files needs what Harbor brings."""

import base64
import contextlib
import copy
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "python"))
from gaara_sh import _harbor_cache as cache  # noqa: E402
from gaara_sh import _harbor_images as images  # noqa: E402
from gaara_sh import _harbor_services as services  # noqa: E402
from gaara_sh.client import GaaraError  # noqa: E402

try:
    from gaara_sh import _harbor_files as files
except ImportError:
    files = None

SECRET, OTHER = "test-secret", "other-secret"


def basic(password, user="me"):
    return base64.b64encode(f"{user}:{password}".encode()).decode()


class Folder(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(prefix="gh-", dir="/tmp")
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()

    def write(self, name, text):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        return path


class Images(Folder):
    def test_variables_are_filled_in_as_docker_does(self):
        values = {"A": "1", "EMPTY": ""}
        for text, wanted in {
                "$A-${A}-$$A": "1-1-$A", "${B}|$B": "|", "${B:-x}": "x", "${B-x}": "x", "${EMPTY:-x}": "x", "${EMPTY-x}": "",
                "${A:+y}": "y", "${B:+y}": "", "${EMPTY:+y}": "", "${EMPTY+y}": "y", "${A:?must}": "1", "${A:-x}": "1",
                "no variable, 5 $": "no variable, 5 $"}.items():
            self.assertEqual(images.filled(text, values), wanted, text)

    def test_images_of_a_dockerfile(self):
        text = """# syntax=made/syntax:1
ARG BASE=made/base:1 TAG="2"
FROM --platform=linux/amd64 ${BASE} AS First
ARG BASE=never/used
FROM other.example/tool:$TAG
COPY --from=first /a /a
COPY --chown=1:1 \\
     --from=third.example/tool /b /b
COPY --from=0 /c /c
RUN --mount=type=bind,from=fourth.example/y,target=/z  install --from=nowhere from=nothing
FROM first
from scratch
"""
        self.assertEqual(images.bases(text), ["made/base:1", "other.example/tool:2", "third.example/tool", "fourth.example/y"])
        self.assertEqual(images.bases(""), [])

    def test_registry_of_an_image(self):
        for image, wanted in {"ubuntu:24.04": "docker.io", "made/up:1": "docker.io", "docker.io/made/up": "docker.io",
                              "Other.Example/a/b@sha256:0": "other.example", "localhost/a": "localhost",
                              "localhost:5000/a": "localhost:5000", "10.0.0.1/a": "10.0.0.1"}.items():
            self.assertEqual(images.registry(image), wanted, image)
        for address, wanted in {"https://index.docker.io/v1/": "docker.io", "registry-1.docker.io": "docker.io",
                                "docker.io": "docker.io", "https://Other.Example/v2/": "other.example",
                                "localhost:5000": "localhost:5000"}.items():
            self.assertEqual(images.host(address), wanted, address)

    def test_only_the_logins_that_the_task_needs(self):
        path = self.write("config.json", json.dumps({
            "auths": {"https://index.docker.io/v1/": {"auth": basic(SECRET), "email": "never@example.com"},
                      "https://other.example/v2/": {"identitytoken": OTHER}, "never.example": {"auth": basic("never-sent")},
                      "odd.example": "text", "empty.example": {}},
            "HttpHeaders": {"X-Never": "never-sent"}, "currentContext": "never-sent"}))
        found, elsewhere = images.logins({"docker.io", "other.example", "odd.example", "empty.example", "unknown.example"}, path)
        self.assertEqual((found, elsewhere), ({images.HUB: {"auth": basic(SECRET)}, "other.example": {"identitytoken": OTHER}}, []))
        self.assertEqual(sorted(images.secrets(found)), sorted([basic(SECRET), SECRET, OTHER]))
        self.assertEqual(images.logins({"unknown.example"}, path), ({}, []))
        for text in ("[]", '{"auths": null, "credHelpers": 5}', "{}"):
            path.write_text(text)
            self.assertEqual(images.logins({"docker.io"}, path), ({}, []), text)
        for text in ("", "{"):
            path.write_text(text)
            self.assertRaises(ValueError, images.logins, {"docker.io"}, path)

    def test_a_password_in_the_keychain_is_said_and_no_program_is_started(self):
        started = self.root / "started"
        for name in ("made", "keeper"):
            self.write(f"bin/docker-credential-{name}", f"#!/bin/sh\ntouch {started}\necho '{{}}'\n").chmod(0o755)
        path = self.write("config.json", json.dumps({
            "auths": {"https://index.docker.io/v1/": {}, "both.example": {"auth": basic(SECRET)}},
            "credHelpers": {"other.example": "made"}, "credsStore": "keeper"}))
        with mock.patch.dict(os.environ, PATH=f"{self.root}/bin:{os.environ['PATH']}"), \
                mock.patch("subprocess.Popen", side_effect=AssertionError("a program was started")):
            found, elsewhere = images.logins({"docker.io", "other.example", "both.example", "unknown.example"}, path)
        self.assertEqual((found, elsewhere), ({"both.example": {"auth": basic(SECRET)}}, ["docker.io", "other.example"]))
        self.assertFalse(started.exists())

    def test_where_the_file_is(self):
        with mock.patch.dict(os.environ, DOCKER_CONFIG="/made/up"):
            self.assertEqual(images.docker_file(), Path("/made/up/config.json"))
        with mock.patch.dict(os.environ, DOCKER_CONFIG="", HOME="/made"):
            self.assertEqual(images.docker_file(), Path("/made/.docker/config.json"))

    def test_ports_that_a_dockerfile_names(self):
        text = """FROM made/base AS one
ARG PORT=81
EXPOSE 80 $PORT/udp
FROM made/base AS two
EXPOSE 9000-9001
FROM one
ENV OTHER=82
EXPOSE ${OTHER}
"""
        self.assertEqual(images.exposed(text), ["80", "81/udp", "82"])
        self.assertEqual(images.exposed(text, "two"), ["9000-9001"])
        self.assertEqual(images.exposed(text, "One"), ["80", "81/udp"])
        self.assertEqual(images.exposed("FROM made/base\n"), [])


def project(**given):
    """A project as Compose writes it: every service has its networks, if it says nothing else."""
    for service in given.values():
        if "network_mode" not in service:
            service.setdefault("networks", {"default": None})
    names = {name for service in given.values() for name in service.get("networks", ())}
    return {"name": "t", "services": given, "networks": {name: {"name": f"t_{name}"} for name in names}}


class Services(unittest.TestCase):
    def test_a_start_loads_nothing(self):
        """The images were loaded just before. At the start the VM may have no way out any more."""
        for policy, then in (("always", "missing"), ("weekly", "missing"), ("missing", "missing"), ("never", "never"), (None, None)):
            for offline in (False, True):
                row = {"image": "a", "networks": {"default": None}, **({"pull_policy": policy} if policy else {})}
                for command, want in (("pull", policy), ("up", then)):
                    given = {"services": {"main": {"image": "b", "networks": {"default": None}}, "db": dict(row)}, "networks": {"default": {}}}
                    found, _ = services.shared(given, offline, command, 2)
                    self.assertEqual(found["services"]["db"].get("pull_policy"), want, (policy, offline, command))

    def test_ports_in_every_way_of_writing_them(self):
        for service, wanted in (
                ({"ports": ["80"]}, {(80, "tcp")}), ({"ports": [80]}, {(80, "tcp")}), ({"ports": ["8080:80"]}, {(80, "tcp")}),
                ({"ports": ["127.0.0.1:8080:80/udp"]}, {(80, "udp")}), ({"ports": ["[::1]:8080:80"]}, {(80, "tcp")}),
                ({"ports": ["7000-7001:8000-8001"]}, {(8000, "tcp"), (8001, "tcp")}),
                ({"ports": [{"target": 80, "published": "8080", "protocol": "udp"}]}, {(80, "udp")}),
                ({"ports": [{"target": 80}], "expose": ["81/tcp", 82]}, {(80, "tcp"), (81, "tcp"), (82, "tcp")}),
                ({"ports": None}, set()), ({"ports": ["text"]}, set()), ({}, set())):
            self.assertEqual(services.ports(service), wanted, service)
        for item, wanted in (("80", []), ("80:80", []), ("8080:80", [("8080", "80")]), ("127.0.0.1:8080:80/tcp", [("8080", "80")]),
                             ("127.0.0.1::80", []), ("[::1]:8080:80", [("8080", "80")]), ({"target": 80, "published": "80"}, []),
                             ({"target": 80, "published": "8080"}, [("8080", "80")]), ({"target": 80}, [])):
            self.assertEqual(list(services.moved({"ports": [item]})), wanted, item)

    def test_what_one_shared_network_can_do(self):
        gate = ["host.docker.internal=host-gateway"]
        for given in (
                {"main": {}, "db": {"expose": ["5432"]}}, {"main": {"expose": ["80"]}, "web": {"ports": ["8080:81"]}},
                {"main": {"networks": {"own": None}}, "db": {"networks": {"own": None, "more": None}}},  # One common network.
                {"main": {}, "alone": {"network_mode": "none", "expose": ["80"]}, "web": {"expose": ["80"]}},
                {"main": {}, "db": {}, "beside": {"network_mode": "service:db"}},
                {"main": {}, "dns": {"expose": ["53/udp"]}, "other": {"expose": ["53/tcp"]}},
                {"main": {}, "worker": {"scale": 3}},
                {"main": {"extra_hosts": gate}, "web": {"ports": ["80:80"]}},
                {"main": {"extra_hosts": ["far=10.0.0.9"]}, "web": {"ports": ["8080:80"]}}):
            self.assertIsNone(services.problem(project(**given)), given)

    def test_what_it_cannot_do_is_said(self):
        gate = {"host.docker.internal": "host-gateway"}
        for given, words in (
                ({"main": {"networks": {"a": None}}, "db": {"networks": {"b": None}}},
                 "The services main and db are on different networks, so they are not meant to reach each other."),
                ({"main": {"networks": {"a": None, "b": None}}, "web": {"networks": {"a": None}}, "db": {"networks": ["b"]}},
                 "The services web and db are on different networks, so they are not meant to reach each other."),
                ({"main": {}, "web": {"network_mode": "host"}}, "The service web has the network mode host."),
                ({"main": {"network_mode": "bridge"}}, "The service main has the network mode bridge."),
                ({"main": {}, "web": {"network_mode": "container:x"}}, "The service web has the network mode container:x."),
                ({"main": {}, "web": {"network_mode": "service:gone"}}, "The service web has the network mode service:gone."),
                ({"main": {}, "db": {"networks": {"default": {"ipv4_address": "10.5.0.5"}}}},
                 "The service db has the fixed address 10.5.0.5."),
                ({"main": {}, "web": {"ports": ["8080:80"]}, "api": {"expose": ["80"]}}, "The services web and api both use port 80."),
                ({"main": {"expose": ["80"]}, "api": {"expose": ["80"]}}, "The services main and api both use port 80."),
                ({"main": {}, "web": {"scale": 3, "expose": ["80"]}}, "The service web runs 3 times, and each one uses port 80."),
                ({"main": {}, "web": {"deploy": {"replicas": 2}, "expose": ["80"]}},
                 "The service web runs 2 times, and each one uses port 80."),
                ({"main": {"extra_hosts": gate}, "web": {"ports": ["8080:80"]}},
                 "The service main calls the host, and there the port 80 of web is 8080.")):
            for way in (project(**copy.deepcopy(given)), {"services": copy.deepcopy(given)}):  # As Compose and as a task writes it.
                self.assertEqual(services.problem(way), words)

    def test_ports_of_the_images_count_only_beside_main(self):
        given = project(main={}, one={}, two={})
        both = {"main": {(80, "tcp")}, "one": {(80, "tcp")}}
        self.assertIsNone(services.problem(given, exposes=both))
        self.assertEqual(services.problem(given, exposes={**both, "two": {(80, "tcp")}}), "The services one and two both use port 80.")
        given["services"]["two"]["expose"] = ["81"]  # It says itself what it uses.
        self.assertIsNone(services.problem(given, exposes={**both, "two": {(80, "tcp")}}))

    def test_internal_networks(self):
        given = project(main={"networks": {"in": None}}, db={"networks": {"in": None}})
        given["networks"]["in"]["internal"] = True
        self.assertTrue(services.closed(given))
        self.assertIsNone(services.problem(given))
        given["services"]["main"]["networks"]["out"] = None
        self.assertFalse(services.closed(given))
        self.assertEqual(services.problem(given), "The service db is only on an internal network, so it is not meant to reach the internet.")
        self.assertIsNone(services.problem(given, offline=True))  # Nobody reaches it then.
        self.assertFalse(services.closed(project(main={"network_mode": "none"})))

    def given(self):
        return project(
            main={"build": {"context": "/e"}, "command": ["sleep", "9"], "cpus": 8, "links": ["db:store"], "profiles": ["x"],
                  "depends_on": {"db": {"condition": "service_healthy"}}, "pull_policy": "always"},
            db={"image": "made/db", "container_name": "one", "hostname": "two", "networks": {"default": {"aliases": ["data"]}},
                "ports": [{"target": 5432, "published": "5432"}], "expose": ["5433"], "mac_address": "02:00:00:00:00:01",
                "dns": ["10.0.0.1"], "extra_hosts": ["far=10.0.0.9", "gate=host-gateway"],
                "sysctls": {"net.core.somaxconn": "1024", "kernel.made": "1"},
                "deploy": {"resources": {"limits": {"cpus": "4"}}}},
            alone={"image": "made/alone", "network_mode": "none", "depends_on": ["db"]})

    def test_all_services_on_the_network_of_the_vm(self):
        found, settings = services.shared(self.given(), False, "up", 2)
        self.assertEqual(settings, {"net.ipv4.ip_unprivileged_port_start": "0", "net.core.somaxconn": "1024"})
        names = [f"{name}:127.0.0.1" for name in ("main", "db", "one", "two", "data", "store")]
        self.assertEqual(found, {"name": "t", "services": {
            "main": {"build": {"context": "/e", "network": "host"}, "image": "harbor-main", "command": ["sleep", "9"], "cpus": 2,
                     "depends_on": {"db": {"condition": "service_healthy"}}, "network_mode": "host", "extra_hosts": names},
            "db": {"image": "made/db", "container_name": "one", "hostname": "two", "dns": ["10.0.0.1"], "network_mode": "host",
                   "sysctls": {"kernel.made": "1"}, "deploy": {"resources": {"limits": {"cpus": "2"}}},
                   "extra_hosts": [*names, "far:10.0.0.9", "gate:127.0.0.1"]},
            "alone": {"image": "made/alone", "network_mode": "none", "depends_on": ["db"]}}})

    def test_all_services_on_a_network_without_a_way_out(self):
        found, settings = services.shared(self.given(), True, "up", 2)
        self.assertEqual(settings, {})
        holder = found["services"].pop("harbor-network")
        started = {"condition": "service_started"}
        self.assertEqual({name: (service["network_mode"], service["depends_on"]) for name, service in found["services"].items()}, {
            "main": ("service:harbor-network", {"db": {"condition": "service_healthy"}, "harbor-network": started}),
            "db": ("service:harbor-network", {"harbor-network": started}), "alone": ("none", ["db"])})
        self.assertFalse({"hostname", "dns", "extra_hosts", "ports", "networks"} & {
            key for service in found["services"].values() for key in service})
        self.assertEqual((holder["image"], holder["pull_policy"], holder["network_mode"]), ("harbor-main", "never", "none"))
        self.assertEqual(holder["sysctls"], {"net.ipv4.ip_unprivileged_port_start": "0", "net.core.somaxconn": "1024"})
        self.assertEqual(holder["extra_hosts"], ["far:10.0.0.9", "gate:127.0.0.1", *(
            f"{name}:127.0.0.1" for name in ("main", "db", "one", "two", "data", "store"))])

    def test_builds_and_downloads_start_nothing(self):
        for command in ("build", "pull"):
            found, _ = services.shared(self.given(), True, command, 2)
            self.assertEqual({name: service["network_mode"] for name, service in found["services"].items()},
                             {"main": "none", "db": "none", "alone": "none"})
            self.assertEqual(found["services"]["main"]["build"]["network"], "host")
            self.assertEqual("pull_policy" in found["services"]["main"], command == "build")

    def program(self, command, way, given, asked=()):
        """The program as the VM runs it, without a VM: (exit code, output, the settings that it wrote)."""
        written, out = {}, io.StringIO()

        def ask(argv, **_):
            self.assertEqual(argv[:3], ["docker", "image", "inspect"])
            return types.SimpleNamespace(stdout=json.dumps(dict(asked).get(argv[-1])))

        @contextlib.contextmanager
        def opened(path, mode):
            yield types.SimpleNamespace(write=lambda text: written.update({path: text}))

        with mock.patch.object(sys, "argv", ["-c", command, way]), mock.patch.object(sys, "stdin", io.StringIO(json.dumps(given))), \
                mock.patch.object(services, "open", opened, create=True), mock.patch.object(services.subprocess, "run", ask), \
                contextlib.redirect_stdout(out):
            try:
                services.main()
                code = 0
            except SystemExit as error:
                code = error.code
        return code, out.getvalue(), written

    def test_the_program_in_the_vm(self):
        code, text, written = self.program("up", "open", self.given())
        self.assertEqual((code, json.loads(text)["services"]["main"]["network_mode"]), (0, "host"))
        self.assertEqual(written, {"/proc/sys/net/ipv4/ip_unprivileged_port_start": "0", "/proc/sys/net/core/somaxconn": "1024"})
        code, text, written = self.program("down", "open", self.given())
        self.assertEqual((code, written), (0, {}))
        code, text, written = self.program("up", "closed", self.given())
        self.assertEqual((code, written), (0, {}))
        self.assertIn("harbor-network", json.loads(text)["services"])
        port = {"80/tcp": {}}
        given = project(main={"image": "made/a"}, one={"image": "made/a"}, two={"build": {"context": "/e"}})
        for asked, wanted in (({"made/a": port}, 0), ({"made/a": port, "harbor-two": port}, services.REFUSED)):
            code, text, _ = self.program("up", "open", given, asked)
            self.assertEqual(code, wanted, text)
        self.assertEqual(text, "The services one and two both use port 80.\n")
        self.assertEqual(self.program("pull", "open", given, asked)[0], 0)  # The images are not there yet.

    def test_the_program_needs_only_python(self):
        """The VM gets its text and nothing else."""
        text = Path(services.__file__).read_text()
        done = subprocess.run([sys.executable, "-ISc", text, "pull", "closed"], input=json.dumps(self.given()), capture_output=True,
                              text=True, env={"PATH": "/usr/bin:/bin"}, cwd="/")
        self.assertEqual((done.returncode, done.stderr), (0, ""))
        self.assertEqual(json.loads(done.stdout)["services"]["db"]["network_mode"], "none")


@unittest.skipUnless(files, "needs what Harbor brings")
class Files(Folder):
    def compose(self, given=(), known=(), *paths):
        found = files.ComposeFiles(self.root, [self.root / path for path in paths or ("docker-compose.yaml",)], dict(known))
        found.given = dict(given)
        return found

    def task(self):
        self.write("docker-compose.yaml", """
include: [more/one.yaml]
services:
  main:
    build: {context: ., args: [BUILT]}
    environment: [TOKEN, PLAIN=1]
  web:
    extends: {file: base.yaml, service: common}
    image: made/web:${TAG:-1}
    volumes: ['./site:/x']
  spare:
    image: made/spare
    profiles: [debug]
""")
        self.write("base.yaml", "services: {common: {mem_limit: 1g, environment: {ASKED: , SET: 1}}}")
        self.write("more/one.yaml", """
services:
  db: {image: "other.example/db:$VERSION", volumes: ["./data:/d"], deploy: {replicas: 2}, command: echo $$HOME}
""")
        self.write(".env", "VERSION=5\n")
        self.write("Dockerfile", "FROM third.example/base\nEXPOSE 80\n")
        return self.compose()

    def test_the_whole_project(self):
        found = self.task()
        self.assertEqual({path.relative_to(self.root).as_posix() for path in found.files},
                         {"docker-compose.yaml", "base.yaml", "more/one.yaml"})
        self.assertEqual(found.named(), {"BUILT", "TOKEN", "TAG", "ASKED", "VERSION"})
        whole = found.project()["services"]
        self.assertEqual(list(whole), ["main", "db", "web"])
        self.assertEqual((whole["web"]["image"], whole["web"]["mem_limit"]), ("made/web:1", "1g"))
        self.assertEqual((whole["db"]["image"], whole["db"]["command"]), ("other.example/db:5", "echo $HOME"))
        self.assertEqual(found.builds(), (["FROM third.example/base\nEXPOSE 80\n"], ["other.example/db:5", "made/web:1"]))
        self.assertEqual(found.exposes(), {"main": {(80, "tcp")}})
        self.assertEqual(found.beside(), 2 * 512 + 1024)
        self.assertEqual([(volume, folder.relative_to(self.root).as_posix(), text) for volume, folder, text in found.mounts()],
                         [("./site:/x", ".", "./site:/x"), ("./data:/d", "more", "./data:/d")])
        # Values from outside win over the file, and those of Harbor over both.
        found.given = {"VERSION": "6", "TAG": "7", "COMPOSE_PROFILES": "debug"}
        whole = found.project()["services"]
        self.assertEqual((whole["db"]["image"], whole["web"]["image"], "spare" in whole), ("other.example/db:6", "made/web:7", True))
        self.assertEqual(self.compose({"VERSION": "6"}, {"VERSION": "8"}).project()["services"]["db"]["image"], "other.example/db:8")

    def test_what_a_build_takes_from_outside(self):
        self.write("docker-compose.yaml", """
services:
  main: {build: {context: ., args: [A, "B=1", "C=${D:-x}$$E"], secrets: [one, {source: two}]}, environment: {F: "${F}"}}
  db: {image: "a:${G}", extends: {file: more.yaml, service: base}}
secrets: {one: {environment: H}, two: {file: ./x}, three: {environment: I}}
""")
        self.write("more.yaml", "services: {base: {build: '${J}'}}")
        self.assertEqual(self.compose().building(), {"A", "D", "H", "J"})

    def test_odd_files(self):
        self.write("docker-compose.yaml", "include: docker-compose.yaml\nservices: {main: {ports: !reset []}, web: {extends: web}}")
        self.assertEqual(self.compose().project()["services"], {"main": {"ports": []}, "web": {}})
        self.write("docker-compose.yaml", "include: gone.yaml\nservices: {main: {extends: {file: gone.yaml, service: a}, cpus: 1}}")
        self.assertEqual(self.compose().project()["services"], {"main": {"cpus": 1}})
        for text in ("", "text", "services:", "services: {main: }"):
            self.write("docker-compose.yaml", text)
            self.assertEqual(self.compose().project()["services"], {"main": {}}, text)
        # Two files, the later one wins and lists are added up.
        self.write("docker-compose.yaml", "services: {main: {cpus: 1, ports: ['1']}}")
        self.write("more.yaml", "services: {main: {cpus: 2, ports: ['2']}, web: {image: a}}")
        self.assertEqual(self.compose((), (), "docker-compose.yaml", "more.yaml").project()["services"],
                         {"main": {"cpus": 2, "ports": ["1", "2"]}, "web": {"image": "a"}})

    def test_sizes_of_memory(self):
        for text, wanted in {"512m": 512, "1g": 1024, "1.5gb": 1536, "2GiB": 2048, 1048576: 1, "1024k": 1, "x": None, None: None,
                             True: None, "": None}.items():
            self.assertEqual(files.megabytes(text), wanted, text)


class Account:
    """What the service knows: snapshots, VMs and how many snapshots there can be."""

    def __init__(self, most=10, room=50):
        self.rows, self.boxes, self.most, self.room, self.deleted, self.refusals = [], [], most, room, [], []
        self.snapshots = types.SimpleNamespace(list=lambda: list(self.rows), usage=self.usage, delete=self.delete)
        self.list = lambda: list(self.boxes)

    def usage(self):
        return dict(count=len(self.rows), max_snapshots=self.most, max_bytes=self.room, used_bytes=sum(row.bytes_used for row in self.rows))

    def delete(self, identifier):
        self.deleted += [row.name for row in self.rows if row.id == identifier]
        self.rows = [row for row in self.rows if row.id != identifier]

    def add(self, name, days=0, size=1, source="sbx_0"):
        made = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat().replace("+00:00", "Z")
        row = types.SimpleNamespace(id="snap_" + name, name=name, created_at=made, bytes_used=size, source_id=source)
        self.rows.append(row)
        return row

    def box(self, **info):
        box = types.SimpleNamespace(info=info, state=info.get("state", "running"), id="sbx_1", _client=self)

        def snapshot(name):
            if self.refusals:
                refusal = self.refusals.pop(0)
                if refusal:
                    raise GaaraError(*refusal)
            row = self.add(name, source=box.id)
            if self.refusals and self.refusals[0] is None:  # It is there, and the answer is lost.
                self.refusals.pop(0)
                raise GaaraError("server_error", "The snapshot may exist.")
            return row
        box.snapshot = snapshot
        return box


OLD = [cache.PREFIX + 16 * "0" + number for number in ("0001", "0002", "0003")]


class Caches(unittest.TestCase):
    def setUp(self):
        self.said = []
        for name, value in (("_TASKS", {}), ("TAGS", {"mine"})):
            patch = mock.patch.object(cache, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        full = mock.patch.object(cache.Cache, "full", False)
        full.start()
        self.addCleanup(full.stop)

    def later(self):
        """Another run of Harbor: it knows nothing of the one before."""
        return mock.patch.object(cache, "_TASKS", {})

    def find(self, account, word="a", stopped=lambda: False, seconds=5):
        """One trial that looks for its snapshot. A place that it gets for a new one counts for the next trials."""
        found = cache.Cache(word, lambda key, text: self.said.append(text), stopped)
        return found, found.find(account, "small", time.monotonic() + seconds)

    def test_it_is_there_or_there_is_room(self):
        account = Account(most=3)
        first, found = self.find(account)
        self.assertEqual((found, first.builds), (None, True))
        self.assertRegex(first.name, cache._OURS)
        self.assertTrue(first.save(account.box()))
        self.assertEqual((self.find(account)[1], first.builds), (account.rows[0].id, False))
        second, found = self.find(account, "b")
        self.assertEqual((found, second.builds, self.said), (None, True, []))
        # Three places: one is used, one is promised, and the last one stays free for the user.
        third, found = self.find(account, "c")
        self.assertEqual((found, third.builds, account.deleted), (None, False, []))
        self.assertRegex(self.said.pop(), "can have 3 snapshots, and there is no room for another task. One place stays free for your own.")
        # In a later run it is found by its name, whatever the free places are.
        with self.later():
            self.assertEqual(self.find(account)[1], account.rows[0].id)

    def test_what_is_deleted_for_a_new_one(self):
        """Only snapshots with exactly our kind of name, the oldest first, and only as many as needed."""
        account = Account(most=6)
        others = [account.add(name, 90) for name in ("mine", "harbor-cache-notes", OLD[0] + "0", OLD[0].upper())]
        for days, name in enumerate(OLD):
            account.add(name, days=9 - days)
        found, _ = self.find(account)
        self.assertEqual((found.builds, account.deleted, account.rows), (True, OLD, others))
        account = Account(most=9)
        for days, name in enumerate(OLD):
            account.add(name, days=days)
        for number in range(5):
            account.add(f"mine {number}")
        with self.later():
            self.find(account)
        self.assertEqual((account.deleted, self.said), (OLD[2:], []))

    def test_what_somebody_could_use_stays(self):
        for boxes, deleted, words in (
                ([dict(labels={"harbor": "other"})], [], "Another Harbor run uses this account now, so none of the old ones was deleted."),
                ([dict(labels={"harbor": "other"}, state="starting")], [], "Another Harbor run"),
                ([dict(labels={"harbor": "other"}, state="paused")], OLD[:1], None),
                ([dict(labels={"harbor": "mine"}), dict(labels=None), {}], OLD[:1], None),
                ([dict(from_snapshot_id="snap_" + OLD[0], state="paused")], OLD[1:2], None)):
            with self.subTest(boxes=boxes), self.later():
                account = Account(most=4)
                account.boxes = [account.box(**box) for box in boxes]
                for days, name in enumerate(OLD):
                    account.add(name, days=9 - days)
                found, _ = self.find(account)
                self.assertEqual((account.deleted, found.builds), (deleted, bool(deleted)))
                self.assertRegex(" ".join(self.said), words or "^$")
                self.said.clear()
        # Those of this run stay too, also the ones that it has only looked for.
        account = Account(most=3)
        used, _ = self.find(account)
        used.save(account.box())
        account.add(OLD[0], days=9)
        self.assertTrue(self.find(account, "b")[0].builds)
        self.assertEqual((account.deleted, account.rows[0].name), (OLD[:1], used.name))

    def test_an_old_one_is_made_again(self):
        account = Account()
        name = self.find(account)[0].name
        for days, busy, found in ((cache.DAYS - 1, False, True), (cache.DAYS + 1, False, False), (cache.DAYS + 1, True, True)):
            with self.subTest(days=days, busy=busy), self.later():
                account = Account()
                account.boxes = [account.box(labels={"harbor": "other"})] * busy
                row = account.add(name, days)
                one, there = self.find(account)
                self.assertEqual((there, one.builds, account.deleted), (row.id if found else None, not found, [] if found else [name]))

    def test_the_size_of_all_together(self):
        account = Account(room=10)
        account.add("mine", size=4)
        account.add(OLD[0], days=2, size=3)
        account.add(OLD[1], days=1, size=3)
        self.assertTrue(self.find(account)[0].builds)
        self.assertEqual(account.deleted, OLD[:1])
        account = Account(room=2**30)
        account.add("mine", size=2**30)
        with self.later():
            self.assertFalse(self.find(account)[0].builds)
        self.assertRegex(self.said[0], "can have 1 GB of snapshots, and there is no room")

    def test_a_plan_with_one_place(self):
        account = Account(most=1)
        self.assertTrue(self.find(account)[0].builds)
        account = Account(most=1)
        account.add("mine")
        with self.later():
            self.assertFalse(self.find(account)[0].builds)
        self.assertEqual(self.said, ["cache: this Gaara account can have 1 snapshot, and there is no room for another task. "
                                     "Tasks without a snapshot start as usual."])

    def test_answers_that_are_lost_and_refused(self):
        with mock.patch.object(cache.time, "sleep"):
            for number, (refusals, made) in enumerate((
                    ([("snapshot_not_ready", "A snapshot is still being confirmed.")] * 2, True),
                    ([False, None], True), ([("snapshot_no_space", "The server needs more free disk space.")], False))):
                account = Account()
                found, _ = self.find(account, f"a{number}")
                account.refusals = list(refusals)
                self.assertEqual((found.save(account.box()), len(account.rows)), (made, int(made)), refusals)
                self.assertEqual((found.task.settled.is_set(), found.task.made, found.task.id), (True, made, account.rows[0].id if made else None))
            self.assertRegex(self.said.pop(), "could not be made. The server needs more free disk space. The trials of this task build")
            # Another computer has just made the same one.
            account = Account()
            found, _ = self.find(account, "b")
            row = account.add(found.name, source="sbx_9")
            account.refusals = [("name_in_use", "Choose a different snapshot name.")]
            self.assertEqual((found.save(account.box()), found.task.id, found.task.made), (True, row.id, False))
            # The account has more snapshots than this key can see. After that nobody tries again.
            account = Account()
            found, _ = self.find(account, "c")
            account.refusals = [("snapshot_limit", "Delete a snapshot before making another one.")]
            self.assertEqual((found.save(account.box()), self.find(account, "d")[0].builds), (False, False))

    def test_the_others_wait_until_it_is_settled(self):
        account, found = Account(), []
        first, _ = self.find(account)
        rest = [threading.Thread(target=lambda: found.append(self.find(account)[1])) for _ in range(3)]
        [thread.start() for thread in rest]
        self.assertEqual((found, self.find(account, stopped=lambda: True)[1], self.find(account, seconds=0)[1]), ([], None, None))
        first.save(account.box())
        [thread.join(5) for thread in rest]
        self.assertEqual(found, [account.rows[0].id] * 3)
        # A trial that ends before it has made one lets them go on without.
        first, _ = self.find(account, "b")
        waiting = threading.Thread(target=lambda: found.append(self.find(account, "b")[1]))
        waiting.start()
        first.leave()
        waiting.join(5)
        self.assertEqual((found[3:], len(account.rows)), ([None], 1))

    def test_the_last_line_names_what_stays(self):
        account = Account()
        for word in "ab":
            self.find(account, word)[0].save(account.box())
        self.find(account, "c")[0].leave()
        with contextlib.redirect_stderr(io.StringIO()) as shown:
            cache._last_line()
        names = ", ".join(sorted(row.name for row in account.rows))
        self.assertRegex(shown.getvalue(), f"keeps 2 snapshots in your account for the next run, 2 of them new: {names}\\. ")
        with self.later(), contextlib.redirect_stderr(io.StringIO()) as shown:
            cache._last_line()
        self.assertEqual(shown.getvalue(), "")


if __name__ == "__main__":
    unittest.main()
