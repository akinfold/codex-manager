# Back up and restore Codex Manager

Use the recovery command on a stopped Linux deployment. It encrypts the
complete application data set with AES-256-GCM and a separately held random
key. The archive authenticates its manifest and payload. Restore authenticates
the entire archive before parsing or extracting it. An incorrect key or altered
archive cannot produce a restoration.

The operator must keep an encrypted copy and the recovery key outside the VM.
The command requires the output, scratch directory, and key outside the data
roots, but cannot prove they are on another machine. Copy the completed archive
to independently managed storage and test access to both archive and key.
There is no scheduled backup or remote transport in this release.

## Define the complete data set

Copy `recovery.example.json` to a root-owned file with mode `0600`, for example
`/root/recovery.json`. Adjust every path and unit to the deployed instance.
List all concrete daemon, continuation bridge, pilot, socket, timer, and
service instances, including units installed outside the package. Add their
accounts to `extra_accounts` if their names lack a `codex-manager-` or `cm-`
prefix. The example is a starting point, not automatic discovery.

All six data categories are mandatory: registry, projects, Codex state,
browser profiles, vault, and configuration. Create empty directories for
unused categories. Add extra nonoverlapping roots for:

- Codex daemon homes, `.codex` directories, chat/session history, and pilot
  databases outside the standard project-agent directory.
- Unit override directories, integration credentials, TLS certificate/key
  directories, root-managed credential source files, and browser bindings.
- External Git common directories, linked worktrees, submodules, Git LFS
  objects, and alternates outside the project root.
- Broker state, SSH identity files needed by integrations, and unique assets
  stored outside the project root.

Only application directories belong in this list. Do not archive `/etc`,
`/home`, `/var`, host identity files, administrative SSH keys, or whole system
account databases. The manifest records names, UIDs, GIDs, home directories,
shells, account descriptions, and supplementary groups needed by file owners
and ACLs; it does not contain login passwords. Recreate application accounts
from this manifest on the replacement host before restoration.

The tool makes no data exclusions. It includes dirty and staged Git changes,
refs, untracked files, complete worktrees, unsynced vault files, browser
cookies, Codex sessions, configuration secrets, and every asset under a listed
root. Reproducible assets can be removed before the snapshot only after the
operator has separately preserved all unique material. A Git remote alone is
not a backup of a working tree. Symlink targets outside the roots require
their own root entry; symlinks themselves are preserved.

## Create an offline snapshot

Use encrypted scratch storage with enough room for an uncompressed snapshot.
Scratch plaintext is private and removed on normal completion, but secure
erasure and recovery after a power failure depend on the storage system.
The host needs GNU tar, `getfacl`, Python 3, and `python3-cryptography`.

1. Stop all configured units, including socket/timer activation, all project
   processes, Codex daemons, browser processes, and sync clients. Prevent
   outside administrators and schedulers from restarting them during the
   snapshot. Unmount project note projections and other nested mounts.
2. Generate a key once on protected external storage. Retain the same key
   with its archives, separately from their storage. Never put it in a data
   root, repository, environment variable, or command-line value.

   ```sh
   sudo python3 /usr/lib/codex-manager/recovery/recovery.py keygen \
     --key /mnt/recovery-key/codex-manager.key
   ```

3. Create the archive. `--quiescent` confirms the operator has blocked all
   writers. The command also requires inactive units, no service/project
   processes, and no open source files in other processes. These checks do
   not replace the operator's maintenance window.

   ```sh
   sudo python3 /usr/lib/codex-manager/recovery/recovery.py backup \
     --config /root/recovery.json --quiescent \
     --key /mnt/recovery-key/codex-manager.key \
     --scratch /mnt/encrypted-scratch \
     --output /mnt/backup/codex-manager.cmrecovery
   ```

4. Copy the encrypted archive off the VM. Inspect that copy and retain its
   snapshot ID and exact package version in the private recovery record.
   Restart the source services only after the snapshot is complete.

The snapshot preserves file modes, numeric ownership, ACLs, extended
attributes, hardlinks, and sparse files. SQLite integrity is checked before
backup, including databases discovered by their file header. Stopped writers
make the database, WAL files, and surrounding files one consistent snapshot.
Special files and nested mounts are rejected rather than silently omitted.

## Restore on a replacement host

1. Fence the old host externally: power it off and disable its autostart, or
   revoke its ability to reach integrations and manage resources. Record the
   actual action and verify the host cannot resume. Restoring a snapshot
   does not itself fence another machine.
2. Install the exact trusted package version from the archive and required
   optional runtimes. Keep every service stopped. Installation must create
   `/var/lib/codex-manager-recovery` as root with mode `0755`. Bootstrap adds a
   systemd start condition to managed units. Add the same hold check to custom
   services, sockets, and timers. Custom services can run `recovery.py gate`
   before startup. A hold survives reboot.
3. Inspect the archive using the external key. Output includes private paths
   and account metadata; keep it in the private recovery record.

   ```sh
   sudo python3 /usr/lib/codex-manager/recovery/recovery.py inspect \
     --archive /mnt/backup/codex-manager.cmrecovery \
     --key /mnt/recovery-key/codex-manager.key \
     --scratch /mnt/encrypted-scratch
   ```

