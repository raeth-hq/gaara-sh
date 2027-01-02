"""Several services of one task on one shared network.

The kernel of these VMs has no bridge, so Docker cannot make networks of its own there. All services share one network
instead: the VM's, or one without a way out. Every name of a service leads to it. What such a network cannot do is said
before anything starts.

This file is read twice: on this computer, for a first look at the task's Compose files, and in the VM via python3 -ISc,
for the project that Compose made of them. So it needs nothing but Python, and it takes both ways of writing each setting.
"""

import json
import os
import re
import subprocess
import sys
from itertools import combinations

HOLDER = "harbor-network"  # The container whose network the others use when there is no way out.
MAIN = "main"
HERE = "127.0.0.1"
REFUSED = 97  # The exit code for a project that one shared network cannot run.


def table(value):
    return value if isinstance(value, dict) else {}


def rows(value):
    """A list of what a setting holds, whether it was written as a list, as a mapping or as one value."""
    if isinstance(value, dict):
        return [name if item is None else f"{name}={item}" for name, item in value.items()]
    return value if isinstance(value, list) else [] if value is None else [value]


def number(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def members(project):
    """The services that reach each other through networks of the project: name -> the networks it is in."""
    services, found = table(project.get("services")), {}

    def used(name, seen=()):
        service = table(services.get(name))
        mode = str(service.get("network_mode") or "")
        if mode.startswith("service:") and mode[8:] in services and mode[8:] not in seen:
            return used(mode[8:], (*seen, name))
        if mode == "none":
            return ()
        own = service.get("networks")
        return tuple(own) if isinstance(own, (dict, list)) and own else ("default",)

    for name in services:
        networks = used(name)
        if networks:
            found[name] = networks
    return found


def closed(project):
    """Whether every service has only networks without a way out."""
    networks, found = table(project.get("networks")), members(project)
    return bool(found) and all(_internal(networks.get(name)) for used in found.values() for name in used)


def _internal(network):
    return str(table(network).get("internal")).lower() == "true"


def ports(service):
    """The ports on which a service says that it listens: (number, protocol)."""
    found = set()
    for item in rows(service.get("ports")) + rows(service.get("expose")):
        if isinstance(item, dict):
            text = f"{item.get('target')}/{item.get('protocol') or 'tcp'}"
        else:
            text = str(item)
        match = re.search(r"(?:^|:)(\d+)(?:-(\d+))?(?:/(tcp|udp|sctp))?$", text.strip())
        if match:
            first, last = int(match[1]), int(match[2] or match[1])
            found.update((port, match[3] or "tcp") for port in range(first, min(last, first + 1000) + 1))
    return found


def moved(service):
    """The ports that the host has under another number: (number there, number in the container)."""
    for item in rows(service.get("ports")):
        if isinstance(item, dict):
            there, here = str(item.get("published") or ""), str(item.get("target"))
        else:
            words = str(item).partition("/")[0].rpartition("]")[2].split(":")
            there, here = words[-2] if len(words) > 1 else "", words[-1]
        if re.match(r"\d", there) and there != here:
            yield there, here


def exposed(project):
    """The ports that the images of the services name. Only in the VM, where the images are."""
    found = {}
    for name, service in table(project.get("services")).items():
        if name == MAIN:
            continue
        image = table(service).get("image") or _image(name)
        done = subprocess.run(["docker", "image", "inspect", "--format", "{{json .Config.ExposedPorts}}", image],
                              capture_output=True, text=True)
        try:
            found[name] = ports({"expose": list(json.loads(done.stdout) or ())})
        except (TypeError, ValueError):
            pass  # Compose says what is wrong with this image.
    return found


def _image(name):
    """The name for an image that is built and has none. One VM has one task, so it fits every trial."""
    return f"harbor-{name}".lower()


def count(service):
    found = [number(value) for value in (service.get("scale"), table(service.get("deploy")).get("replicas")) if value is not None]
    return int(found[0]) if found and found[0] is not None else 1


def problem(project, offline=False, exposes=None):
    """Why these services cannot share one network, in one sentence. None if they can and see no difference.

    exposes: the ports that the images name. They count for a service that names none itself, but not for main: it only waits
    for commands, often in the same image as the service that it uses.
    """
    services, networks, found = table(project.get("services")), table(project.get("networks")), members(project)
    for name, service in services.items():
        mode = str(table(service).get("network_mode") or "none")
        kind, _, target = mode.partition(":")
        if mode != "none" and not (kind == "service" and target in services):
            return f"The service {name} has the network mode {mode}."
    for (one, first), (other, second) in combinations(found.items(), 2):
        if not set(first) & set(second):
            return f"The services {one} and {other} are on different networks, so they are not meant to reach each other."
    if not offline and not closed(project):
        for name, used in found.items():
            if all(_internal(networks.get(network)) for network in used):
                return f"The service {name} is only on an internal network, so it is not meant to reach the internet."
    calls = next((name for name in found if "host-gateway" in str(rows(table(services.get(name)).get("extra_hosts")))), None)
    taken = {}
    for name in found:
        service = table(services.get(name))
        for settings in table(service.get("networks")).values():
            address = table(settings).get("ipv4_address") or table(settings).get("ipv6_address")
            if address:
                return f"The service {name} has the fixed address {address}."
        for there, here in moved(service) if calls else ():
            return f"The service {calls} calls the host, and there the port {here} of {name} is {there}."
        own = ports(service)
        if not own and name != MAIN:
            own = (exposes or {}).get(name, ())
        if own and count(service) > 1:
            return f"The service {name} runs {count(service)} times, and each one uses port {min(own)[0]}."
        for port in sorted(own):
            if taken.setdefault(port, name) != name:
                return f"The services {taken[port]} and {name} both use port {port[0]}."
    return None


def _names(name, service):
    """All names by which other services may call this one."""
    found = [name, service.get("container_name"), service.get("hostname")]
    for settings in table(service.get("networks")).values():
        found += rows(table(settings).get("aliases"))
    return [str(item) for item in found if item]


def _links(service):
    return [str(item).partition(":")[::2] for item in rows(service.get("links"))]


def _hosts(service):
    """The service's own lines for the file with host names: name -> address."""
    found = {}
    for item in rows(service.get("extra_hosts")):
        match = re.match(r"\s*([^=:\s]+)\s*[=:]\s*\[?(.+?)\]?\s*$", str(item))
        if match:
            found[match[1]] = HERE if match[2] == "host-gateway" else match[2]
    return found


def _settings(service):
    """Take the kernel's network settings out of a service. They belong to the network, not to one container."""
    own = service.get("sysctls")
    if own is None:
        return {}
    own = dict(own) if isinstance(own, dict) else dict(str(item).partition("=")[::2] for item in rows(own))
    found = {name: str(own.pop(name)) for name in list(own) if re.fullmatch(r"net(\.[\w-]+)+", name)}
    service["sysctls"] = own
    if not own:
        del service["sysctls"]
    return found


def _limit(service, cpus):
    """Docker refuses a service that may use more CPUs than there are."""
    limits = table(table(table(service.get("deploy")).get("resources")).get("limits"))
    for place in (service, limits):
        asked = number(place.get("cpus"))
        if asked and asked > cpus:
            place["cpus"] = str(cpus) if isinstance(place["cpus"], str) else cpus


def shared(project, offline, command, cpus):
    """Change the project so that all its services use one network. Returns it with the settings that this network needs."""
    services, found, runs = project["services"], members(project), command not in ("build", "pull")
    names, settings = {}, {"net.ipv4.ip_unprivileged_port_start": "0"}  # Docker's own networks allow every port to every user.
    for name in found:
        names.update(dict.fromkeys(_names(name, services[name]), HERE))
    for name, service in services.items():
        if service.get("build") is not None:
            build = service["build"] if isinstance(service["build"], dict) else {"context": service["build"]}
            if build.get("network") != "none":
                build["network"] = "host"
            service["build"] = build
            service.setdefault("image", _image(name))
            if command != "build":
                service.pop("pull_policy", None)  # It is built already, and later there may be no way to the registry.
        if runs and service.get("pull_policy") not in (None, "never"):
            service["pull_policy"] = "missing"  # All images are there by now, whatever the file says about newer ones.
        service.pop("profiles", None)  # Those that are not wanted are gone by now.
        _limit(service, cpus)
        if name not in found:
            continue
        links = _links(service)
        names.update((alias, HERE) for target, alias in links if alias and target in found)
        if links:
            order = service.get("depends_on")
            order = order if isinstance(order, dict) else {item: {"condition": "service_started"} for item in rows(order)}
            service["depends_on"] = {**{target: {"condition": "service_started"} for target, _ in links}, **order}
        settings.update(_settings(service))
    hosts = {}
    for name in found:
        service = services[name]
        own = _hosts(service)
        for key in ("networks", "ports", "expose", "links", "external_links", "mac_address", "extra_hosts"):
            service.pop(key, None)
        if not runs:
            service["network_mode"] = "none"  # It does not matter here, and the holder is not there yet.
        elif offline:
            for key in ("hostname", "domainname", "dns", "dns_opt", "dns_search"):
                service.pop(key, None)
            hosts = {**own, **hosts}
            service["network_mode"] = "service:" + HOLDER
            order = service.get("depends_on")
            order = order if isinstance(order, dict) else {item: {"condition": "service_started"} for item in rows(order)}
            service["depends_on"] = {**order, HOLDER: {"condition": "service_started"}}
        else:
            service["network_mode"] = "host"
            service["extra_hosts"] = [f"{host}:{address}" for host, address in {**names, **own}.items()]
    project.pop("networks", None)
    if offline and found and runs:
        # The image of main is there by now, and Harbor itself needs a shell and sleep in it.
        services[HOLDER] = {
            "image": services[MAIN]["image"], "pull_policy": "never", "network_mode": "none", "hostname": MAIN, "user": "0",
            "entrypoint": ["sh", "-c", "sleep infinity"], "stop_grace_period": "0s", "sysctls": settings,
            "extra_hosts": [f"{host}:{address}" for host, address in {**hosts, **names}.items()]}
        settings = {}
    return project, {} if offline else settings


def main():
    command, way = sys.argv[1:]
    project = json.load(sys.stdin)
    offline = way == "closed" or closed(project)
    reason = problem(project, offline, exposed(project) if command == "up" else None)
    if reason:
        print(reason)
        sys.exit(REFUSED)
    project, settings = shared(project, offline, command, os.cpu_count())
    if command == "up":
        for name, value in settings.items():
            try:
                with open("/proc/sys/" + name.replace(".", "/"), "w") as file:
                    file.write(value)
            except OSError as error:
                print(f"The VM did not take the setting {name}: {error.strerror}", file=sys.stderr)
    json.dump(project, sys.stdout)


if __name__ == "__main__":
    main()
