"""Cluster inventory and matching. All database access uses the scheduler transaction."""
import hashlib
from ipaddress import ip_address
import json
import re
import sqlite3
from time import time
import uuid

from .protocol import Invalid, deployment, integer, labels, nonempty
from .ssh_hosts import CHECK_INTERVAL, CHECK_TIMEOUT


SCHEMA = """
CREATE TABLE IF NOT EXISTS clusters (
    id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT UNIQUE NOT NULL COLLATE NOCASE,
    image TEXT NOT NULL, labels TEXT NOT NULL, version INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS cluster_hosts (
    id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, hostname TEXT NOT NULL,
    ssh_user TEXT, port INTEGER
);
-- A reservation survives deletion of the requesting task and its job.
CREATE TABLE IF NOT EXISTS reservations (
    cluster INTEGER PRIMARY KEY REFERENCES clusters, job INTEGER UNIQUE NOT NULL,
    run TEXT UNIQUE NOT NULL, snapshot TEXT NOT NULL, cleaning INTEGER NOT NULL DEFAULT 0,
    error TEXT, retry REAL NOT NULL DEFAULT 0, manual_cleanup INTEGER NOT NULL DEFAULT 0
);
"""


def initialize(store):
    # Earlier versions selected deployment targets from the shared builder
    # list. Keep the connections and cluster definitions, but never infer
    # permission to run on those machines, even for a pending cleanup.
    if "manual_cleanup" not in {row["name"] for row in store.rows("PRAGMA table_info(reservations)")}:
        store.db.execute("ALTER TABLE reservations ADD COLUMN manual_cleanup INTEGER NOT NULL DEFAULT 0")
        store.db.execute("UPDATE reservations SET manual_cleanup=1")
    if any(row["table"] == "build_hosts" for row in store.rows("PRAGMA foreign_key_list(cluster_members)")):
        store.db.execute("INSERT OR IGNORE INTO build_host_machines SELECT host,machine FROM cluster_members")
        store.db.execute("UPDATE clusters SET version=version+1")
        store.db.execute("DROP TABLE cluster_members")
    store.db.execute("""CREATE TABLE IF NOT EXISTS cluster_members (
        cluster INTEGER NOT NULL REFERENCES clusters ON DELETE CASCADE,
        host INTEGER PRIMARY KEY REFERENCES cluster_hosts,
        machine TEXT UNIQUE NOT NULL, account TEXT NOT NULL
    )""")


def member_key(host):
    # A form may stay open while a connection is edited or an alias changes targets.
    values = [host[key] for key in ("id", "hostname", "ssh_user", "port", "identity")]
    return hashlib.sha256(b"cluster-host:" + json.dumps(values, sort_keys=True).encode()).hexdigest()


def observed(host):
    return (host and "cluster_id" in host and host["status"] == "connected" and host.get("identity")
            and time() - host["checked_at"] <= CHECK_INTERVAL + CHECK_TIMEOUT)


def configure(store, command, data, hosts):
    cluster = None
    if command != "add-cluster":
        cluster = integer(data.get("cluster"), "cluster")
        if command == "confirm-cluster-cleanup":
            run = nonempty(data.get("run"), "Run ID")
            deleted = store.db.execute("DELETE FROM reservations WHERE cluster=? AND run=? AND manual_cleanup=1",
                                       (cluster, run))
            if not deleted.rowcount:
                raise Invalid("No matching run awaiting manual cleanup")
            return {"id": cluster}
        current = store.one("SELECT version FROM clusters WHERE id=?", cluster)
        if current["version"] != integer(data.get("version"), "version"):
            raise Invalid("Cluster changed. Reopen the form.")
        if store.rows("SELECT 1 FROM reservations WHERE cluster=?", cluster):
            raise Invalid("Cluster is reserved or awaiting cleanup")
        if command == "remove-cluster":
            store.db.execute("DELETE FROM clusters WHERE id=?", (cluster,))
            return {"id": cluster}
    name = nonempty(data.get("name"), "Cluster name")
    # Existing rows always have a nonempty image. Only an explicit opt-in
    # can store an empty image and execute repository code on the host.
    if deployment(data) == "bare-metal":
        if data.get("image"):
            raise Invalid("Bare-metal clusters do not use an image")
        image = ""
    else:
        image = nonempty(data.get("image"), "Podman image")
    if len(name) > 100 or not name.isprintable():
        raise Invalid("Enter a printable cluster name up to 100 characters")
    if image and not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_./:@-]{0,255}", image):
        raise Invalid("Enter a local Podman image name or digest")
    members = data.get("members")
    if not isinstance(members, list) or len(members) < 2:
        raise Invalid("Select at least two distinct hosts")
    selected = []
    for member in members:
        if not isinstance(member, dict):
            raise Invalid("Invalid cluster member")
        host = hosts.get(integer(member.get("host"), "host"))
        if not observed(host) or member.get("key") != member_key(host):
            raise Invalid("Host unavailable or changed. Check the connection and reopen the form.")
        selected.append((host["id"], host["identity"]["machine"], host["identity"]["account"]))
    values = (name, image, json.dumps(labels(data.get("labels", []))))
    try:
        if cluster is None:
            cluster = store.db.execute("INSERT INTO clusters(name,image,labels) VALUES(?,?,?)", values).lastrowid
        else:
            store.db.execute("UPDATE clusters SET name=?,image=?,labels=?,version=version+1 WHERE id=?",
                             (*values, cluster))
            store.db.execute("DELETE FROM cluster_members WHERE cluster=?", (cluster,))
        store.db.executemany("INSERT INTO cluster_members(cluster,host,machine,account) VALUES(?,?,?,?)",
                             [(cluster, *entry) for entry in selected])
    except sqlite3.IntegrityError:
        raise Invalid("Use a unique cluster name and distinct machines dedicated to this cluster") from None
    return store.one("SELECT id,version FROM clusters WHERE id=?", cluster)


