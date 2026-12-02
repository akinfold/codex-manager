# Install the project registry

The registry manages project workspaces. Owners can create and archive
projects, track tasks, download files and clear temporary assets. GitHub
repositories can be selected during project creation and cloned by the
worker. The registry also manages Obsidian folder access, diagnostic secret
grants, and requests to a test VM broker.

Use a dedicated Ubuntu 26.04 LTS host with local storage and POSIX ACL support.
The registry listens on loopback. Connect through an SSH local forward.
The continuation pilot has its own service and configuration.

## Set up the service

Run the following commands from a trusted checkout of this repository. Use
these account and directory commands for a first install.

```sh
sudo apt install acl git gunicorn libjs-jquery openssh-client openssl python3-cryptography \
    python3-django python3-whitenoise sudo
sudo groupadd --system codex-manager-registry
for account in codex-manager-registry codex-manager-worker; do
    sudo useradd --system --gid codex-manager-registry --no-create-home \
        --shell /usr/sbin/nologin "$account"
done
sudo install -d -m 0755 /srv/codex /opt/codex-manager-registry
sudo install -d -m 0751 -g codex-manager-registry /srv/codex/projects
sudo install -d -m 2770 -g codex-manager-registry /var/lib/codex-manager-registry
sudo setfacl -m d:u::rwx,d:g::rwx,d:o::--- /var/lib/codex-manager-registry

git archive HEAD codex_manager | sudo tar -xf - --no-same-owner -C /opt/codex-manager-registry
sudo sh -c 'umask 0027; python3 -c "import secrets; print(secrets.token_urlsafe(64))" \
    > /var/lib/codex-manager-registry/django-key'
sudo chgrp codex-manager-registry /var/lib/codex-manager-registry/django-key
sudo chmod 0640 /var/lib/codex-manager-registry/django-key

sudo visudo -cf deploy/registry/sudoers
sudo install -m 0440 deploy/registry/sudoers /etc/sudoers.d/codex-manager-registry
sudo install -m 0644 deploy/registry/*.service /etc/systemd/system/
cd /opt/codex-manager-registry
sudo -u codex-manager-registry /usr/bin/python3 -B -m django migrate --noinput \
    --settings=codex_manager.registry.settings
sudo chmod 0660 /var/lib/codex-manager-registry/registry.sqlite3
sudo -u codex-manager-registry /usr/bin/python3 -B -m django collectstatic --noinput \
    --settings=codex_manager.registry.settings
sudo systemctl daemon-reload
sudo systemctl enable --now codex-manager-registry.service codex-manager-registry-worker.service
```

Keep the installed source and its parent directories writable only by
`root`. The worker uses the sudoers entry to run the installed workspace
helper. The web account has read access to projects, and each project has its
own Linux account. Keep the state directory, including its signing key and
database, private.

## Sign in

Create an owner from the installed source directory. The command prompts
for a password and grants access to the project registry.

```sh
sudo -u codex-manager-registry /usr/bin/python3 -B -m django create_registry_owner example-owner \
    --settings=codex_manager.registry.settings
```