4. Recreate the recorded application accounts and groups with the same
   numeric IDs, home paths, shells, descriptions, and supplementary groups.
   Resolve conflicting IDs before proceeding. Copy the recovery configuration
   to `/root/recovery.json`; its roots, units, and database paths must match
   the archive. Destination roots must be absent or empty. Preserve any
   replacement-host bootstrap state separately before emptying them.
5. Restore. The command refuses an incompatible package, identity mismatch,
   unsafe archive paths, or existing data. It installs the persistent hold
   before extracting any data. It never starts a service.

   ```sh
   sudo python3 /usr/lib/codex-manager/recovery/recovery.py restore \
     --config /root/recovery.json --quiescent \
     --archive /mnt/backup/codex-manager.cmrecovery \
     --key /mnt/recovery-key/codex-manager.key \
     --scratch /mnt/encrypted-scratch \
     --old-host-fenced 'Recorded power-off and disabled autostart; verified externally'
   ```

If extraction or reconciliation fails, keep the hold and services stopped.
Move the incomplete destination aside, investigate the error, and retain the
hold record before an administrator deliberately prepares a fresh attempt.
Never delete the hold merely to make startup succeed.

## Reconcile and release the hold

Inspect the restored records without enabling workers:

```sh
sudo python3 /usr/lib/codex-manager/recovery/recovery.py verify \
  --config /root/recovery.json
```

Restore marks running jobs and queued destructive or diagnostic jobs failed.
It preserves queued prepare, clone, and knowledge-access jobs, whose existing
handlers check project identity, published checkout identity, or desired
policy before applying changes. Waiting jobs remain waiting. All retained
jobs still require the global operator review before workers can start.
Restore revokes active secret grants, disables project VM creation, and marks
interrupted environment operations failed. It saves the original database
record report next to the hold before making these changes.

Browser sign-in requests and dispatch evidence remain in the database;
`sending` becomes `unknown` because delivery cannot be inferred from a
snapshot. The browser starts locked with a new runtime generation, so a saved
request cannot dispatch through a stale console or binding. **Check chat
history** can reconcile an unknown delivery without sending a continuation.
Unknown deliveries continue to block browser enablement. Requested or verified
sign-ins remain visible for review; after confirming no delivery, cancel the
stale request and explicitly establish a new browser request in the same chat.
This release does not recreate a live takeover or pending runtime console.
The original encrypted snapshot and broker receipts remain available for
investigation. No interrupted task is automatically requeued.

Copy `review.example.json` to a root-owned `0600` file and enter the snapshot
ID, operator, and concrete evidence in each field:

- **Jobs:** compare interrupted tasks with external results before creating
  replacement tasks. A failed local record does not prove a side effect failed.
- **Browser and dispatch:** inspect the original chat, turn IDs, and target
  site for requested, verified, sending, unknown, and accepted continuations.
  Never blindly replay a submission or VM request with an unknown outcome.
- **VM resources:** reconcile every broker receipt with provider tasks,
  actual guests, disks, SSH identities, and expiry. Preserve occupied slots
  and request IDs. Release refuses broker phases other than `ready` or
  `deleted`; an administrator must resolve unfinished receipts from provider
  evidence, without issuing another create request to discover the outcome.
- **Models and Codex:** review configured model names, effort, approvals,
  sandbox/network rules, chat history, daemon sockets, and pending tasks.
  An old session must not resume work before this review.
- **Integrations and credentials:** check GitHub App access, Codex login,
  Obsidian Sync, browser sessions, broker credentials, TLS names, and SSH host
  keys. Device-bound or expired credentials can require reauthentication.
  Restored credentials are sensitive and do not guarantee access.
- **Paths and owners:** compare restored roots, file ownership, ACLs, account
  mapping, project access, mounts, and private credential modes.
- **Service configuration:** review host addresses, bindings, credentials,
  TLS identity, unit overrides, and installed runtime versions. Reinstate
  trusted gate drop-ins after reviewing archived overrides. Rebuild runtime
  sockets and mounts only after reconciliation. Test gate rejection while
  the hold exists; no worker should run.
- **Vault and Git:** inspect unsynced notes, local/staged changes, branches,
  refs, linked worktrees, external object stores, and unique assets. Establish
  sync direction before starting Obsidian to avoid replacing recovered notes.

List the units the operator intends to start in `services_to_start` and keep
all others disabled. This field records the decision; release does not change
unit enablement and the gate is global. Before release, disable all units that
must remain stopped. Then run:

```sh
sudo python3 /usr/lib/codex-manager/recovery/recovery.py release \
  --config /root/recovery.json --review /root/recovery-review.json
sudo systemctl daemon-reload
sudo systemctl start codex-manager-registry.service
```

Release checks the package, identities, stopped processes, SQLite integrity,
pending registry/browser state, broker phases, and completed review. It saves
the review receipt before removing the hold and starts nothing. Start only
the reviewed units, verify the registry and integrations, and explicitly
re-enable VM creation or create replacement jobs when their external outcomes
are known. Retain the original archive until independent recovery acceptance.
