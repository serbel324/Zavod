# Deploy a YDB developer slice with Zavod

The deployment unit is one existing YDB installation. Every run updates the binary on **all** its hosts, restarts services, checks the database, and executes a YQL query. Expect downtime. Use disposable development data and a trusted, isolated network.

| Where | Responsibilities |
| --- | --- |
| Shared Linux build server | Build a trusted revision under the build user's private directory. Keep cluster credentials and installation tools off this server. |
| Zavod controller | Hold trusted tools, slice descriptions, reviewed builds and SSH keys. Schedule deployments and run the YDB CLI. |
| Dedicated Linux hosts | Run one YDB slice exclusively. Never share them with a builder, another user, another slice or another Zavod instance. |

## 1. Prepare the controller

Use the single-file, bare-metal developer slice format from `ydb/tools/ydbd_slice`. The controller needs Python 3.10+, OpenSSH, rsync, and a private executable temporary filesystem with room for a copy of `ydbd`. Choose an operator-controlled directory outside repositories and agent worktrees. The service must be able to read it. Keep the inputs immutable while jobs run. A checksum detects corruption, and the operator is responsible for authenticating the build and its source.

Build the controller tools from a **trusted** YDB checkout for the controller's OS and architecture. The SSH adapter targets the command forms in YDB commit `ba947c643979` (`ydb/tools/ydbd_slice/nodes.py` and `handlers.py`). Check compatibility before upgrading that tool independently of the server binary. The following example uses a Linux controller. Run the build in your private checkout or build environment.

```sh
umask 077
mkdir -p "$HOME/zavod-ydb/bin" "$HOME/zavod-ydb/slices" "$HOME/zavod-ydb/revisions"
cd /path/to/trusted/ydb
./ya make -r ydb/tools/ydbd_slice/bin ydb/apps/ydb
install -m 755 ydb/tools/ydbd_slice/bin/ydbd_slice "$HOME/zavod-ydb/bin/ydbd_slice"
install -m 755 ydb/apps/ydb/ydb "$HOME/zavod-ydb/bin/ydb"
```

Start `python3 -m zavod.server` from the Zavod checkout. Open **Clusters → Controller settings** and enter the absolute server path, for example `/home/operator/zavod-ydb`. Zavod saves this directory for all clusters and uses it for new deployments. Active deployments keep their original path. Clear the field to remove the setting. If upgrading, save the previous controller path here once.

For Compose, mount the controller directory read-only into the container, for example at `/opt/ydb`, enter that container path in **Controller settings** and provide Linux tools readable and executable by the container's `node` user. The Docker image includes SSH and rsync. The YDB tools come from the operator.

## 2. Check the installation and record its topology

Use **one** domain, up to one database, and a storage service on every selected host. The standard templates with dynamic slots and `/Root/testdb` work with this layout. A static-only domain uses `/DomainName`. Use the default plaintext gRPC port 2135 or set `grpc.port`. The YDB CLI runs with an empty home and no inherited credentials. Only use test installations that allow this access. Restrict connectivity to the experiment network, including addresses returned by YDB discovery. Keep secrets and sensitive data out of queries, output, and slice descriptions. Process profiles, NUMA pinning and separate v2 configuration files are unsupported.

