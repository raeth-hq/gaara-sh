"""What the files of a task say, as far as this computer can tell before a VM starts: services, mounts, variables and images.

Docker Compose in the VM has the last word on all of it.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import yaml
from dotenv import dotenv_values

from . import _harbor_services as services
from ._harbor_images import exposed, filled
from ._harbor_services import MAIN, rows, table


class _Loader(yaml.SafeLoader):
    pass


def _tagged(loader, _, node):
    """Compose has tags of its own, such as !reset and !override. What they mean does not matter here."""
    if isinstance(node, yaml.MappingNode):
        return loader.construct_mapping(node, deep=True)
    return loader.construct_sequence(node, deep=True) if isinstance(node, yaml.SequenceNode) else loader.construct_scalar(node)


_Loader.add_multi_constructor("!", _tagged)

# A dollar sign in a Compose file: two of them stand for one plain sign, else a name can follow, also in braces.
_DOLLAR = re.compile(r"\$(?:\$|\{?(?P<name>[^\W\d]\w*))", re.ASCII)
_SIZE = re.compile(r"(\d+(?:\.\d+)?)\s*([bkmgtp]?)(?:i?b)?", re.IGNORECASE)


def names(text, document=None):
    """The variables that a file takes from its surroundings."""
    found = {match["name"] for match in _DOLLAR.finditer(text)} - {None}
    places = []
    for service in table(table(document).get("services")).values():
        build = table(service).get("build")
        places += [table(service).get("environment"), table(build).get("args")]
    for place in places:
        if isinstance(place, dict):
            found.update(name for name, value in place.items() if value is None)
        else:
            found.update(item for item in place or () if isinstance(item, str) and "=" not in item)
    for kind in ("secrets", "configs"):
        for item in table(table(document).get(kind)).values():
            if isinstance(table(item).get("environment"), str):
                found.add(item["environment"])
    return found


def everywhere(value, values):
    """The same for every text in a document."""
    if isinstance(value, dict):
        return {key: everywhere(item, values) for key, item in value.items()}
    if isinstance(value, list):
        return [everywhere(item, values) for item in value]
    return filled(value, values) if isinstance(value, str) else value


def merged(old, new):
    """Compose's way for mappings: the later file wins, key by key. Lists of ports and the like are added up."""
    if isinstance(old, dict) and isinstance(new, dict):
        return {**old, **{key: merged(old.get(key), value) for key, value in new.items()}}
    if isinstance(old, list) and isinstance(new, list):
        return old + [item for item in new if item not in old]
    return old if new is None else new


def megabytes(value):
    match = _SIZE.fullmatch(str(value).strip()) if type(value) in (int, float, str) else None
    return round(float(match[1]) * 1024 ** "bkmgtp".index(match[2].lower() or "b") / 1024**2) if match else None


