"""Cluster inventory and matching. All database access uses the scheduler transaction."""
import hashlib
from ipaddress import ip_address
import json
import sqlite3
from time import time
import uuid

from .protocol import Invalid, allows_repository, deployment, integer, labels, nonempty, validate_slice_name
from .ssh_hosts import CHECK_INTERVAL, CHECK_TIMEOUT, host_key


SCHEMA = """
CREATE TABLE IF NOT EXISTS clusters (
    id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT UNIQUE NOT NULL COLLATE NOCASE,
    slice TEXT NOT NULL, labels TEXT NOT NULL, version INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS cluster_hosts (
    id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, hostname TEXT NOT NULL,
    ssh_user TEXT, port INTEGER
);
-- A reservation survives deletion of the requesting task and its job.
CREATE TABLE IF NOT EXISTS reservations (
    cluster INTEGER PRIMARY KEY REFERENCES clusters, job INTEGER UNIQUE NOT NULL,
    run TEXT UNIQUE NOT NULL, snapshot TEXT NOT NULL, cleaning INTEGER NOT NULL DEFAULT 0,
    error TEXT, retry REAL NOT NULL DEFAULT 0, manual_cleanup INTEGER NOT NULL DEFAULT 0,
    uncertain_repository TEXT
);
"""


def initialize(store):
    if "image" in {row["name"] for row in store.rows("PRAGMA table_info(clusters)")}:
        # An image or an old opt-in to bare metal grants no permission to update YDB.
        store.db.execute("ALTER TABLE clusters RENAME COLUMN image TO slice")
        store.db.execute("UPDATE clusters SET slice='',version=version+1")
    store.db.execute("CREATE UNIQUE INDEX IF NOT EXISTS ydb_slices ON clusters(slice) WHERE slice!=''")
    # Earlier versions selected deployment targets from the shared builder
    # list. Keep the connections and cluster definitions, but never infer
    # permission to run on those machines, even for a pending cleanup.
    reservation_columns = {row["name"] for row in store.rows("PRAGMA table_info(reservations)")}
    if "manual_cleanup" not in reservation_columns:
        store.db.execute("ALTER TABLE reservations ADD COLUMN manual_cleanup INTEGER NOT NULL DEFAULT 0")
    if "uncertain_repository" not in reservation_columns:
        store.db.execute("ALTER TABLE reservations ADD COLUMN uncertain_repository TEXT")
    if any(row["table"] == "build_hosts" for row in store.rows("PRAGMA foreign_key_list(cluster_members)")):
        store.db.execute("INSERT OR IGNORE INTO build_host_machines SELECT host,machine FROM cluster_members")
        store.db.execute("UPDATE clusters SET version=version+1")
        store.db.execute("DROP TABLE cluster_members")
    store.db.execute("""CREATE TABLE IF NOT EXISTS cluster_members (
        cluster INTEGER NOT NULL REFERENCES clusters ON DELETE CASCADE,
        host INTEGER PRIMARY KEY REFERENCES cluster_hosts,
        machine TEXT UNIQUE NOT NULL, account TEXT NOT NULL
    )""")
    store.db.execute("""CREATE TABLE IF NOT EXISTS cluster_member_addresses (
        cluster INTEGER NOT NULL REFERENCES clusters ON DELETE CASCADE,
        machine TEXT NOT NULL, address TEXT NOT NULL, PRIMARY KEY(cluster, machine, address)
    )""")
    retain_observed_addresses(store)
    # On upgrade, the reservation may be the only remaining record of a member's IP.
    for node in store.reservation_nodes():
        if node["identity"].get("address"):
            remember_addresses(store, node["identity"]["machine"], node["hostname"], node["identity"]["address"])


def retain_observed_addresses(store, cluster=None):
    # A failed probe can hide a verified alias before dedication. Keep both
    # endpoints with the member even if the observing connection is removed.
    for field in ("hostname", "address"):
        store.db.execute(f"""INSERT OR IGNORE INTO cluster_member_addresses(cluster,machine,address)
                             SELECT m.cluster,m.machine,o.{field} FROM cluster_members m
                             JOIN observed_addresses o ON o.machine=m.machine
                             WHERE ? IS NULL OR m.cluster=?""", (cluster, cluster))


def remember_addresses(store, machine, *addresses):
    # Ownership follows the machine across SSH accounts and connections. Resolve
    # it when the probe returns, since membership or recovery may have ended.
    owners = {row["cluster"] for row in store.rows("SELECT cluster FROM cluster_members WHERE machine=?", machine)}
    if not owners:
        # Legacy reservations have no corresponding cluster_members rows.
        owners = {node["cluster_id"] for node in store.reservation_nodes(recovery_only=True)
                  if node["identity"]["machine"] == machine}
    store.db.executemany("INSERT OR IGNORE INTO cluster_member_addresses(cluster,machine,address) VALUES(?,?,?)",
                         [(cluster, machine, host_key(address)) for cluster in owners for address in addresses])


