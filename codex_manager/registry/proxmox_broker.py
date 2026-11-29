#!/usr/bin/python3
"""Provision fixed test slots through a trusted, TLS-verified Proxmox API."""

import argparse
import base64
from datetime import datetime, timezone
import fcntl
import http.client
import ipaddress
import json
import os
from pathlib import Path
import re
import socket
import sqlite3
import ssl
import subprocess
import sys
from urllib.parse import quote, urlencode
from uuid import UUID, NAMESPACE_URL, uuid5

MAX_BODY = 262144
SAFE = re.compile(r"[A-Za-z0-9_.-]+\Z")


class BrokerError(Exception):
    pass


class APIUnavailable(BrokerError):
    pass


class APIError(BrokerError):
    def __init__(self, status, reason=""):
        self.status = status
        self.reason = reason
        super().__init__("Infrastructure API request failed.")


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise BrokerError("Duplicate JSON field.")
        result[key] = value
    return result


def parse_request(raw):
    data = json.loads(raw, object_pairs_hook=unique_object)
    fields = {"version", "action", "project_id", "request_id", "profile", "external_id"}
    if not isinstance(data, dict) or data.get("action") not in ("create", "reconcile", "delete"):
        raise BrokerError("Invalid broker request.")
    if data["action"] == "create":
        fields.add("expires_at")
    if set(data) != fields or type(data["version"]) is not int or data["version"] != 1 or data["profile"] != "linux-test":
        raise BrokerError("Invalid broker request.")
    for key in ("project_id", "request_id"):
        if not isinstance(data[key], str) or str(UUID(data[key])) != data[key]:
            raise BrokerError("Invalid ownership identifier.")
    identifier = "pve-" + str(uuid5(NAMESPACE_URL, data["project_id"] + "/" + data["request_id"]))
    if data["external_id"] not in (None, identifier) or data["action"] == "delete" and data["external_id"] is None:
        raise BrokerError("Resource ownership mismatch.")
    return data, identifier


def load_config(path):
    config = json.loads(Path(path).read_text(), object_pairs_hook=unique_object)
    required = {"state_dir", "node", "template_vmid", "bridge", "slots", "username", "tls_server_name", "ca_file", "api_token_file"}
    optional = {"unix_socket", "api_host", "api_port", "storage", "pool", "ssh_port", "max_ttl_seconds", "pve_firewall"}
    if not isinstance(config, dict) or not required <= set(config) or set(config) - required - optional:
        raise BrokerError("Invalid broker configuration.")
    for key in ("node", "bridge", "username", "storage", "pool"):
        if key in config and (not isinstance(config[key], str) or not SAFE.fullmatch(config[key])):
            raise BrokerError("Invalid broker configuration.")
    if not re.fullmatch(r"[a-z_][a-z0-9_-]{0,31}", config["username"]):
        raise BrokerError("Invalid guest username.")
    for key in ("state_dir", "ca_file", "api_token_file", "unix_socket"):
        if key in config and not Path(config[key]).is_absolute():
            raise BrokerError("Broker paths must be absolute.")
    if not config.get("unix_socket") and not config.get("api_host"):
        raise BrokerError("An API transport is required.")
    if type(config["template_vmid"]) is not int or config["template_vmid"] < 100:
        raise BrokerError("Invalid template identifier.")
    seen_ids, seen_ips = set(), set()
    if not isinstance(config["slots"], list) or not config["slots"]:
        raise BrokerError("No test slots configured.")
    for slot in config["slots"]:
        if not isinstance(slot, dict) or set(slot) != {"vmid", "ip", "cidr"}:
            raise BrokerError("Invalid test slot.")
        interface = ipaddress.ip_interface(f'{slot["ip"]}/{slot["cidr"]}')
        if interface.version != 4 or str(interface.ip) != slot["ip"] or interface.ip in (interface.network.network_address, interface.network.broadcast_address):
            raise BrokerError("Invalid guest address.")
        if type(slot["vmid"]) is not int or slot["vmid"] < 100 or slot["vmid"] == config["template_vmid"] or slot["vmid"] in seen_ids or slot["ip"] in seen_ips:
            raise BrokerError("Duplicate or invalid test slot.")
        seen_ids.add(slot["vmid"])
        seen_ips.add(slot["ip"])
    config.setdefault("pve_firewall", True)
    if type(config["pve_firewall"]) is not bool:
        raise BrokerError("Invalid firewall toggle.")
    if config.get("storage"):
        raise BrokerError("Linked clones inherit template storage; omit storage.")
    for key, default, maximum in (("ssh_port", 22, 65535), ("api_port", 8006, 65535), ("max_ttl_seconds", 86400, 604800)):
        config.setdefault(key, default)
        if type(config[key]) is not int or not 1 <= config[key] <= maximum:
            raise BrokerError("Invalid broker limit.")
    return config