From your workstation, forward the local port to the host. Replace
`registry-host` with your SSH destination and open
[the local registry](http://localhost:8766/).

```sh
ssh -N -o ExitOnForwardFailure=yes -L 8766:127.0.0.1:8766 registry-host
```

The optional Django Admin is available at `/admin/`. It requires a staff
account with `Can open registry diagnostics` and the relevant model view
permissions. It provides read-only views of projects, tasks and events.

## Stop or inspect the registry

```sh
sudo systemctl stop codex-manager-registry.service codex-manager-registry-worker.service
sudo journalctl -u codex-manager-registry.service -u codex-manager-registry-worker.service
```

Stopping the services keeps the database and workspaces on disk. Archiving a
project moves it to the Archived list and keeps its files downloadable.

## Connect a GitHub App

Install a private GitHub App on the selected repositories. Grant **Contents**
read access and keep the App signing key outside the repository. The registry
uses one installation for one owner. Set these variables in systemd drop-ins
for both registry services:

- `CODEX_MANAGER_GITHUB_OWNER_ID` is the owner's numeric Django user ID.
- `CODEX_MANAGER_GITHUB_APP_ID` and `CODEX_MANAGER_GITHUB_INSTALLATION_ID`
  identify the App and its installation.
- `CODEX_MANAGER_GITHUB_PRIVATE_KEY_PATH` is the path to the PEM key. Use a
  private systemd credential for each service and set this variable to its
  credential path. The process must own the credential and be its only reader.
- `CODEX_MANAGER_GITHUB_STAGING_ROOT` is `/srv/codex/projects/.github-staging`.
  Create it on the workspace filesystem with mode `0700`, owned by
  `codex-manager-worker`.

Open **Connections** to check the installation. Select repositories in **New
project**. Each checkout has its own task and appears under
`repos/github-<repository-id>/` after setup. If a task reports an access error,
restore access in GitHub, then select **Recheck repository access** followed by
**Retry clone**. The registry currently supports clone.

## Grant a diagnostic secret

Serve the registry over HTTPS with secure cookies enabled. The default
loopback HTTP listener does not accept secret values. Create
`/var/lib/codex-manager-registry/secrets` with mode `2770` and group
`codex-manager-registry`. Load the same Fernet `secret-key` systemd credential
in both services. Keep its backup separate from the registry state. Load
`diagnostic-ssh-key` in the worker only.

Create the unprivileged `codex-manager-diagnostic` account on the target.
Install `codex_manager/registry/secret_runtime.py` as
`/usr/local/libexec/codex-manager-secret-runner`, owned by root with mode
`0755`. The target needs Python 3 and `python3-cryptography`. Add the
worker's public key to the diagnostic account's `authorized_keys` with
the following options, followed by the public key.

```text
restrict,command="/usr/local/libexec/codex-manager-secret-runner --remote-runner"
```

For temporary VMs, enroll the diagnostic account in a trusted template or
on the guest through a trusted administrator. Before granting a secret,
verify that the agent's SSH account lacks root access, sudo privileges,
and write access to the runner and diagnostic account. Guest administrators
can access secrets delivered to the guest.

In a ready project, open **Secrets**, create a diagnostic task, and select the
task, verified target, and expiry. The fixed diagnostic receives the secret
over SSH stdin and reports its status. **Revoke secret** closes an active
lease. Keep provider credentials short-lived and scoped to the test.

## Connect a test VM broker

Install a trusted executable at `/usr/local/libexec/codex-manager-labctl`.
It must implement the version 1 JSON contract in
[`lab_provider.py`](../../codex_manager/registry/lab_provider.py).
The broker owns infrastructure credentials, lifecycle reconciliation,
expiry, and SSH verification. It must independently reject changes to
resources outside each project and request. The registry allows one
temporary Linux VM per project. The test fixture under `tests/` simulates
broker responses and cannot provision a VM.

### Proxmox VE

Use a dedicated cloud-init Linux template with OpenSSH and the QEMU Guest
Agent. Give it a single NIC on an isolated bridge and remove inherited
credentials and custom cloud-init scripts. Reserve VM IDs and static IPs for
this broker. The template and reserved slots must use storage that supports
linked clones. Set network controls so the registry worker can reach guest
SSH and guests cannot reach the management network or other projects.

Use a privilege-separated Proxmox token. Grant clone and audit permissions
on the template. On a dedicated resource pool, grant VM allocation, audit,
configuration, power and Guest Agent access. Set `pool` so clones join
that pool and inherit its permissions. The broker only allocates the
configured VM IDs. Proxmox removes a guest's per-VM permissions on
deletion, so the broker checks whether the cluster has released its ID.
Grant storage allocation and bridge access on the designated storage and
bridge. The broker reads the full
`PVEAPIToken=USER@REALM!TOKENID=SECRET` header value from a private file.
It verifies the API certificate against the configured CA and name. Keep the
token, state directory and optional forwarding socket accessible only to the
trusted worker and administrators.

Create `/etc/codex-manager/proxmox.json` using your site values. Use
`unix_socket` for a private Unix socket or set `api_host` for a direct
HTTPS connection. The default API port is 8006.

```json
{
  "state_dir": "/var/lib/codex-manager-proxmox",
  "node": "pve-test",
  "template_vmid": 9000,
  "pool": "codex-manager-test",
  "bridge": "vmbr900",
  "slots": [{"vmid": 9001, "ip": "192.0.2.2", "cidr": 30}],
  "username": "tester",
  "tls_server_name": "pve.example.test",
  "ca_file": "/etc/codex-manager/pve-ca.pem",
  "api_token_file": "/etc/codex-manager/proxmox-token",
  "api_host": "192.0.2.10"
}
```

The broker enables the Proxmox firewall on the guest NIC by default. Set
`"pve_firewall": false` only if the test bridge has its own network controls.

Run these commands from the source checkout after installing the registry.
Use the same state directory in the broker configuration and agent service.

```sh
sudo install -d -m 0700 -o codex-manager-worker /var/lib/codex-manager-proxmox
sudo install -d /usr/local/libexec
sudo install -m 0755 codex_manager/registry/proxmox_broker.py /usr/local/libexec/codex-manager-labctl
sudo install -m 0755 codex_manager/registry/environment_cli.py /usr/local/bin/codex-manager-env
sudo install -m 0644 deploy/registry/codex-manager-environments.socket \
    deploy/registry/codex-manager-environments@.service \
    deploy/registry/codex-manager-proxmox-expiry.service \
    deploy/registry/codex-manager-proxmox-expiry.timer /etc/systemd/system/
printf '%s\n' 'CODEX_MANAGER_PROXMOX_STATE_DIR=/var/lib/codex-manager-proxmox' \
    | sudo tee /etc/codex-manager/environment-agent.env >/dev/null
sudo systemctl daemon-reload
sudo systemctl enable --now codex-manager-environments.socket codex-manager-proxmox-expiry.timer
```

In **Environments**, turn on **Allow the agent to create test VMs** for a
ready project. From its Linux project account, run
`codex-manager-env create`, then `codex-manager-env status`. After SSH is
verified, run `codex-manager-env ssh -- hostname`. Use
`codex-manager-env delete` to delete the VM. SSH accepts a noninteractive
command and returns its exit status. The SSH private key stays with the
worker. Keep API transport available until all VMs have been deleted. The
expiry timer retries cleanup when it can reach Proxmox again.
If a clone response is lost and the guest never appears, the broker keeps
the slot reserved. Check the Proxmox task history for the token and confirm
the guest and its volumes are absent before restoring the slot.

## Run Codex as a project account

Install Codex CLI 0.172.0 or a compatible release at `/usr/local/bin/codex`.
Install the local Environments MCP server on the registry host. It calls the
same project VM service as `codex-manager-env`. The launcher pre-approves the
`status`, `create`, `ssh`, and `delete` tools for noninteractive runs. The VM
service identifies the project from the caller's Linux UID and enforces the
owner's creation policy. Codex shell commands have no network access.

```sh
sudo apt install python3-venv
sudo python3 -m venv /opt/codex-manager-environments-mcp
sudo /opt/codex-manager-environments-mcp/bin/pip install 'mcp==1.30.0'
sudo install -d /usr/local/libexec
sudo install -m 0755 deploy/registry/codex-manager-environments-mcp /usr/local/libexec/
sudo install -m 0755 deploy/registry/codex-manager-project /usr/local/bin/
```

For a ready project, set `account` to its Codex Manager Linux account. Use
a separate Codex sign-in for each project. Run the launcher as an
administrator with permission to switch to that account.

```sh
sudo install -d -m 0711 /var/lib/codex-manager-project-agent
sudo install -d -m 0700 -o "$account" "/var/lib/codex-manager-project-agent/$account"
sudo -u "$account" /usr/local/bin/codex-manager-project login --device-auth
printf '%s\n' 'Use the Environments status tool to check this project.' \
    | sudo -u "$account" /usr/local/bin/codex-manager-project exec
```

The launcher reads the task from standard input and writes Codex JSON events
to standard output. Codex starts in the project workspace with write access
to `repos/` and `assets/`. Its sign-in and session files stay outside the
shell sandbox. The VM service keeps the Proxmox token and guest SSH keys
under its own Linux account.

## Connect an Obsidian test vault

Use an empty, separate vault with synthetic notes. Create its remote vault
in the Obsidian desktop app. Obsidian Headless requires an active Sync
subscription and Node.js 22 or later. See [Obsidian Headless Sync][headless].

Install the pinned client and create the service account on the registry
host.

```sh
sudo apt install nodejs npm
sudo npm install --global --prefix /opt/obsidian-headless --ignore-scripts obsidian-headless@0.0.14
sudo useradd --system --user-group --no-create-home --shell /usr/sbin/nologin \
    --home-dir /var/lib/codex-manager-sync codex-manager-sync
sudo install -d -m 0700 -o codex-manager-sync -g codex-manager-sync \
    /var/lib/codex-manager-sync /var/lib/codex-manager-sync/vault
sudo install -m 0644 deploy/registry/codex-manager-obsidian-sync.service /etc/systemd/system/
sudo systemctl daemon-reload
```

Sign in and connect the test vault as the service account. Enter your
Obsidian account and vault credentials at the terminal prompts.

```sh
sudo -H -u codex-manager-sync /bin/sh
umask 077
ob=/opt/obsidian-headless/bin/ob
vault=/var/lib/codex-manager-sync/vault
"$ob" login
"$ob" sync-setup --vault "Codex Manager Sync Test" --path "$vault" --device-name "Codex Manager"
"$ob" sync-config --path "$vault" --mode bidirectional --configs '' --file-types image,pdf
exit
```

Use the exact remote vault name from the desktop app. Set any excluded
folders with `ob sync-config --excluded-folders` before starting the service.

```sh
sudo systemctl enable --now codex-manager-obsidian-sync.service
```

Open **Connections** to see the last successful Sync run. The
service waits a minute between runs. A failed run or a result older than
five minutes shows **Verification required**. Stopping the service shows
**Disconnected**.
The vault and the account's local state stay under
`/var/lib/codex-manager-sync`.

In the **Knowledge** section of a ready project, select **Review knowledge
access**. Choose a vault-relative project folder and its access level, add
read-only references, or allow read-only access to the full vault. **Review
changes** shows the requested access and any overlapping write grants.
**Confirm and apply** queues the change. Check the task and the status
in **Knowledge** for the result.

A confirmed project can open its folder at `notes/`, references at
`references/<folder>/`, and the full vault at `vault/` in its workspace.
The mounts are available to the project's Linux account. Select
**Review full revocation** and confirm to revoke all access. The worker
closes the mount entry and stops processes running as the project account
when it replaces or removes active mounts. Archiving also removes
access. Restoring a project or recovering a healthy Sync connection
reapplies its saved grants.

The host needs Linux 6.8 or later, a filesystem that supports ID-mapped
mounts, util-linux with `X-mount.idmap` support, and `setfacl`. Before rolling back to a
version without knowledge access, clear the grants and confirm the removal
tasks completed.

Verify isolation with a prepared project account and the test vault.
The check briefly freezes Sync and uses its mount namespace to create,
replace and remove a synthetic note. Use the project account name from
the host administrator.

```sh
sudo tests/check-obsidian-access cm-0123456789abcdef01234567
```

Test the mount behavior separately with two prepared project accounts.
The check uses synthetic files and temporary mounts in a private mount
namespace. It requires filesystem support for ID-mapped mounts, util-linux
with `X-mount.idmap` support, and `setfacl`.

```sh
sudo tests/check-obsidian-projections cm-0123456789abcdef01234567 cm-89abcdef0123456789abcdef
```

To pause syncing, run `sudo systemctl disable --now codex-manager-obsidian-sync.service`.
To unlink a paused vault, run `ob sync-unlink --path /var/lib/codex-manager-sync/vault`
as the Sync account. To clear the account session, run `ob logout` as the same
account.

[headless]: https://obsidian.md/help/sync/headless