For an existing slice use its **actual** installation YAML. For new infrastructure, see [initial provisioning](#initial-provisioning) first. Use the real DNS names as SSH destinations. Each entry must match exactly one registered hostname. Avoid raw IPv6 literals in slice hostnames. A DNS name can resolve to IPv6.

From the Zavod checkout on the controller, convert the reviewed YAML into the controller's JSON copy. The script reads the directory from the running Zavod server and writes to that path locally. For a read-only container mount, run it where the same path is writable or prepare the file on a separate controller and copy it into the mounted directory. JSON is a YAML subset. Only the conversion workstation needs PyYAML, and a `.json` source needs no additional packages.

```sh
scripts/prepare-ydb-slice.py pair /path/to/pair.yaml node1.example.test node2.example.test
```

This checks the supplied host list, prints the database, port and components, and writes `slices/pair.json` under the configured directory. It refuses to overwrite a file. To change topology, retire the old definition while idle, review the new description, and use a new slice name.

1. Give each dedicated machine a distinct `/etc/machine-id`, Python 3.8+, rsync and a non-root SSH account. Provision the YDB service units and a readable, executable regular file at `/Berkanavt/kikimr/bin/kikimr`. The account needs noninteractive sudo for the slice's rsync receiver, service management, and dynamic slot configuration. Treat this account as privileged.
2. On each **dedicated** host, as that SSH user, run `mkdir -m 700 ~/.zavod-cluster-hosts`. For network homes, provision a private directory on local storage and set `ZAVOD_CLUSTER_HOST_LOCK_DIR` to its absolute path in every remote SSH session. Keep the account identity file intact. Never create this directory on a build server.
3. On the controller, provision the SSH credentials and verify the host keys for all targets in advance. Use direct connections. In **Clusters**, choose **Add cluster host** for each connection. Check the machine identities and wait for successful probes and YDB installation checks. A successful probe alone does not establish database health or sudo permissions.
4. Choose **Add cluster**, give it a display name, enter `pair` as the **YDB slice name** and select exactly those two hosts. Optionally add labels such as `ssd`. A single-host slice is also supported. A host must be removed from its idle cluster before its connection can be changed.

Zavod blocks matching build hostnames and observed machine identities, including known SSH aliases. It cannot discover other users, unobserved aliases or other controllers. The operator must enforce exclusive allocation.

## 3. Choose how to supply the pinned revision

### Automatic builds

Automatic execution is off by default. **Enabling a checkout trusts its committed code, including agent changes, to execute as the build account.** Use only trusted sources, a dedicated build account without deployment credentials, and reviewed SSH configuration. A build server needs no YDB cluster access. Restrict its allowed repositories in **Build Hosts**. The Builder never discovers an external pool.

1. Prepare a Linux x86-64 build account with Python 3.10+, Git 2.29+, Bash, procps, GNU coreutils, the usual YA prerequisites and enough local disk for Git history, the reusable YA cache and each checkout and output. Create a private, persistent workspace such as `mkdir -m 700 /local/build-user/zavod`. Use a real absolute path without symlinks. Keep this workspace exclusive to Builder. Never point it at a user checkout.
2. On the controller, add the SSH connection in **Build Hosts** and wait for a successful machine check. Open **Build environment**, check **Allow execution**, and enter the workspace and the interactive client's `USER` used for `/tmp/ssh_ya_pool_USER.lock`. All interactive clients must use the same SSH account, lock name and local filesystem. Builder respects foreign locks even when stale. Investigate abandoned reservations with their owner. The default is one build per machine and 50 GiB of free workspace storage required at acquisition. Up to four Builder slots can share a single pool reservation. The controller runs at most four concurrent build workers, independent of Codex and local slots.
3. In **Builds**, enable the trusted checkout. Removing its registration revokes this grant. The initial profile is `ydbd-release` with version `linux-x86_64-release-ya1-v1`. Use a uniform toolchain across enabled hosts. Bump `VERSION` in `zavod/builder.py` and re-enable environments when changing the toolchain generation, platform, flags or recipe.
4. Schedule a YDB experiment normally. Zavod first checks for a manual bundle. If present, it must verify successfully. On a miss, the Builder sends the exact commit from the registered controller checkout over SSH, even if unpublished. It checks out detached HEAD, builds with the packaged script, downloads the bundle and verifies its revision and SHA-256 before cluster reservation. The deployment checks the selected digest again. A compilation failure is inconclusive. Retrying a build alone never repeats a query.

For native service installations, keep `scripts/build-ydbd.sh` alongside the `zavod` package. The writable cache is `builder-cache` under the server state directory. Keep it separate from the read-only controller inputs. Set `ZAVOD_CACHE_IDLE_SECONDS` (default 604800) and `ZAVOD_CACHE_BYTES` (default 53687091200) in the server environment. Restart after changing limits. Startup and periodic cleanup remove idle generations, then reclaim least recently used unpinned binaries under pressure. Requests and readers protect active generations. Viewing history does not extend retention.

For Compose, rebuild the image with `docker compose up -d --build`. The image includes the recipe. Keep the writable home volume for state and cache, mount the controller tools and slices read-only as in step 1, and give the container access to the registered checkout and the SSH connections. Set any cache overrides under `services.zavod.environment`. No local installation of `ssh_ya` or `ssh_ya_pool` is needed.

The **Builds** page and the authenticated CLI expose requests, attempts, phases, diagnostics and cache history. Use the request ID for cancellation or retry and the build ID for inspection.

```sh
python3 -m zavod build-hosts
python3 -m zavod build-environment HOST_ID --version HOST_VERSION --enabled --key BUILDER_KEY \
  --workspace /local/build-user/zavod --pool INTERACTIVE_USER
python3 -m zavod trust-builds /path/to/ydb --enabled
python3 -m zavod build /path/to/ydb FULL_COMMIT_ID
python3 -m zavod builds
python3 -m zavod builds BUILD_ID
python3 -m zavod cancel-build REQUEST_ID
python3 -m zavod retry-build REQUEST_ID
python3 -m zavod trust-builds /path/to/ydb --no-enabled
```

Cancellation affects only the selected waiting request. An already reserved run follows the recovery rules below. A host remains unavailable for reconfiguration until cleanup confirms that its old attempt stopped. Restore the original SSH connection and identity if cleanup is pending.

### Manual staging

Get the full delivered commit ID from `python3 -m zavod --json show 12`. Ensure that exact commit is available in the builder's Git checkout. On the Linux builder, run the following as the build user with Bash, GNU coreutils, Git and the usual `ya` build prerequisites.

```sh
revision=FULL_COMMIT_ID
scripts/build-ydbd.sh /absolute/path/to/ydb "$revision" "$HOME/private-ydb-builds"
```

The script uses a private detached checkout, runs `./ya make -r ydb/apps/ydbd`, and publishes `$HOME/private-ydb-builds/$revision/{ydbd,revision,sha256}`. The output parent must be private (mode 0700). The script uses the user's YA cache. It never deploys to the cluster or changes the original checkout.

Transfer the reviewed bundle through your trusted artifact channel. Publish the entire directory under the configured directory as `revisions/$revision/`. The following Linux example assumes a private incoming directory on the same filesystem.

```sh
revision=FULL_COMMIT_ID
incoming="$HOME/zavod-ydb/incoming/$revision"
test "$(cat "$incoming/revision")" = "$revision" &&
  test ! -e "$HOME/zavod-ydb/revisions/$revision" &&
  mv -Tn "$incoming" "$HOME/zavod-ydb/revisions/$revision"
```

With automatic builds disabled, stage the artifact **before** requesting a run. A missing build, mismatched digest, or host list mismatch ends the experiment as inconclusive before any deployment command. An agent request also needs a build for its pinned revision.

## 4. Deploy and verify

From a client with access to the Zavod server, queue the exact task, commit and slice.

```sh
scripts/deploy-ydb.sh 12 "$revision" pair
python3 -m zavod show 12
```

The script queues `SELECT 1 AS ready;`. Its successful exit means the request was accepted. Check **Turns** for the assignment and **Discussion** for the binary SHA-256, readiness results, query output and verdict. A custom request can use `python3 -m zavod experiment` with `--deployment ydb --slice pair --revision "$revision"`.

Zavod runs `ydbd_slice update SLICE.yaml kikimr=bin dynamic_slots --binary /absolute/staged/ydbd` under the reservation. It omits `dynamic_slots` for static installations. Dynamic slot settings are regenerated from the description. Static configuration, drives and data stay in place. The controller replaces the tool's SSH options with strict host-key checks and disables agent forwarding. It sends each binary directly from the controller, verifies the machine and account in each SSH session, and checks the installed binary's digest. Use the supported tool version and test upgrades on a disposable slice. Unexpected SSH commands fail closed.

The update has a 20-minute limit. A two-minute readiness window follows, with `SELECT 1;` through each reserved address. The experiment query runs once through the first member with a five-minute limit and a 16 KiB output limit. Keep results small. Query data and schema changes persist across runs.

## Recovery

Interrupted runs and unconfirmed updates or queries remain reserved, even after restart or task deletion. Check the run ID and hosts in **Clusters**. Stop outstanding work, verify the expected binary and service state on every host, and check whether the query committed. Repair the installation if necessary. After all machines are safe to reuse, choose **Confirm recovery** for that run. It releases the reservation without replaying the query. Schedule a new experiment explicitly if needed.

Older generic clusters need an explicit YDB slice configuration. Saved build connections remain build-only. Old pending deployment requests end as inconclusive. For a legacy reservation, verify that the previous workload and its resources are gone from every listed host before choosing **Confirm manual cleanup**. Zavod never runs the previous cleanup scripts.

## Initial provisioning

Skip this section for installed slices. **A fresh `ydbd_slice install` erases data on the drives in the description.** This is a separate operator action on new, dedicated machines. Never run it from a shared build server or against a shared machine.

On a trusted provisioning machine with `ydbd_slice` and `ydb` on the PATH, start from the appropriate template. For a two-node development slice, generate the following file.

```sh
ydbd_slice sample-config --cluster-type=block-4-2-2-nodes --output-file=pair.yaml
```

Replace all host placeholders. Verify every disk path against the dedicated hardware, storage layout, fault domains, database and slot counts. Review the template's logging destinations. Install the site's YDB service units, directories, service accounts, SSH and sudo prerequisites first. Use a trusted controller-compatible `ydbd` binary. Configuration generation may run it locally.

The standalone tool can disable host-key checks, forward an agent, and copy between hosts. Use a separate, isolated provisioning environment with dedicated credentials. Do not rely on `--hosts` to limit drive operations. Review the entire file. Only after independently verifying the targets and authorizing the data loss, run the interactive install and read its confirmation prompt.

```sh
ydbd_slice --yav-version '' install pair.yaml all --binary /absolute/path/to/trusted/ydbd --ssh-user ydbops
ydb -e grpc://node1.example.test:2135 -d /Root/testdb sql -s 'SELECT 1;'
```

Verify the database from each member. Retain the reviewed YAML for step 2. Scheduled runs never call `install`, `clear` or `format`.
