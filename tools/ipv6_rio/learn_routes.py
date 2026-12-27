#!/usr/bin/env python3
"""Linux/DSM userspace RIO learner. Observe by default; --apply modifies routes."""
import argparse
import ipaddress
import json
import logging
from logging.handlers import RotatingFileHandler
from dataclasses import dataclass
import math
import os
import random
import shutil
import signal
import socket
import struct
import subprocess
import sys
import time

LOG = logging.getLogger("dsm_ra")
VERSION = "1.0.0"
PROTOCOL = "9"  # RTPROT_RA. Ownership is tracked separately; never flush proto ra.
PREFERENCES = {1: "high", 0: "medium", 3: "low"}
# Separate preference tiers so Linux cannot merge different prefs into one ECMP.
PREFERENCE_RANK = {1: 0, 0: 1, 3: 2}
PROBE_TARGET_LIFETIME = 600
MAX_PROBE_TARGETS = 3


def checksum(data):
    if len(data) % 2:
        data += b"\0"
    value = sum(struct.unpack("!%dH" % (len(data) // 2), data))
    while value >> 16:
        value = (value & 0xffff) + (value >> 16)
    return (~value) & 0xffff


def parse_ra(packet, source, destination, hop_limit, include_default=False):
    """Validate RA and return RIOs; malformed option framing rejects the RA."""
    source = ipaddress.IPv6Address(source)
    if not source.is_link_local or hop_limit != 255:
        raise ValueError("RA source must be link-local and hop limit must be 255")
    if len(packet) < 16 or packet[0] != 134 or packet[1] != 0:
        raise ValueError("invalid RA header")
    pseudo = source.packed + ipaddress.IPv6Address(destination).packed
    pseudo += struct.pack("!I3xB", len(packet), 58)
    if checksum(pseudo + packet):
        raise ValueError("invalid ICMPv6 checksum")
    routes = []
    if include_default:
        preference = (packet[5] >> 3) & 3
        routes.append((ipaddress.IPv6Network("::/0"),
                       0 if preference == 2 else preference,
                       struct.unpack("!H", packet[6:8])[0]))
    offset = 16
    while offset < len(packet):
        if offset + 2 > len(packet):
            raise ValueError("truncated option header")
        kind, units = packet[offset:offset + 2]
        size = units * 8
        if not size or offset + size > len(packet):
            raise ValueError("invalid option length")
        option = packet[offset:offset + size]
        offset += size
        if kind != 24:
            continue
        if units not in (1, 2, 3):
            continue
        plen, flags, lifetime = struct.unpack("!BBI", option[2:8])
        preference = (flags >> 3) & 3
        if plen > 128 or plen > (size - 8) * 8 or preference == 2:
            continue
        address = ipaddress.IPv6Address(option[8:].ljust(16, b"\0"))
        prefix = ipaddress.IPv6Network((address, plen), strict=False)
        routes.append((prefix, preference, lifetime))
    return routes


def no_route_destination(packet, source, destination):
    """Extract the quoted destination of an ICMPv6 No Route sent to this host."""
    if len(packet) < 48 or packet[:2] != b"\x01\x00" or packet[8] >> 4 != 6:
        return None
    destination = ipaddress.IPv6Address(destination)
    if destination.is_multicast or packet[16:32] != destination.packed:
        return None
    pseudo = ipaddress.IPv6Address(source).packed + destination.packed
    pseudo += struct.pack("!I3xB", len(packet), 58)
    if checksum(pseudo + packet):
        return None
    target = ipaddress.IPv6Address(packet[32:48])
    if target.is_multicast or target.is_link_local or target.is_unspecified:
        return None
    return target


@dataclass
class Health:
    state: str = "HEALTHY"
    fault: str = ""
    reason: str = "learned"
    last_ra: float = None
    period: float = None
    last_reply: float = None
    last_forward: float = None
    link_misses: int = 0
    forward_misses: int = 0
    successes: int = 0
    recovering_since: float = None
    quiet: bool = False
    samples: int = 0

    @property
    def isolated(self):
        return self.state in ("DOWN", "RECOVERING")

    def change(self, key, state, reason):
        if self.state != state:
            LOG.info("Health %s via %s %s -> %s (%s)", *key, self.state, state, reason)
        self.state, self.reason = state, reason

    def advertise(self, key, now):
        if self.last_ra is not None:
            dt = now - self.last_ra
            if dt > 0.5:
                self.samples += 1
                if not self.quiet or self.period is None:
                    self.period = dt if self.period is None else self.period * .8 + dt * .2
        self.last_ra = now
        if self.quiet:
            LOG.info("RA resumed %s via %s", *key)
            self.quiet = False

    def check_ra(self, key, now, minimum):
        # RIO omission and silence do not cancel an unexpired lease.
        if self.last_ra is None or self.quiet:
            return
        if now - self.last_ra >= max(minimum, (self.period or 0) * 5):
            self.quiet = True
            LOG.warning("RA silent %s via %s for %.1fs", *key, now - self.last_ra)

    def fail(self, key, fault, reason, threshold, immediate=False):
        if fault == "link":
            self.link_misses += 1
            misses = self.link_misses
        else:
            self.forward_misses += 1
            misses = self.forward_misses
        if self.isolated or immediate or misses >= threshold:
            # A simultaneous link outage must not lower the proof required
            # to restore a path which previously failed forwarding.
            if not self.fault or (fault == "forward" and self.forward_misses >= threshold):
                self.fault = fault
            self.successes = 0
            self.recovering_since = None
            self.change(key, "DOWN", reason)
        else:
            self.change(key, "SUSPECT", reason)

    def good(self, key, kind, now, required, delay):
        if kind == "forward":
            self.last_forward = now
            self.forward_misses = 0
        else:
            self.last_reply = now
            self.link_misses = 0
        if not self.isolated:
            if not self.link_misses and not self.forward_misses and self.state == "SUSPECT":
                self.change(key, "HEALTHY", "probe succeeded")
            return
        if self.fault != kind:
            return
        if self.state == "DOWN":
            self.recovering_since = now
            self.change(key, "RECOVERING", kind + " reply")
        self.successes += 1
        if self.successes >= required and now - self.recovering_since >= delay:
            self.link_misses = self.forward_misses = self.successes = 0
            self.fault = ""
            self.recovering_since = None
            self.change(key, "HEALTHY", kind + " verified")


class RouteState:
    def __init__(self, args=None):
        self.entries = {}
        self.health = {}
        self.probe_targets = {}
        self.failures = getattr(args, "failures", 3)
        self.successes = getattr(args, "successes", 3)
        self.restore_delay = getattr(args, "restore_delay", 10)
        self.ra_silence = getattr(args, "ra_silence", 15)
        self.link_interval = getattr(args, "link_interval", 3)
        self.held = set()
        self.quarantine = {}

    def remember_isolation(self):
        for key, (_, expiry) in self.entries.items():
            h = self.health.get(key)
            if h and h.isolated:
                self.quarantine[key] = (h.fault, expiry)

    def update(self, router, routes, now):
        for prefix, preference, lifetime in routes:
            key = (str(prefix), router)
            if lifetime == 0:
                if self.entries.pop(key, None):
                    LOG.info("Withdrawn %s via %s", *key)
                self.health.pop(key, None)
                self.quarantine.pop(key, None)
            else:
                expiry = math.inf if lifetime == 0xffffffff else now + lifetime
                previous = self.entries.get(key)
                if not previous or previous[0] != preference:
                    LOG.info("Learned %s via %s preference=%s lifetime=%s", *key, preference, lifetime)
                self.entries[key] = (preference, expiry)
                h = self.health.setdefault(key, Health())
                fault, until = self.quarantine.pop(key, ("", 0))
                if until > now:
                    h.fault = fault
                    h.change(key, "DOWN", "restart quarantine")
                h.advertise(key, now)

    def neighbor_failure(self, router):
        for key, h in self.health.items():
            if key[1] == router:
                h.fail(key, "link", "NUD FAILED", self.failures, immediate=True)

    def link_result(self, router, ok, now):
        for key, h in self.health.items():
            if key[1] != router:
                continue
            if ok:
                h.good(key, "link", now, self.successes, self.restore_delay)
            elif (h.last_reply is not None or (h.quiet and h.samples >= 3)) and (
                    h.last_forward is None or now - h.last_forward > self.link_interval):
                # Do not evict routers filtering Echo while still announcing.
                h.fail(key, "link", "link echo timeout", self.failures)

    def forwarding_result(self, key, ok, now, reason="forward timeout"):
        h = self.health.get(key)
        if h is None:
            return
        if ok:
            if h.last_reply is None:
                # A pinned reply also proves the first hop is alive.
                h.link_misses = 0
                if h.fault == "link":
                    h.good(key, "link", now, self.successes, self.restore_delay)
                    h.last_reply = None
            h.good(key, "forward", now, self.successes, self.restore_delay)
        elif ok is False:
            h.fail(key, "forward", reason, self.failures)
        else:
            # No peer reached the endpoint. This is not evidence against a BR.
            h.forward_misses = 0
            if h.fault == "forward" and h.state == "RECOVERING":
                h.successes = 0
                h.recovering_since = None
                h.change(key, "DOWN", "forward recovery unconfirmed")
            elif h.state == "SUSPECT" and not h.link_misses:
                h.change(key, "HEALTHY", "no differential loss")

    def forwarding_error(self, source, target, now, installed):
        # Match the reporter against active routes. ESP BRs may use a LAN ULA
        # with the same interface ID as their link-local gateway address.
        source = ipaddress.IPv6Address(source)
        matching = [(prefix, preference, router)
                    for (prefix, preference), routes in installed.items()
                    if ipaddress.IPv6Network(prefix).prefixlen and target in ipaddress.IPv6Network(prefix)
                    for router, _ in routes if self.entries.get((prefix, router), (0, 0))[1] > now]
        if not matching:
            return
        prefix = max(matching, key=lambda row: ipaddress.IPv6Network(row[0]).prefixlen)[0]
        new_target = self.learn_probe_target(prefix, target, now)
        preference = min((p for n, p, _ in matching if n == prefix), key=PREFERENCE_RANK.get)
        gateways = {r for n, p, r in matching if n == prefix and p == preference}
        if source.is_link_local:
            reporters = gateways & {str(source)}
        else:
            reporters = {r for r in gateways
                         if ipaddress.IPv6Address(r).packed[8:] == source.packed[8:]}
        if len(reporters) == 1:
            key = (prefix, reporters.pop())
            self.health[key].fail(key, "forward", "ICMPv6 No Route to " + str(target),
                                  self.failures, immediate=True)
        return new_target

    def learn_probe_target(self, prefix, target, now):
        targets = self.probe_targets.setdefault(prefix, {})
        new = target not in targets
        targets.pop(target, None)
        targets[target] = now + PROBE_TARGET_LIFETIME
        if len(targets) > MAX_PROBE_TARGETS:
            del targets[next(iter(targets))]
        return new

    def selected(self, now, failed=()):
        for key, (_, expiry) in list(self.entries.items()):
            if expiry <= now:
                LOG.info("Expired %s via %s", *key)
                del self.entries[key]
                self.health.pop(key, None)
                continue
            h = self.health.setdefault(key, Health())
            h.check_ra(key, now, self.ra_silence)
        for router in failed:
            self.neighbor_failure(router)
        advertised = {p for p, _ in self.entries}
        self.quarantine = {k: v for k, v in self.quarantine.items() if v[1] > now}
        recovering = {p for (p, r), h in self.health.items() if h.fault == "forward"}
        recovering.update(p for (p, r), (f, _) in self.quarantine.items() if f == "forward")
        for p, targets in list(self.probe_targets.items()):
            recent = {t: expiry for t, expiry in targets.items() if expiry > now or p in recovering}
            if (p in advertised or p in recovering) and recent:
                self.probe_targets[p] = recent
            else:
                del self.probe_targets[p]
        usable = {p: ipaddress.IPv6Network(p) for (p, r) in self.entries
                  if not self.health[p, r].isolated}
        held = set()
        for p in advertised - usable.keys():
            # The last known route must permit NUD even during a full outage.
            if any(ipaddress.IPv6Network(p).subnet_of(n) for n in usable.values()):
                continue
            candidates = [k for k in self.entries if k[0] == p]
            held.add(min(candidates, key=lambda k: (
                self.health[k].state != "RECOVERING", PREFERENCE_RANK[self.entries[k][0]],
                k not in self.held, k[1])))
        for key in held - self.held:
            LOG.warning("Last path retained %s via %s", *key)
        self.held = held
        groups = {}
        for key, (preference, expiry) in self.entries.items():
            if not self.health[key].isolated or key in held:
                groups.setdefault((key[0], preference), []).append((key[1], expiry))
        return {k: tuple(sorted(v)) for k, v in groups.items()}


def parse_kernel_routes(output):
    """Read traditional iproute2 output, including indented IPv6 nexthops.

    No JSON-output dependency: DSM often ships an older iproute2. Return all
    unicast slots, including routes owned by other protocols, for collision checks.
    """
    records = []
    current = None
    for line in output.splitlines():
        tokens = line.split()
        if not tokens:
            continue
        if tokens[0] != "nexthop":
            if tokens[0] == "unicast":
                tokens = tokens[1:]
            try:
                prefix = str(ipaddress.IPv6Network("::/0" if tokens[0] == "default" else tokens[0]))
            except ValueError:
                current = None
                continue
            current = {"prefix": prefix, "metric": 1024, "pref": "medium",
                       "proto": None, "hops": []}
            for field in ("metric", "pref", "proto"):
                if field in tokens:
                    current[field] = tokens[tokens.index(field) + 1]
            current["metric"] = int(current["metric"])
            records.append(current)
        if current is not None and "via" in tokens and "dev" in tokens:
            current["hops"].append((tokens[tokens.index("via") + 1],
                                    tokens[tokens.index("dev") + 1],
                                    int(tokens[tokens.index("weight") + 1])
                                    if "weight" in tokens else 1))
    return records


class RouteWriter:
    def __init__(self, args):
        self.args = args
        self.installed = {}
        self.pending = {}

    def command(self, arguments):
        result = subprocess.run(
            [self.args.ip, "-6"] + arguments,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True,
            timeout=5,
        )
        if result.returncode:
            raise RuntimeError(result.stderr.strip() or "ip route command failed")
        return result.stdout

    def metric(self, preference):
        return self.args.metric + PREFERENCE_RANK[preference]

    def slot(self, records, key):
        prefix, preference = key
        return [r for r in records if r["prefix"] == prefix
                and r["metric"] == self.metric(preference)]

    def owns(self, records, key, hops):
        slot = self.slot(records, key)
        return (len(slot) == 1 and slot[0]["proto"] in (PROTOCOL, "ra")
                and slot[0]["pref"] == PREFERENCES[key[1]]
                and sorted(slot[0]["hops"]) == sorted(
                    (router, self.args.interface, 1) for router, _ in hops))

    def arguments(self, verb, key, hops, now):
        prefix, preference = key
        args = ["route", verb, prefix, "table", self.args.table,
                "proto", PROTOCOL, "metric", str(self.metric(preference)),
                "pref", PREFERENCES[preference]]
        expiry = min(expiry for _, expiry in hops)
        if verb != "del" and not math.isinf(expiry):
            # A group lease ends with its earliest member. sync() rebuilds the
            # remaining group on expiry; no member may extend another's lifetime.
            args += ["expires", str(max(1, math.ceil(expiry - now)))]
        if len(hops) == 1:
            args += ["via", hops[0][0], "dev", self.args.interface]
        else:
            for router, _ in hops:
                args += ["nexthop", "via", router, "dev", self.args.interface, "weight", "1"]
        return args

    def sync(self, desired, now, save=lambda: None):
        records = parse_kernel_routes(self.command(["route", "show", "table", self.args.table]))
        # A write-ahead intent covers crashes/timeouts between the ip command
        # and recording its result. Only adopt an exact matching planned route.
        for key, hops in list(self.pending.items()):
            if self.owns(records, key, hops):
                self.installed[key] = hops
            del self.pending[key]
            save()
        blocked = set()
        for key, previous in list(self.installed.items()):
            if not self.owns(records, key, previous):
                # Expired, removed, or changed externally. Never replace a route
                # whose complete signature no longer matches our journal.
                LOG.warning("Missing or changed route %s metric=%s, releasing ownership", key[0], self.metric(key[1]))
                del self.installed[key]
                save()
                continue
            if key not in desired:
                try:
                    self.command(self.arguments("del", key, previous, now))
                    LOG.info("Removed %s pref=%s", key[0], PREFERENCES[key[1]])
                    records = [r for r in records if r not in self.slot(records, key)]
                    del self.installed[key]
                    save()
                except (RuntimeError, subprocess.TimeoutExpired) as error:
                    LOG.warning("Remove %s: %s", key, error)
                    blocked.add(key)
        for key, hops in desired.items():
            if key in blocked:
                continue
            previous = self.installed.get(key)
            if previous == hops:
                continue
            if previous is None and self.slot(records, key):
                LOG.warning("Route slot %s metric=%s already exists; leaving it untouched",
                            key[0], self.metric(key[1]))
                continue
            try:
                self.pending[key] = hops
                save()  # If durable intent fails, do not issue the mutation.
                self.command(self.arguments("replace" if previous else "add", key, hops, now))
                self.installed[key] = hops
                del self.pending[key]
                save()
                renew = previous and [r for r, _ in previous] == [r for r, _ in hops]
                LOG.log(logging.DEBUG if renew else logging.INFO,
                        "Installed %s pref=%s via %s", key[0], PREFERENCES[key[1]],
                        ",".join(router for router, _ in hops))
            except (RuntimeError, subprocess.TimeoutExpired) as error:
                LOG.error("Install %s: %s", key, error)

    def failed_neighbors(self):
        failed = set()
        output = self.command(["neigh", "show", "dev", self.args.interface])
        for line in output.splitlines():
            fields = line.split()
            if "FAILED" in fields:
                failed.add(str(ipaddress.IPv6Address(fields[0])))
        return failed

    def relearn_failed_neighbor(self, router, packet):
        """Use a validated RA's Ethernet SLLAO to resume ordinary kernel NUD.

        Called only for FAILED routers with live advertisements. An unsolicited
        RA gives link-layer information, not a REACHABLE confirmation.
        """
        offset = 16
        while offset < len(packet):
            kind, units = packet[offset:offset + 2]
            if kind == 1 and units == 1:
                address = packet[offset + 2:offset + 8]
                if address == bytes(6) or address[0] & 1:
                    return False
                self.command(["neigh", "replace", router, "lladdr",
                              ":".join("%02x" % byte for byte in address),
                              "nud", "stale", "dev", self.args.interface, "router"])
                return True
            offset += units * 8
        return False


class Journal:
    """Same-boot recovery of advertisement deadlines and route ownership."""
    def __init__(self, path, args, state, writer, boot_id):
        self.path, self.args, self.state, self.writer = path, args, state, writer
        self.targets = {}
        self.scope = [boot_id, args.interface, args.table, args.metric]

    def load(self):
        try:
            with open(self.path) as stream:
                data = json.load(stream)
        except FileNotFoundError:
            return
        if not isinstance(data, dict) or not isinstance(data.get("scope"), list) or len(data["scope"]) != 4:
            raise ValueError("invalid journal scope")
        if data["scope"][0] != self.scope[0]:
            return  # Monotonic deadlines and kernel routes do not survive reboot.
        if data.get("version") != 1:
            raise ValueError("unsupported journal version")
        if data["scope"] != self.scope and not data.get("installed") and not data.get("pending"):
            return  # A clean shutdown leaves no owned routes to reinterpret.
        if data["scope"] != self.scope:
            raise RuntimeError("Journal scope/version changed; use the previous configuration to clean up first")
        # Build temporary maps: never partially restore a corrupt journal.
        entries, installed, pending = {}, {}, {}
        for prefix, router, pref, expiry in data["entries"]:
            prefix = str(ipaddress.IPv6Network(prefix))
            router = str(ipaddress.IPv6Address(router))
            if pref not in PREFERENCES or not ipaddress.IPv6Address(router).is_link_local:
                raise ValueError("invalid journal route")
            entries[(prefix, router)] = (pref, math.inf if expiry is None else float(expiry))
        for name, target in (("installed", installed), ("pending", pending)):
            for prefix, pref, hops in data.get(name, []):
                if pref not in PREFERENCES:
                    raise ValueError("invalid journal preference")
                key = (str(ipaddress.IPv6Network(prefix)), pref)
                restored = tuple((str(ipaddress.IPv6Address(r)), math.inf if e is None else float(e))
                                 for r, e in hops)
                if not restored or any(not ipaddress.IPv6Address(r).is_link_local for r, _ in restored):
                    raise ValueError("invalid journal nexthops")
                target[key] = restored
        self.state.entries, self.writer.installed = entries, installed
        self.writer.pending = pending

        # Optional fields preserve v1 compatibility. A clean shutdown saves
        # quarantines separately but never reinstalls a withdrawn/expired RIO.
        self.state.health = {key: Health() for key in entries}
        now = time.monotonic()
        for record in data.get("health", []):
            key = (str(ipaddress.IPv6Network(record["prefix"])),
                   str(ipaddress.IPv6Address(record["router"])))
            if key not in entries:
                continue
            h = Health(**{name: record[name] for name in Health.__dataclass_fields__ if name in record})
            if h.state not in ("HEALTHY", "SUSPECT", "DOWN", "RECOVERING"):
                raise ValueError("invalid journal health state")
            if h.isolated:
                if h.fault not in ("link", "forward"):
                    raise ValueError("invalid journal fault")
                h.state, h.successes, h.recovering_since = "DOWN", 0, None
            self.state.health[key] = h
        for p, r, fault, expiry in data.get("quarantine", []):
            until = math.inf if expiry is None else float(expiry)
            if until > now and fault in ("link", "forward"):
                self.state.quarantine[str(ipaddress.IPv6Network(p)), str(ipaddress.IPv6Address(r))] = (fault, until)
        for prefix, target, expiry in data.get("probe_targets", []):
            network, addr = ipaddress.IPv6Network(prefix), ipaddress.IPv6Address(target)
            if network.prefixlen and addr in network and not (addr.is_multicast or addr.is_link_local):
                self.state.probe_targets.setdefault(str(network), {})[addr] = expiry

    def save(self):
        finite = lambda value: None if math.isinf(value) else value
        data = {"version": 1, "scope": self.scope,
                "saved_at": time.time(), "saved_mono": time.monotonic(),
                "quarantine": [[p, r, f, finite(e)] for (p, r), (f, e) in self.state.quarantine.items()],
                "health": [dict(vars(h), prefix=p, router=r,
                                misses=max(h.link_misses, h.forward_misses),
                                targets=list(map(str, self.targets.get(p, ()))))
                           for (p, r), h in self.state.health.items() if (p, r) in self.state.entries],
                "probe_targets": [[p, str(t), expiry] for p, targets in self.state.probe_targets.items()
                                  for t, expiry in targets.items()],
                "entries": [[p, r, pref, finite(e)]
                            for (p, r), (pref, e) in self.state.entries.items()],
                "installed": [[p, pref, [[r, finite(e)] for r, e in hops]]
                              for (p, pref), hops in self.writer.installed.items()],
                "pending": [[p, pref, [[r, finite(e)] for r, e in hops]]
                            for (p, pref), hops in self.writer.pending.items()]}
        temporary = self.path + ".tmp"
        with open(temporary, "w") as stream:
            json.dump(data, stream, allow_nan=False)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, self.path)


def allowed_prefix(prefix, args):
    if prefix.prefixlen == 0:
        return args.allow_default_route
    return (not prefix.network_address.is_multicast
            and not prefix.network_address.is_link_local
            and any(prefix.subnet_of(network) for network in args.prefix))


def connected_peers(path="/proc/net/tcp6"):
    """Read only established remote IPv6 addresses. No network enumeration."""
    with open(path) as f:
        for line in f:
            fields = line.split()
            if len(fields) < 4 or fields[3] != "01":
                continue
            try:
                raw = bytes.fromhex(fields[2].split(":")[0])
                addr = ipaddress.IPv6Address(struct.pack("!4I", *struct.unpack("=4I", raw)))
            except (ValueError, struct.error):
                continue
            if not (addr.ipv4_mapped or addr.is_link_local or addr.is_loopback or addr.is_multicast):
                yield addr


def targets_for(state, args, now):
    prefixes = sorted({ipaddress.IPv6Network(p) for p, _ in state.entries if p != "::/0"},
                      key=lambda n: -n.prefixlen)
    if not prefixes:
        return {}
    if args.auto_targets:
        try:
            for t in sorted(set(connected_peers())):
                network = next((n for n in prefixes if t in n), None)
                if network is not None:
                    p = str(network)
                    known = state.probe_targets.get(p, {})
                    if t in known or len(known) < MAX_PROBE_TARGETS or min(known.values()) <= now:
                        state.learn_probe_target(p, t, now)
        except OSError as exc:
            LOG.debug("Cannot read established IPv6 peers: %s", exc)
    result = {}
    for n in prefixes:
        p = str(n)
        candidates = list(args.probe_target) + list(reversed(state.probe_targets.get(p, {})))
        result[p] = list(dict.fromkeys(t for t in candidates
                                       if next((net for net in prefixes if t in net), None) == n))[:MAX_PROBE_TARGETS]
    return result


class Probes:
    """One link probe per router, and bounded, MAC-pinned comparative rounds."""
    def __init__(self, args, sock, index, packet_socket):
        self.args, self.icmp, self.index = args, sock, index
        self.socket = packet_socket
        self.links = {}
        self.pending = {}
        self.results = {}
        self.deadline = None
        self.round_start = 0
        self.targets = {}
        self.next_link = self.next_forward = 0

    def close(self):
        if self.socket is not None:
            self.socket.close()

    def send_links(self, state, now):
        self.next_link = now + self.args.link_interval
        if not state.entries:
            self.next_link = now
        for r in sorted({r for _, r in state.entries}):
            token = os.urandom(8)
            try:
                self.icmp.sendto(b"\x80\0\0\0" + token + b"rio-link", (r, 0, 0, self.index))
                self.links[token] = (r, now + self.args.probe_timeout)
            except OSError as exc:
                LOG.debug("Cannot send link probe via %s: %s", r, exc)

    def send_forward(self, state, writer, now):
        self.round_start = now
        self.next_forward = now + self.args.probe_interval
        targets = targets_for(state, self.args, now)
        for p, addresses in targets.items():
            if set(addresses) != set(self.targets.get(p, ())):
                LOG.info("Probe targets %s %s", p, ",".join(map(str, addresses)) or "none")
        self.targets = targets
        if not state.entries:
            self.next_forward = now
        if self.socket is None or not any(self.targets.values()):
            return
        neighbors = {}
        for line in writer.command(["neigh", "show", "dev", self.args.interface]).splitlines():
            fields = line.split()
            if "lladdr" in fields and "FAILED" not in fields:
                neighbors[str(ipaddress.IPv6Address(fields[0]))] = bytes.fromhex(
                    fields[fields.index("lladdr") + 1].replace(":", ""))
        for prefix, targets in self.targets.items():
            for target in targets:
                try:
                    fields = writer.command(["route", "get", str(target), "oif", self.args.interface]).split()
                    source = ipaddress.IPv6Address(fields[fields.index("src") + 1])
                    if source.is_link_local or source.is_unspecified or source == target:
                        continue
                except (RuntimeError, ValueError, IndexError, subprocess.TimeoutExpired) as error:
                    LOG.debug("Probe source for %s: %s", target, error)
                    continue
                for key in state.entries:
                    p, router = key
                    mac = neighbors.get(router)
                    if p != prefix or not mac or len(mac) != 6:
                        continue  # Link Echo drives ordinary neighbor resolution.
                    token = os.urandom(4)
                    while token in self.pending:
                        token = os.urandom(4)
                    payload = b"\x80\0\0\0" + token + b"thread-rio"
                    pseudo = source.packed + target.packed + struct.pack("!I3xB", len(payload), 58)
                    payload = payload[:2] + struct.pack("!H", checksum(pseudo + payload)) + payload[4:]
                    packet = struct.pack("!IHBB", 6 << 28, len(payload), 58, 64)
                    packet += source.packed + target.packed + payload
                    try:
                        self.socket.sendto(packet, (self.args.interface, 0x86dd, 0, 0, mac))
                    except OSError as exc:
                        LOG.debug("Cannot send probe via %s: %s", router, exc)
                        continue
                    self.pending[token] = (source, target, key)
                    self.results[key, target] = "timeout"
        if self.results:
            self.deadline = time.monotonic() + self.args.probe_timeout

    def receive(self, packet, source, destination, state, now):
        if packet[:2] == b"\x81\0":
            if packet[12:] == b"rio-link":
                token = packet[4:12]
                sent = self.links.get(token)
                if sent and sent[0] == source and now <= sent[1]:
                    del self.links[token]
                    state.link_result(source, True, now)
                return True
            if packet[8:] != b"thread-rio":
                return False
            token = packet[4:8]
            probe = self.pending.get(token)
            if probe and str(probe[0]) == destination and str(probe[1]) == source and now <= self.deadline:
                self.results[probe[2], probe[1]] = "ok"
                del self.pending[token]
            return True
        if packet[:1] != b"\x01" or len(packet) < 56 or packet[14] != 58 or packet[48:50] != b"\x80\0":
            return False
        # Do not mistake a late ICMP error for a passive failure of real traffic.
        token = packet[52:56]
        probe = self.pending.get(token)
        if not probe or packet[16:48] != probe[0].packed + probe[1].packed:
            return packet[56:66] == b"thread-rio"
        if no_route_destination(packet, source, destination) == probe[1]:
            self.results[probe[2], probe[1]] = "no-route"
            del self.pending[token]
        return True

    def finish(self, state, now):
        for token, (router, expiry) in list(self.links.items()):
            if now >= expiry:
                del self.links[token]
                state.link_result(router, False, now)
        if self.deadline is None or now < self.deadline:
            return
        reached = {(key[0], target) for (key, target), result in self.results.items()
                   if result == "ok" and key in state.entries}
        for key in sorted({k for k, _ in self.results}):
            results = {t: result for (k, t), result in self.results.items()
                       if k == key and (key[0], t) in reached}
            # One vote per path per round. A sleeping endpoint or an isolated
            # missed reply cannot condemn an otherwise forwarding router.
            if "ok" in results.values():
                state.forwarding_result(key, True, now)
                h = state.health.get(key)
                if h and h.fault == "forward" and h.state == "RECOVERING":
                    self.next_forward = min(self.next_forward, self.round_start + self.args.link_interval)
            elif results:
                h = state.health.get(key)
                if h and not h.isolated:
                    # Confirm a suspected black hole soon after the timeout.
                    self.next_forward = min(self.next_forward, now + 0.4)
                reason = "peer reached " + ",".join("%s (%s)" % pair for pair in results.items())
                state.forwarding_result(key, False, now, reason)
            else:
                state.forwarding_result(key, None, now)
        self.pending.clear()
        self.results.clear()
        self.deadline = None

    def tick(self, state, writer, now):
        self.finish(state, now)
        if now >= self.next_link:
            self.send_links(state, now)
        if self.deadline is None and now >= self.next_forward:
            self.send_forward(state, writer, now)


def open_socket(interface):
    index = socket.if_nametoindex(interface)
    sock = socket.socket(socket.AF_INET6, socket.SOCK_RAW, socket.IPPROTO_ICMPV6)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_BINDTODEVICE, interface.encode() + b"\0")
    sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_RECVPKTINFO, 1)
    sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_RECVHOPLIMIT, 1)
    sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_MULTICAST_IF, index)
    sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_MULTICAST_HOPS, 255)
    sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_UNICAST_HOPS, 255)
    # Linux ICMP6_FILTER: receive RA and Destination Unreachable.
    mask = [0xffffffff] * 8
    for kind in (1, 129, 134):
        mask[kind >> 5] &= ~(1 << (kind & 31))
    sock.setsockopt(socket.IPPROTO_ICMPV6, 1, struct.pack("=8I", *mask))
    sock.settimeout(0.2)
    return sock, index


