# Install the project registry

The registry manages project workspaces. Owners can create and archive
projects, track tasks, download files and clear temporary assets. GitHub
repository and Obsidian folder choices are saved with each project. The
registry UI shows when a connection is unavailable.

Use a dedicated Ubuntu 26.04 LTS host with local storage and POSIX ACL support.
The registry listens on loopback. Connect through an SSH local forward.
The continuation pilot has its own service and configuration.

## Set up the service

Run the following commands from a trusted checkout of this repository. Use
these account and directory commands for a first install.

```sh
sudo apt install acl gunicorn libjs-jquery python3-django python3-whitenoise sudo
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