def inventory(store, hosts):
    clusters = store.rows("""SELECT c.*, r.job,r.cleaning,r.error,
                             CASE WHEN r.manual_cleanup THEN r.snapshot END AS legacy FROM clusters c
                             LEFT JOIN reservations r ON r.cluster=c.id ORDER BY c.id""")
    for cluster in clusters:
        cluster["deployment"] = "podman" if cluster["image"] else "bare-metal"
        cluster["labels"] = json.loads(cluster["labels"])
        members = store.rows("SELECT * FROM cluster_members WHERE cluster=? ORDER BY host", cluster["id"])
        cluster["hosts"] = [member["host"] for member in members]
        cluster["status"] = "available" if len(members) >= 2 else "needs dedicated hosts"
        addresses = set()
        for member in members:
            host = hosts.get(member["host"])
            if not observed(host) or host["cluster_id"] != cluster["id"]:
                cluster["status"] = "host unavailable"
            elif any(host["identity"][key] != member[key] for key in ("machine", "account")):
                cluster["status"] = "identity changed"
            elif not cluster["image"] and not host.get("bare_metal_ready"):
                cluster["status"] = "bare-metal runtime unavailable"
            elif cluster["image"] and (not host.get("image_ready") or host.get("cluster_image") != cluster["image"]):
                cluster["status"] = "image unavailable"
            else:
                address = ip_address(host["identity"]["address"])
                if address.is_loopback or address.is_unspecified or address in addresses:
                    cluster["status"] = "invalid peer addresses"
                addresses.add(address)
        if cluster["job"] is not None:
            cluster["status"] = "cleaning" if cluster["cleaning"] else "reserved"
        if legacy := cluster.pop("legacy"):
            snapshot = json.loads(legacy)
            cluster["status"] = "manual cleanup required"
            cluster["manual_cleanup"] = {"run": snapshot["run"],
                                         "hosts": [node["hostname"] for node in snapshot["nodes"]]}
    return clusters


def capabilities(clusters):
    return [{"name": item["name"], "hosts": len(item["hosts"]), "deployment": item["deployment"],
             "labels": item["labels"], "status": item["status"]}
            for item in clusters]


def match(request, clusters):
    mode = deployment(request)
    suitable = [item for item in clusters if item["deployment"] == mode and len(item["hosts"]) >= request["min_hosts"]
                and set(request["labels"]).issubset(item["labels"])]
    if not suitable:
        return None, f"No {mode} cluster matches the requested host count and labels"
    for item in sorted(suitable, key=lambda item: len(item["hosts"])):
        if item["status"] == "available":
            return item, "Waiting for scheduler capacity"
    return None, "Waiting for " + ", ".join(f"{item['name']} ({item['status']})" for item in suitable)


def reserve(store, job, cluster, hosts):
    assignment = {"name": cluster["name"], "run": uuid.uuid4().hex, "attempt": job["attempts"] + 1,
                  "revision": job["revision"], "hosts": len(cluster["hosts"]), "deployment": cluster["deployment"]}
    nodes = [{key: hosts[host][key] for key in ("id", "cluster_id", "hostname", "ssh_user", "port", "identity")}
             for host in cluster["hosts"]]
    snapshot = {**assignment, "cluster_id": cluster["id"], "nodes": nodes, "image": cluster["image"]}
    store.db.execute("INSERT INTO reservations(cluster,job,run,snapshot) VALUES(?,?,?,?)",
                     (cluster["id"], job["id"], assignment["run"], json.dumps(snapshot)))
    store.db.execute("UPDATE jobs SET assignment=? WHERE id=?", (json.dumps(assignment), job["id"]))
    store.message(job["task"], "scheduler",
                  f"Reserved {cluster['name']} ({cluster['deployment']}, {len(nodes)} hosts) for turn #{job['id']}, "
                  f"attempt {assignment['attempt']}, run {assignment['run']}.", job["revision"], job["id"])