def release_unowned_addresses(store, cluster):
    store.db.execute("""DELETE FROM cluster_member_addresses WHERE cluster=? AND machine NOT IN
                        (SELECT machine FROM cluster_members WHERE cluster=?)""", (cluster, cluster))


def member_key(host):
    # A form may stay open while a connection is edited or an alias changes targets.
    values = [host[key] for key in ("id", "hostname", "ssh_user", "port", "identity")]
    return hashlib.sha256(b"cluster-host:" + json.dumps(values, sort_keys=True).encode()).hexdigest()


def observed(host):
    return (host and "cluster_id" in host and host["status"] == "connected" and host.get("identity")
            and time() - host["checked_at"] <= CHECK_INTERVAL + CHECK_TIMEOUT)


def configure(store, command, data, hosts):
    cluster = None
    current = {}
    if command != "add-cluster":
        cluster = integer(data.get("cluster"), "cluster")
        if command == "confirm-cluster-cleanup":
            run = nonempty(data.get("run"), "Run ID")
            store.db.execute("""UPDATE jobs SET uncertain=0 WHERE id IN
                                (SELECT job FROM reservations WHERE cluster=? AND run=? AND manual_cleanup=1)""",
                             (cluster, run))
            deleted = store.db.execute("DELETE FROM reservations WHERE cluster=? AND run=? AND manual_cleanup=1",
                                       (cluster, run))
            if not deleted.rowcount:
                raise Invalid("No matching run awaiting manual cleanup")
            release_unowned_addresses(store, cluster)
            return {"id": cluster}
        current = store.one("SELECT version,repositories FROM clusters WHERE id=?", cluster)
        if current["version"] != integer(data.get("version"), "version"):
            raise Invalid("Cluster changed. Reopen the form.")
        if store.rows("SELECT 1 FROM reservations WHERE cluster=?", cluster):
            raise Invalid("Cluster is reserved or awaiting cleanup")
        if command == "remove-cluster":
            store.db.execute("DELETE FROM clusters WHERE id=?", (cluster,))
            return {"id": cluster}
    name = nonempty(data.get("name"), "Cluster name")
    deployment(data)
    if "image" in data:
        raise Invalid("YDB clusters do not use an image")
    slice_name = validate_slice_name(data.get("slice"))
    if len(name) > 100 or not name.isprintable():
        raise Invalid("Enter a printable cluster name up to 100 characters")
    members = data.get("members")
    if not isinstance(members, list) or not members:
        raise Invalid("Select at least one dedicated YDB host")
    selected = []
    for member in members:
        if not isinstance(member, dict):
            raise Invalid("Invalid cluster member")
        host = hosts.get(integer(member.get("host"), "host"))
        if not observed(host) or member.get("key") != member_key(host):
            raise Invalid("Host unavailable or changed. Check the connection and reopen the form.")
        if ":" in host["hostname"]:
            raise Invalid("Use a DNS name or SSH alias for IPv6 hosts with ydbd_slice")
        selected.append((host["id"], host["identity"]["machine"], host["identity"]["account"]))
    values = (name, slice_name, json.dumps(labels(data.get("labels", []))), store.resource_repositories(data, current))
    try:
        if cluster is None:
            cluster = store.db.execute("INSERT INTO clusters(name,slice,labels,repositories) VALUES(?,?,?,?)",
                                       values).lastrowid
        else:
            store.db.execute("UPDATE clusters SET name=?,slice=?,labels=?,repositories=?,version=version+1 WHERE id=?",
                             (*values, cluster))
            store.db.execute("DELETE FROM cluster_members WHERE cluster=?", (cluster,))
        store.db.executemany("INSERT INTO cluster_members(cluster,host,machine,account) VALUES(?,?,?,?)",
                             [(cluster, *entry) for entry in selected])
        release_unowned_addresses(store, cluster)
        retain_observed_addresses(store, cluster)
        # Other connections may already have observed more addresses for these machines.
        machines = {machine for _, machine, _ in selected}
        for host in hosts.values():
            if (identity := host.get("identity")) and identity["machine"] in machines:
                remember_addresses(store, identity["machine"], host["hostname"], identity["address"])
    except sqlite3.IntegrityError:
        raise Invalid("Use a unique cluster name, YDB slice and distinct machines dedicated to this cluster") from None
    return store.one("SELECT id,version FROM clusters WHERE id=?", cluster)