class TLSConnection(http.client.HTTPSConnection):
    def __init__(self, config):
        self.config = config
        context = ssl.create_default_context(cafile=config["ca_file"])
        super().__init__(config["tls_server_name"], config["api_port"], context=context, timeout=4)

    def connect(self):
        if self.config.get("unix_socket"):
            transport = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            transport.settimeout(self.timeout)
            transport.connect(self.config["unix_socket"])
        else:
            transport = socket.create_connection((self.config["api_host"], self.port), self.timeout)
        try:
            self.sock = self._context.wrap_socket(transport, server_hostname=self.host)
        except BaseException:
            transport.close()
            raise


class ProxmoxAPI:
    def __init__(self, config):
        self.config = config
        token = Path(config["api_token_file"]).read_text().strip()
        if not token.startswith("PVEAPIToken=") or any(character.isspace() for character in token):
            raise BrokerError("Invalid API token file.")
        self.authorization = token

    def call(self, method, path, values=None):
        connection = TLSConnection(self.config)
        headers = {"Authorization": self.authorization}
        body = None
        if method in ("POST", "PUT"):
            body = json.dumps(values or {}, separators=(",", ":"))
            headers["Content-Type"] = "application/json"
        try:
            try:
                connection.connect()
            except OSError as error:
                raise APIUnavailable("Could not connect to Proxmox.") from error
            connection.request(method, "/api2/json" + path, body, headers)
            response = connection.getresponse()
            raw = response.read(MAX_BODY + 1)
            if len(raw) > MAX_BODY:
                raise BrokerError("Infrastructure response exceeded its limit.")
            if response.status != 200:
                raise APIError(response.status, response.reason)
            result = json.loads(raw, object_pairs_hook=unique_object)
            if not isinstance(result, dict) or "data" not in result:
                raise BrokerError("Invalid infrastructure response.")
            return result["data"]
        finally:
            connection.close()