class ComposeFiles:
    """The Compose files of one task and all that they include or extend."""

    def __init__(self, root, paths, known):
        self.root, self.paths = Path(root).resolve(), [Path(path) for path in paths]
        self.known = known  # Values that Harbor or this adapter gives, whatever the task says: name -> value.
        self.given = {}  # Values of the task's variables, as soon as they are known.
        self.files = self._read()

    def _read(self):
        """Each file with the folder that its paths start from, its text and its content."""
        todo, seen = [(path, self.root) for path in self.paths], {}
        while todo:
            path, folder = todo.pop(0)
            if path.resolve() in seen or not path.is_file():
                continue  # Compose itself says what is missing.
            text = path.read_text()
            document = table(yaml.load(text, _Loader))
            seen[path.resolve()] = folder, text, document
            more = [item if isinstance(item, dict) else {"path": item} for item in rows(document.get("include"))]
            more += [{"path": service["extends"].get("file")} for service in table(document.get("services")).values()
                     if isinstance(table(service).get("extends"), dict)]
            for item in more:
                for name in rows(item.get("path")):
                    if name:
                        start = item.get("project_directory")
                        todo.append((folder / name, folder / start if start else (folder / name).parent))
        return seen

    @property
    def dotenv(self):
        path = self.root / ".env"
        return {name: value or "" for name, value in dotenv_values(path).items()} if path.is_file() else {}

    @property
    def values(self):
        return {**self.dotenv, **self.given, **self.known}

    def named(self):
        """All variables that the files name."""
        found, path = set(), self.root / ".env"
        for _, text, document in self.files.values():
            found |= names(text, document)
        return found | (names(path.read_text()) if path.is_file() else set())

    def project(self):
        """The services and networks of the whole project, merged as Compose does it, without those that do not start."""
        def lookup(folder, name):
            path = (folder / str(name)).resolve()
            return path if path in self.files else None

        def whole(path, name, seen=()):
            folder, _, document = self.files[path]
            service = dict(table(table(document.get("services")).get(name)))
            extends = service.pop("extends", None)
            extends = extends if isinstance(extends, dict) else {"service": extends}
            other = lookup(folder, extends["file"]) if extends.get("file") else path
            if extends.get("service") and other and (path, name) not in seen:
                service = merged(whole(other, extends["service"], (*seen, (path, name))), service)
            return service

        def join(paths, seen=()):
            found = {}
            for path in paths:
                folder, _, document = self.files[path]
                for item in rows(document.get("include")):
                    more = [other for name in rows(item.get("path") if isinstance(item, dict) else item)
                            if (other := lookup(folder, name)) and other not in seen]
                    found = merged(join(more, (*seen, path)), found)
                own = {name: whole(path, name) for name in table(document.get("services"))}
                found = merged(found, {"services": own, "networks": table(document.get("networks"))})
            return found

        found, values = join([path for path in (path.resolve() for path in self.paths) if path in self.files]), self.values
        found = everywhere(found, values)
        on = set(values.get("COMPOSE_PROFILES", "").replace(" ", "").split(","))
        found["services"] = {name: table(service) for name, service in {MAIN: {}, **table(found.get("services"))}.items()
                             if not table(service).get("profiles") or on & {*rows(service["profiles"]), "*"}}
        return found

    def mounts(self):
        """What the files mount: (setting with its variables filled in, the folder that it starts from, its own text)."""
        for folder, _, document in self.files.values():
            for service in table(document.get("services")).values():
                for volume in rows(table(service).get("volumes")):
                    text = str(volume.get("source") if isinstance(volume, dict) else volume)
                    yield everywhere(volume, self.values), folder, text

    def beside(self, unknown=512):
        """MB of memory for the services beside main: what each one may use, or a usual amount if it does not say."""
        total = 0
        for name, service in self.project()["services"].items():
            if name != MAIN:
                limits = table(table(table(service.get("deploy")).get("resources")).get("limits"))
                memory = megabytes(service.get("mem_limit")) or megabytes(limits.get("memory")) or unknown
                total += memory * services.count(service)
        return total

    def _dockerfile(self, build):
        if build.get("dockerfile_inline"):
            return str(build["dockerfile_inline"])
        path = self.root / str(build.get("context") or ".") / str(build.get("dockerfile") or "Dockerfile")
        return path.read_text(errors="replace") if path.is_file() else ""

    def builds(self):
        """The Dockerfiles of the images that are built, and the images that are only loaded."""
        built, loaded = [], []
        for service in self.project()["services"].values():
            build = service.get("build")
            if build is not None:
                built.append(self._dockerfile(build if isinstance(build, dict) else {"context": build}))
            elif service.get("image"):
                loaded.append(str(service["image"]))
        return built, loaded

    def building(self):
        """The variables that the builds of the task's images take from their surroundings, also as secrets of a build."""
        found, secrets, wanted = set(), {}, set()
        for _, _, document in self.files.values():
            secrets.update(table(document.get("secrets")))
            for service in table(document.get("services")).values():
                build = table(service).get("build")
                if build is not None:
                    found |= names(json.dumps(build, default=str), {"services": {MAIN: {"build": build}}})
                    wanted.update(str(item.get("source") if isinstance(item, dict) else item)
                                  for item in rows(table(build).get("secrets")))
        return found | names("", {"secrets": {name: secret for name, secret in secrets.items() if name in wanted}})

    def exposes(self):
        """The ports that the task's own Dockerfiles name: service -> ports."""
        found = {}
        for name, service in self.project()["services"].items():
            build = service.get("build")
            if build is not None:
                build = build if isinstance(build, dict) else {"context": build}
                target = build.get("target")
                found[name] = services.ports({"expose": exposed(self._dockerfile(build), target and str(target))})
        return found
