"""The images that a task is made of, and the logins of their registries that Docker has on this computer."""

from __future__ import annotations

import base64
import json
import os
import re
from itertools import takewhile
from pathlib import Path

HUB = "https://index.docker.io/v1/"
SECRETS = ("auth", "identitytoken", "registrytoken")


def filled(text, values):
    """The text with its variables, as Docker and Compose fill them in."""
    def one(match):
        if match[0] == "$$":
            return "$"
        name, how, other = match[1] or match[2], match[3] or "", match[4] or ""
        value = values.get(name)
        given = value if ":" in how else value is not None
        if "+" in how:
            return other if given else ""
        return str(value) if given else other if "-" in how else ""
    return re.sub(r"\$(?:\$|(\w+)|\{(\w+)(?:(:?[-+?])([^}]*))?\})", one, str(text))


def orders(dockerfile):
    """The lines of a Dockerfile: (order, words after it)."""
    for line in re.sub(r"\\[ \t]*\r?\n", " ", dockerfile).splitlines():
        words = line.split()
        if words and not words[0].startswith("#"):
            yield words[0].upper(), words[1:]


def bases(dockerfile):
    """The images that a Dockerfile starts from or copies from, without its own stages. Arguments count with their default."""
    values, stages, found, begun = {}, set(), [], False
    for order, rest in orders(dockerfile):
        plain = [word for word in rest if not word.startswith("--")]
        if order == "ARG" and not begun:
            for word in rest:
                name, _, value = word.partition("=")
                values[name] = value.strip("\"'")
        elif order == "FROM" and plain:
            begun, image = True, filled(plain[0], values)
            if image.lower() not in stages:
                found.append(image)
            if len(plain) > 2 and plain[1].upper() == "AS":
                stages.add(plain[2].lower())
        elif order in ("COPY", "ADD", "RUN"):
            options = " ".join(takewhile(lambda word: word.startswith("--"), rest))  # What follows belongs to the command.
            for source in re.findall(r"(?:--|\b)from=([^\s,]+)", options):
                if source.lower() not in stages and not source.isdigit():
                    found.append(filled(source, values))
    return [image for image in dict.fromkeys(found) if image and image != "scratch"]


def exposed(dockerfile, target=None):
    """The ports that the last stage of a Dockerfile names, or the stage with this name, as words such as 80/tcp."""
    values, stages, name, own = {}, {}, None, []
    for order, rest in orders(dockerfile):
        plain = [word for word in rest if not word.startswith("--")]
        if order in ("ARG", "ENV"):
            for word in rest:
                key, sign, value = word.partition("=")
                if sign:
                    values[key] = value.strip("\"'")
        elif order == "FROM" and plain:
            if target and name == target.lower():
                break
            name = plain[2].lower() if len(plain) > 2 and plain[1].upper() == "AS" else None
            own = list(stages.get(filled(plain[0], values).lower(), ()))
            stages[name] = own
        elif order == "EXPOSE":
            own += [filled(word, values) for word in rest]
    return own


def registry(image):
    """The host of the registry that an image comes from."""
    first, slash, _ = image.partition("/")
    return first.lower() if slash and (re.search(r"[.:]", first) or first == "localhost") else "docker.io"


def host(address):
    """The host of an entry in Docker's file. Docker's own registry has several names."""
    name = re.sub(r"^https?://", "", address).partition("/")[0].lower()
    return "docker.io" if name in ("index.docker.io", "registry-1.docker.io") else name


def docker_file():
    return Path(os.environ.get("DOCKER_CONFIG") or Path.home() / ".docker").expanduser() / "config.json"


def logins(wanted, path):
    """The logins in Docker's file for these registries, in the form of that file, and the registries whose login is elsewhere.

    On many computers a helper program keeps the passwords, and the file has only its name. No such program is started here.
    """
    config = json.loads(Path(path).read_text())
    config = config if isinstance(config, dict) else {}
    entries, helpers = (value if isinstance(value, dict) else {} for value in (config.get("auths"), config.get("credHelpers")))
    found, elsewhere = {}, []
    for name in sorted(wanted):
        addresses = [address for address in entries if host(address) == name]
        entry = next((entry for address in addresses if isinstance(entry := entries[address], dict)
                      and any(entry.get(key) for key in SECRETS)), None)
        if entry:
            found[HUB if name == "docker.io" else name] = {key: entry[key] for key in SECRETS if entry.get(key)}
        elif any(host(address) == name for address in helpers) or addresses and config.get("credsStore"):
            elsewhere.append(name)
    return found, elsewhere


def secrets(found):
    """Every value in these logins that must not be shown."""
    values = []
    for entry in found.values():
        values += entry.values()
        if entry.get("auth"):
            try:
                values.append(base64.b64decode(entry["auth"]).decode().partition(":")[2])
            except ValueError:
                pass
    return [str(value) for value in values if value]