class Broker:
    def __init__(self, config, api=None):
        self.config = config
        self.api = api or ProxmoxAPI(config)
        self.root = Path(config["state_dir"])
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        if self.root.is_symlink() or self.root.stat().st_uid != os.getuid() or self.root.stat().st_mode & 0o077:
            raise BrokerError("Broker state directory is not private.")
        self.database = self.root / "resources.sqlite3"
        self.base = "/nodes/" + quote(config["node"], safe="")
        with self.connect() as db:
            db.execute("CREATE TABLE IF NOT EXISTS resources (request TEXT PRIMARY KEY, project TEXT NOT NULL, external_id TEXT UNIQUE NOT NULL, slot TEXT, phase TEXT NOT NULL, expires_at TEXT, upid TEXT, hostkey TEXT, guest_pid INTEGER)")

    def connect(self):
        db = sqlite3.connect(self.database, timeout=1)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA synchronous=FULL")
        return db

    def save(self, row, **changes):
        allowed = {"slot", "phase", "expires_at", "upid", "hostkey", "guest_pid"}
        if not set(changes) <= allowed:
            raise BrokerError("Invalid receipt update.")
        with self.connect() as db:
            db.execute("UPDATE resources SET " + ",".join(key + "=?" for key in changes) + " WHERE request=? AND project=? AND external_id=?", (*changes.values(), row["request"], row["project"], row["external_id"]))
        row.update(changes)

    def marker(self, row):
        return f'codex-manager:v1 project={row["project"]} request={row["request"]} external={row["external_id"]}'

    def path(self, row):
        return self.base + "/qemu/" + str(json.loads(row["slot"])["vmid"])

    def owned(self, row, *, waiting_for_clone=False):
        try:
            config = self.api.call("GET", self.path(row) + "/config")
        except APIError as error:
            vmid = json.loads(row["slot"])["vmid"]
            expected = f"Configuration file 'nodes/{self.config['node']}/qemu-server/{vmid}.conf' does not exist"
            if error.status not in (403, 404) and (error.status != 500 or error.reason.strip() != expected):
                raise
            # Proxmox removes the guest ACL on delete. Confirm the cluster
            # has released the VMID before treating a denied read as absent.
            free_id = self.api.call("GET", f"/cluster/nextid?vmid={vmid}")
            if str(free_id) != str(vmid):
                raise BrokerError("Proxmox did not confirm that the VM ID is free.")
            return None
        if waiting_for_clone and isinstance(config, dict) and config.get("lock") == "clone" and not config.get("description"):
            return config
        if not isinstance(config, dict) or config.get("description") != self.marker(row):
            raise BrokerError("Refusing to change a resource with foreign ownership.")
        return config

    def task_pending(self, row):
        if not row["upid"]:
            return False
        status = self.api.call("GET", self.base + "/tasks/" + quote(row["upid"], safe="") + "/status")
        if status.get("status") != "stopped":
            return True
        self.save(row, upid=None)
        if status.get("exitstatus") != "OK":
            raise BrokerError("Infrastructure task failed; receipt retained.")
        return False

    def task(self, row, action, method, path, values=None):
        self.owned_required(row)
        # The phase reaches disk before the remote side effect. A lost response
        # is recovered by inspecting this exact VMID and ownership marker.
        self.save(row, phase=action)
        result = self.api.call(method, path, values)
        if isinstance(result, str) and result.startswith("UPID:"):
            self.save(row, upid=result)

    def owned_required(self, row):
        config = self.owned(row)
        if config is None:
            raise BrokerError("Owned guest is missing.")
        return config

    def keypair(self, row):
        directory = self.root / row["request"]
        directory.mkdir(mode=0o700, exist_ok=True)
        if directory.is_symlink() or directory.stat().st_uid != os.getuid() or directory.stat().st_mode & 0o077:
            raise BrokerError("Request key directory is not private.")
        private = directory / "id_ed25519"
        if not private.exists():
            temporary = directory / "key-new"
            for item in (temporary, Path(str(temporary) + ".pub")):
                item.unlink(missing_ok=True)
            subprocess.run(["/usr/bin/ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(temporary)], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=3, env={"PATH": "/usr/bin:/bin"})
            os.replace(str(temporary) + ".pub", str(private) + ".pub")
            os.replace(temporary, private)
        if private.is_symlink() or private.stat().st_mode & 0o077:
            raise BrokerError("Request private key is not protected.")
        return private, Path(str(private) + ".pub").read_text().strip()

    def remove_keys(self, row):
        directory = self.root / row["request"]
        if not directory.exists():
            return
        if directory.is_symlink() or directory.stat().st_uid != os.getuid():
            raise BrokerError("Request key directory ownership changed.")
        for name in ("id_ed25519", "id_ed25519.pub", "known_hosts", "key-new", "key-new.pub"):
            (directory / name).unlink(missing_ok=True)
        if not any(directory.iterdir()):
            directory.rmdir()

    def reserve(self, data, identifier):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            found = db.execute("SELECT * FROM resources WHERE request=?", (data["request_id"],)).fetchone()
            if found:
                row = dict(found)
                if row["project"] != data["project_id"] or row["external_id"] != identifier:
                    raise BrokerError("Request belongs to a different project.")
                return row
            if data["action"] == "delete":
                raise BrokerError("No owned resource reservation.")
            db.execute("INSERT INTO resources(request, project, external_id, phase) VALUES (?, ?, ?, 'absent')", (data["request_id"], data["project_id"], identifier))
            return dict(db.execute("SELECT * FROM resources WHERE request=?", (data["request_id"],)).fetchone())

    def allocate(self, row):
        with self.connect() as db:
            active = {json.loads(item[0])["vmid"] for item in db.execute("SELECT slot FROM resources WHERE slot IS NOT NULL AND phase != 'deleted'")}
        for slot in self.config["slots"]:
            if slot["vmid"] not in active:
                self.save(row, slot=json.dumps(slot, sort_keys=True), phase="clone")
                return
        raise BrokerError("No test VM slot is available.")

    def request(self, data, identifier):
        with (self.root / "broker.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            row = self.reserve(data, identifier)
            now = datetime.now(timezone.utc)
            if data["action"] == "create":
                expiry = datetime.fromisoformat(data["expires_at"])
                if expiry.utcoffset() is None or (expiry - now).total_seconds() > self.config["max_ttl_seconds"]:
                    raise BrokerError("Invalid VM expiry.")
                canonical = expiry.astimezone(timezone.utc).isoformat()
                if row["expires_at"] and row["expires_at"] != canonical:
                    raise BrokerError("VM expiry cannot be changed by replay.")
                if row["phase"] != "deleted" and not row["expires_at"]:
                    self.save(row, expires_at=canonical)
                if row["phase"] == "absent" and expiry > now:
                    self.allocate(row)
            expired = row["expires_at"] and datetime.fromisoformat(row["expires_at"]) <= now
            if row["phase"] != "deleted" and (data["action"] == "delete" or expired):
                if row["phase"] == "clone-submitted":
                    self.save(row, phase="delete-clone-submitted")
                elif row["phase"] not in ("delete-clone-submitted", "deleting", "stopping", "destroying"):
                    self.save(row, phase="deleting")
            if row["phase"] not in ("absent", "deleted"):
                self.advance(row)
            phase = row["phase"]
            if phase in ("absent", "ready", "deleted"):
                state = phase
            elif phase in ("deleting", "delete-clone-submitted", "stopping", "destroying"):
                state = "deleting"
            else:
                state = "provisioning"
            ssh = None
            if state == "ready":
                ssh = {"host": json.loads(row["slot"])["ip"], "port": self.config["ssh_port"], "username": self.config["username"], "host_key": row["hostkey"]}
            return {"version": 1, "project_id": row["project"], "request_id": row["request"], "profile": "linux-test", "external_id": row["external_id"], "state": state, "ssh": ssh}

    def advance(self, row):
        if self.task_pending(row):
            return
        phase = row["phase"]
        if not row["slot"]:
            self.remove_keys(row)
            self.save(row, phase="deleted")
            return
        if phase in ("clone-submitted", "delete-clone-submitted"):
            config = self.owned(row, waiting_for_clone=True)
            if config is None or config.get("lock"):
                # Proxmox can accept the clone before its worker creates the
                # guest config. Keep the reservation if the reply was lost.
                raise BrokerError("Clone outcome is unknown; reservation retained.")
            phase = "configure" if phase == "clone-submitted" else "deleting"
            self.save(row, phase=phase)
        else:
            config = self.owned(row)
        if phase in ("deleting", "stopping", "destroying"):
            if config is None:
                self.remove_keys(row)
                self.save(row, phase="deleted", upid=None)
                return
            if config.get("lock"):
                return
            status = self.api.call("GET", self.path(row) + "/status/current")
            if status.get("status") != "stopped":
                self.task(row, "stopping", "POST", self.path(row) + "/status/stop")
            else:
                self.task(row, "destroying", "DELETE", self.path(row))
            return
        if phase == "clone":
            if config is None:
                template = self.api.call("GET", self.base + f'/qemu/{self.config["template_vmid"]}/config')
                if not template.get("template"):
                    raise BrokerError("Configured source is not a template.")
                values = {"newid": json.loads(row["slot"])["vmid"], "name": "cm-test-" + row["request"][:8], "full": 0, "description": self.marker(row)}
                if self.config.get("pool"):
                    values["pool"] = self.config["pool"]
                self.save(row, phase="clone-submitted")
                try:
                    result = self.api.call("POST", self.base + f'/qemu/{self.config["template_vmid"]}/clone', values)
                except APIUnavailable:
                    self.save(row, phase="clone")
                    raise
                except APIError as error:
                    if error.status in (400, 401, 403, 404):
                        self.save(row, phase="clone")
                    raise
                if not isinstance(result, str) or not result.startswith("UPID:"):
                    raise BrokerError("Clone did not return a task identifier.")
                self.save(row, phase="clone", upid=result)
                return
            if config.get("lock"):
                return
            self.save(row, phase="configure")
            return
        if config is None:
            raise BrokerError("Owned guest is missing.")
        if config.get("lock"):
            return
        if phase == "configure":
            status = self.api.call("GET", self.path(row) + "/status/current")
            if status.get("status") != "stopped":
                raise BrokerError("Guest started before isolation was configured.")
            _, public = self.keypair(row)
            slot = json.loads(row["slot"])
            values = {"net0": "virtio,bridge=" + self.config["bridge"] + ",firewall=" + str(int(self.config.get("pve_firewall", True))), "ipconfig0": f'ip={slot["ip"]}/{slot["cidr"]}', "ciuser": self.config["username"], "sshkeys": quote(public, safe=""), "ciupgrade": 0, "agent": "enabled=1", "onboot": 0}
            inherited = [key for key in config if re.fullmatch(r"net[1-9][0-9]*|ipconfig[1-9][0-9]*", key) or key in ("cicustom", "cipassword", "hookscript", "args")]
            if inherited:
                values["delete"] = ",".join(sorted(inherited))
            checked = self.owned_required(row)
            if checked.get("digest"):
                values["digest"] = checked["digest"]
            self.api.call("PUT", self.path(row) + "/config", values)
            self.save(row, phase="start")
            return
        if phase == "start":
            slot = json.loads(row["slot"])
            network = dict(part.split("=", 1) for part in config.get("net0", "").split(",") if "=" in part)
            if network.get("bridge") != self.config["bridge"] or config.get("ipconfig0") != f'ip={slot["ip"]}/{slot["cidr"]}' or config.get("ciupgrade") not in (0, "0") or config.get("ciuser") != self.config["username"] or any(re.fullmatch(r"net[1-9][0-9]*", key) or key in ("cicustom", "hookscript", "args") for key in config):
                raise BrokerError("Guest isolation configuration changed.")
            status = self.api.call("GET", self.path(row) + "/status/current")
            if status.get("status") == "stopped":
                self.task(row, "booting", "POST", self.path(row) + "/status/start")
            else:
                self.save(row, phase="booting")
            return
        if phase == "booting":
            if self.api.call("GET", self.path(row) + "/status/current").get("status") == "stopped":
                self.save(row, phase="start")
                return
            self.owned_required(row)
            result = self.api.call("POST", self.path(row) + "/agent/exec", {"command": ["/usr/bin/cat", "/etc/ssh/ssh_host_ed25519_key.pub"]})
            if not isinstance(result, dict) or type(result.get("pid")) is not int:
                raise BrokerError("Guest agent returned no process identifier.")
            self.save(row, phase="hostkey", guest_pid=result["pid"])
            return
        if phase == "hostkey":
            try:
                result = self.api.call("GET", self.path(row) + "/agent/exec-status?" + urlencode({"pid": row["guest_pid"]}))
            except APIError:
                self.save(row, phase="booting", guest_pid=None)
                raise
            if not result.get("exited"):
                return
            if result.get("exitcode") != 0 or result.get("out-truncated"):
                self.save(row, phase="booting", guest_pid=None)
                raise BrokerError("Guest host key is unavailable.")
            output = result.get("out-data", "")
            if not isinstance(output, str) or len(output) > 4096:
                raise BrokerError("Guest host key output is invalid.")
            key = output.strip().split()
            if len(key) < 2 or key[0] != "ssh-ed25519":
                raise BrokerError("Guest host key is invalid.")
            raw = base64.b64decode(key[1], validate=True)
            if len(raw) != 51 or raw[:19] != b"\x00\x00\x00\x0bssh-ed25519\x00\x00\x00\x20":
                raise BrokerError("Guest host key is invalid.")
            hostkey = " ".join(key[:2])
            with self.connect() as db:
                duplicate = db.execute("SELECT 1 FROM resources WHERE hostkey=? AND request != ?", (hostkey, row["request"])).fetchone()
            if duplicate:
                raise BrokerError("Guest reused another request's SSH host key.")
            self.save(row, phase="probe", hostkey=hostkey, guest_pid=None)
            return
        if phase in ("probe", "ready"):
            self.probe(row)
            self.save(row, phase="ready")

    def probe(self, row):
        private, _ = self.keypair(row)
        host, port = json.loads(row["slot"])["ip"], self.config["ssh_port"]
        known = private.parent / "known_hosts"
        target = host if port == 22 else f"[{host}]:{port}"
        known.write_text(f'{target} {row["hostkey"]}\n')
        known.chmod(0o600)
        command = ["/usr/bin/ssh", "-F", "/dev/null", "-i", str(private), "-p", str(port), "-o", "ForwardAgent=no", "-o", "ForwardX11=no", "-o", "PermitLocalCommand=no", "-o", "IdentitiesOnly=yes", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes", "-o", "UserKnownHostsFile=" + str(known), "-o", "GlobalKnownHostsFile=/dev/null", "-o", "ConnectTimeout=3", "-o", "ProxyCommand=none", "-o", "ClearAllForwardings=yes", self.config["username"] + "@" + host, "/usr/bin/true"]
        self.owned_required(row)
        subprocess.run(command, check=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=4, env={"PATH": "/usr/bin:/bin"}, cwd="/")

    def expire(self):
        with self.connect() as db:
            rows = list(db.execute("SELECT project, request, external_id FROM resources WHERE expires_at IS NOT NULL AND expires_at <= ? AND phase != 'deleted'", (datetime.now(timezone.utc).isoformat(),)))
        failed = False
        for row in rows:
            try:
                self.request({"action": "delete", "project_id": row["project"], "request_id": row["request"]}, row["external_id"])
            except (BrokerError, OSError, ValueError, subprocess.SubprocessError):
                failed = True
        return 1 if failed else 0


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", default="/etc/codex-manager/proxmox.json")
    parser.add_argument("--expire", action="store_true")
    args = parser.parse_args()
    os.umask(0o077)
    try:
        broker = Broker(load_config(args.config))
        if args.expire:
            return broker.expire()
        raw = sys.stdin.buffer.read(4097)
        if len(raw) > 4096:
            raise BrokerError("Request exceeded its limit.")
        data, identifier = parse_request(raw)
        result = broker.request(data, identifier)
        sys.stdout.write(json.dumps(result, separators=(",", ":")))
        return 0
    except (BrokerError, OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError, subprocess.SubprocessError, http.client.HTTPException):
        sys.stderr.write("Proxmox broker request failed; reconcile the retained reservation.\n")
        return 1


if __name__ == "__main__":
    sys.exit(main())