def inventory(store, hosts):
    clusters = store.rows("""SELECT c.*, r.job,r.cleaning,r.error,
                             CASE WHEN r.manual_cleanup THEN r.snapshot END AS legacy FROM clusters c
                             LEFT JOIN reservations r ON r.cluster=c.id ORDER BY c.id""")
    for cluster in clusters:
        cluster["slice"] = cluster["slice"] or None
        cluster["deployment"] = "ydb" if cluster["slice"] else None
        cluster["labels"] = json.loads(cluster["labels"])
        cluster["repositories"] = json.loads(cluster["repositories"])
        members = store.rows("SELECT * FROM cluster_members WHERE cluster=? ORDER BY host", cluster["id"])
        cluster["hosts"] = [member["host"] for member in members]
        cluster["status"] = "available" if members else "needs dedicated hosts"
        addresses = set()
        for member in members:
            host = hosts.get(member["host"])
            if not observed(host) or host["cluster_id"] != cluster["id"]:
                cluster["status"] = "host unavailable"
            elif any(host["identity"][key] != member[key] for key in ("machine", "account")):
                cluster["status"] = "identity changed"
            elif not host.get("ydb_ready"):
                cluster["status"] = "YDB installation unavailable"
            else:
                address = ip_address(host["identity"]["address"])
                if address.is_loopback or address.is_unspecified or address in addresses:
                    cluster["status"] = "invalid peer addresses"
                addresses.add(address)
        if not cluster["slice"]:
            cluster["status"] = "needs YDB configuration"
        if cluster["job"] is not None:
            cluster["status"] = "cleaning" if cluster["cleaning"] else "reserved"
        if legacy := cluster.pop("legacy"):
            snapshot = json.loads(legacy)
            cluster["status"] = "manual recovery required" if cluster["slice"] else "manual cleanup required"
            cluster["manual_cleanup"] = {"run": snapshot["run"],
                                         "hosts": [node["hostname"] for node in snapshot["nodes"]]}
    return clusters


def capabilities(clusters, repository):
    return [{"name": item["name"], "hosts": len(item["hosts"]), "deployment": item["deployment"],
             "labels": item["labels"], "status": item["status"]}
            for item in clusters if allows_repository(item, repository)]


def match(request, clusters, repository):
    if request.get("deployment") != "ydb":
        return None, "Generic deployments have been retired. Submit a YDB experiment."
    suitable = [item for item in clusters if allows_repository(item, repository) and item["deployment"] == "ydb"
                and ("slice" not in request or item["slice"] == request["slice"])
                and len(item["hosts"]) >= request["min_hosts"]
                and set(request["labels"]).issubset(item["labels"])]
    if not suitable:
        return None, "No YDB cluster allowed for this repository matches the requested slice, host count and labels"
    for item in sorted(suitable, key=lambda item: len(item["hosts"])):
        if item["status"] == "available":
            return item, "Waiting for scheduler capacity"
    return None, "Waiting for " + ", ".join(f"{item['name']} ({item['status']})" for item in suitable)


def reserve(store, job, cluster, hosts, artifact):
    assignment = {"name": cluster["name"], "slice": cluster["slice"], "run": uuid.uuid4().hex,
                  "attempt": job["attempts"] + 1, "revision": job["revision"],
                  "hosts": len(cluster["hosts"]), "deployment": cluster["deployment"]}
    nodes = [{key: hosts[host][key] for key in ("id", "cluster_id", "hostname", "ssh_user", "port", "identity")}
             for host in cluster["hosts"]]
    assignment.update(artifact)
    if artifact["artifact"]:
        store.db.execute("INSERT INTO build_readers VALUES(?,?)", (assignment["run"], artifact["artifact"]))
        store.db.execute("UPDATE artifacts SET used=? WHERE token=?", (time(), artifact["artifact"]))
    snapshot = {**assignment, "repository": job["repository"], "cluster_id": cluster["id"], "nodes": nodes}
    store.db.execute("INSERT INTO reservations(cluster,job,run,snapshot) VALUES(?,?,?,?)",
                     (cluster["id"], job["id"], assignment["run"], json.dumps(snapshot)))
    store.db.execute("UPDATE jobs SET assignment=? WHERE id=?", (json.dumps(assignment), job["id"]))
    store.message(job["task"], "scheduler",
                  f"Reserved {cluster['name']} ({cluster['deployment']}, {len(nodes)} hosts) for turn #{job['id']}, "
                  f"attempt {assignment['attempt']}, run {assignment['run']}.", job["revision"], job["id"])