def run(args):
    if sys.platform != "linux":
        raise RuntimeError("Run this tool on Linux/DSM, not on the Windows build PC")
    import fcntl
    lock = None
    journal = None
    if args.apply:
        lock = open("/var/run/thread-rio-%s.lock" % args.interface, "a")
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            LOG.info("Another learner already runs on %s", args.interface)
            return
    if args.apply:
        events = RotatingFileHandler(args.event_log, maxBytes=1024 * 1024, backupCount=4, encoding="utf-8")
        events.setLevel(logging.INFO)
        events.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
        LOG.addHandler(events)
    sock, index = open_socket(args.interface)
    probe = None
    if args.apply:
        try:
            packet_socket = socket.socket(socket.AF_PACKET, socket.SOCK_DGRAM)
            packet_socket.setblocking(False)
        except OSError as error:
            LOG.warning("MAC-pinned probes disabled, link Echo still active: %s", error)
            packet_socket = None
        probe = Probes(args, sock, index, packet_socket)
    writer = RouteWriter(args)
    state = RouteState(args)
    stop = [False]
    for signum in (signal.SIGTERM, signal.SIGINT):
        signal.signal(signum, lambda *_: stop.__setitem__(0, True))
    if args.apply:
        with open("/proc/sys/kernel/random/boot_id") as stream:
            boot_id = stream.read().strip()
        journal = Journal(args.state_file, args, state, writer, boot_id)
        journal.load()
        state.entries = {key: value for key, value in state.entries.items()
                         if allowed_prefix(ipaddress.IPv6Network(key[0]), args)
                         and (not args.router or key[1] in args.router)}
        state.health = {k: h for k, h in state.health.items() if k in state.entries}
        state.selected(time.monotonic())
        journal.save()
    LOG.info("RIO health v%s link=%ss timeout=%ss forward=%ss failures=%s successes=%s hold=%ss",
             VERSION, args.link_interval, args.probe_timeout, args.probe_interval, args.failures,
             args.successes, args.restore_delay)
    LOG.info("%s on %s; prefixes=%s; default-route=%s; routers=%s",
             "APPLY" if args.apply else "OBSERVE (no route changes)", args.interface,
             ",".join(map(str, args.prefix)), args.allow_default_route,
             ",".join(args.router) or "any link-local RA source")
    next_rs = time.monotonic() + random.uniform(0, 1)
    solicitations = 0
    next_neighbors = 0
    next_sync = next_snapshot = 0
    previous = None
    last_health = None
    failed = set()
    try:
        while not stop[0]:
            now = time.monotonic()
            if now >= next_rs:
                try:
                    sock.sendto(struct.pack("!BBHI", 133, 0, 0, 0), ("ff02::2", 0, 0, index))
                except OSError as error:
                    LOG.warning("Router solicitation: %s", error)
                solicitations += 1
                next_rs = now + 4 if solicitations < 3 else (
                    now + args.rs_interval if args.rs_interval else math.inf)
            try:
                packet, ancillary, flags, peer = sock.recvmsg(65535, 256)
                source = str(ipaddress.IPv6Address(peer[0].split("%")[0]))
                destination, received_index, hop_limit = None, None, None
                for level, kind, data in ancillary:
                    if level == socket.IPPROTO_IPV6 and kind == socket.IPV6_PKTINFO:
                        destination = socket.inet_ntop(socket.AF_INET6, data[:16])
                        received_index = struct.unpack("=I", data[16:20])[0]
                    elif level == socket.IPPROTO_IPV6 and kind == socket.IPV6_HOPLIMIT:
                        hop_limit = struct.unpack("=i", data)[0]
                if flags & (socket.MSG_TRUNC | socket.MSG_CTRUNC) or received_index != index or destination is None:
                    raise ValueError("truncated ICMPv6 or missing/wrong receive interface")
                if probe and probe.receive(packet, source, destination, state, time.monotonic()):
                    pass
                elif packet[:1] == b"\x01":
                    if args.apply:
                        target = no_route_destination(packet, source, destination)
                        if target is not None:
                            if state.forwarding_error(source, target, time.monotonic(), writer.installed):
                                probe.next_forward = 0
                elif packet[:1] == b"\x86":
                    if args.router and source not in args.router:
                        raise ValueError("RA source not allowed")
                    routes = parse_ra(packet, source, destination, hop_limit, args.allow_default_route)
                    allowed = []
                    for prefix, preference, lifetime in routes:
                        if allowed_prefix(prefix, args):
                            allowed.append((prefix, preference, lifetime))
                            LOG.debug("RA %s: %s preference=%s lifetime=%s", source, prefix, preference, lifetime)
                    state.update(source, allowed, time.monotonic())
                    if args.apply and source in failed and any(
                            router == source for _, router in state.entries):
                        try:
                            if writer.relearn_failed_neighbor(source, packet):
                                failed.discard(source)
                        except (RuntimeError, subprocess.TimeoutExpired) as error:
                            LOG.warning("Relearn neighbor %s: %s", source, error)

            except socket.timeout:
                pass
            except ValueError as error:
                LOG.debug("Ignored ICMPv6: %s", error)
            now = time.monotonic()
            if now >= next_neighbors:
                try:
                    failed = writer.failed_neighbors()
                    for router in failed:
                        state.neighbor_failure(router)
                except (RuntimeError, OSError, ValueError, subprocess.TimeoutExpired) as error:
                    LOG.warning("Read neighbors (keeping last state): %s", error)
                next_neighbors = now + args.neighbor_interval
            state.selected(now)
            if probe:
                try:
                    probe.tick(state, writer, now)
                except (RuntimeError, OSError, ValueError, IndexError, subprocess.TimeoutExpired) as error:
                    LOG.warning("Forwarding probes: %s", error)
                now = time.monotonic()
                desired = state.selected(now)
                journal.targets = probe.targets
                health = {k: (h.state, h.fault, h.quiet, h.successes, h.last_reply is not None, h.last_forward is not None) for k, h in state.health.items()}
                if previous != desired or now >= next_sync:
                    try:
                        writer.sync(desired, now, journal.save)
                    except (RuntimeError, subprocess.TimeoutExpired) as error:
                        LOG.error("Read routes: %s", error)
                    previous = desired
                    next_sync = now + 1
                if health != last_health or now >= next_snapshot:
                    journal.save()
                    last_health = health
                    next_snapshot = now + 20
    finally:
        if probe:
            probe.close()
        sock.close()
        if args.apply:
            try:
                writer.sync({}, time.monotonic(), journal.save)
            except (RuntimeError, subprocess.TimeoutExpired) as error:
                LOG.error("Cleanup (journal retained for restart): %s", error)
            state.remember_isolation()
            state.entries.clear()
            journal.save()
        if lock:
            lock.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--version", action="version", version=VERSION)
    parser.add_argument("--interface", default="ovs_eth2")
    parser.add_argument("--router", action="append", default=[], help="Optional allowed link-local RA source; repeatable")
    parser.add_argument("--table", default="main", help="IPv6 route table (default: main)")
    parser.add_argument("--metric", type=int, default=1024,
                        help="Metric base; high/medium/low use base/base+1/base+2")
    parser.add_argument("--prefix", action="append", default=[],
                        help="Allowed containing prefix; repeatable (default: fc00::/7, any length)")
    parser.add_argument("--allow-default-route", action="store_true",
                        help="Also learn RA header defaults, overridden by valid ::/0 RIOs")
    parser.add_argument("--state-file", help="Ownership/recovery journal (default: /run/thread-rio-INTERFACE-TABLE.json)")
    parser.add_argument("--neighbor-interval", type=float, default=2,
                        help="Seconds between reads of kernel NUD state (default: 2)")
    parser.add_argument("--probe-interval", type=float, default=10,
                        help="Seconds between comparative forwarding rounds (default: 10)")
    parser.add_argument("--link-interval", type=float, default=3)
    parser.add_argument("--probe-timeout", type=float, default=1)
    parser.add_argument("--failures", type=int, default=3)
    parser.add_argument("--successes", type=int, default=3)
    parser.add_argument("--restore-delay", type=float, default=10)
    parser.add_argument("--ra-silence", type=float, default=15)
    parser.add_argument("--probe-target", action="append", default=[], help="Repeatable IPv6 endpoint")
    parser.add_argument("--no-auto-targets", dest="auto_targets", action="store_false",
                        help="Do not learn probe destinations from established TCP connections")
    parser.add_argument("--event-log", help="Rotating health log, default STATE_FILE.events")
    parser.add_argument("--rs-interval", type=float, default=0,
                        help="Optional recurring RS interval after initial 3 solicitations (default: disabled)")
    parser.add_argument("--ip", default=shutil.which("ip") or "/sbin/ip")
    parser.add_argument("--apply", action="store_true", help="Install routes; otherwise only observe")
    parser.add_argument("--debug", action="store_true")
    args = parser.parse_args()
    if args.failures < 1 or args.successes < 1:
        parser.error("probe thresholds must be positive")
    for key in ("link_interval", "probe_timeout", "ra_silence", "restore_delay"):
        value = getattr(args, key)
        if not math.isfinite(value) or value < 0 or (not value and key != "restore_delay"):
            parser.error("invalid " + key)
    if args.probe_timeout >= args.link_interval:
        parser.error("--probe-timeout must be shorter than --link-interval")
    if not 1 <= args.metric <= 0xffffffff - 2:
        parser.error("--metric must be between 1 and 4294967293")
    if not math.isfinite(args.neighbor_interval) or args.neighbor_interval <= 0:
        parser.error("--neighbor-interval must be positive and finite")
    if not math.isfinite(args.probe_interval) or args.probe_interval <= 0:
        parser.error("--probe-interval must be positive and finite")
    if not math.isfinite(args.rs_interval) or (args.rs_interval != 0 and args.rs_interval < 4):
        parser.error("--rs-interval must be 0 or at least 4 seconds")
    try:
        args.probe_target = [ipaddress.IPv6Address(t) for t in args.probe_target]
        if any(t.is_multicast or t.is_unspecified or t.is_link_local or t.is_loopback
               or t.ipv4_mapped or "%" in str(t) for t in args.probe_target):
            parser.error("probe targets must be routable unicast IPv6 endpoints")
        args.prefix = [ipaddress.IPv6Network(p) for p in args.prefix or ["fc00::/7"]]
    except ValueError as error:
        parser.error(str(error))
    if not args.interface or "/" in args.interface:
        parser.error("invalid interface")
    if not args.state_file:
        if any(c not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_.:-"
               for c in args.interface + args.table):
            parser.error("use --state-file for interface/table names containing special characters")
        args.state_file = "/run/thread-rio-%s-%s.json" % (args.interface, args.table)
    args.event_log = args.event_log or args.state_file + ".events"
    if os.path.realpath(args.event_log) in (os.path.realpath(args.state_file), os.path.realpath(args.state_file + ".tmp")):
        parser.error("event log and journal must be separate")
    for i, router in enumerate(args.router):
        try:
            address = ipaddress.IPv6Address(router)
        except ValueError as error:
            parser.error(str(error))
        if not address.is_link_local or "%" in router:
            parser.error("--router must be a link-local IPv6 address without a zone suffix")
        args.router[i] = str(address)
    logging.basicConfig(level=logging.DEBUG if args.debug else logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")
    try:
        run(args)
    except (OSError, ValueError, KeyError, TypeError, RuntimeError, subprocess.TimeoutExpired) as error:
        LOG.error("%s", error)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
