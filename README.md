# Codex Manager

[![Package](https://github.com/akinfold/codex-manager/actions/workflows/package.yml/badge.svg?branch=main)](https://github.com/akinfold/codex-manager/actions/workflows/package.yml)
[![MIT License](https://img.shields.io/badge/license-MIT-blue)](LICENSE)

Codex Manager is a self-hosted tool for managing projects on a remote Codex host.

The project registry lets owners create and archive remote workspaces, track
tasks and download files. The Debian release candidate packages the registry,
workers, service units, recovery tools, and continuation pilot for Ubuntu Server
26.04 LTS. Use the release archive's operator-led installer after
[verifying its provenance](packaging/README.Debian#verify-a-release-archive).
Package installation and upgrades do not start or restart services.

The continuation pilot sends a predefined prompt to an existing Codex chat
and shows whether the turn completed or needs your attention.

[Download a release](https://github.com/akinfold/codex-manager/releases) ·
[Configure the service](packaging/README.Debian)

## How the continuation pilot works

```mermaid
flowchart LR
    Browser["Browser"] -->|"SSH local forward"| Form["Continuation form"]
    Form -->|"Unix socket"| Codex["Codex daemon"]
    Form -->|"Submission status"| Journal["SQLite journal"]
```

Each service instance runs as the project account and uses its Codex daemon
socket. The instance listens on loopback and requires a token. The operator
sets the thread, working directory, and prompt in a configuration file.

The pilot records each submission before sending a turn. A duplicate
submission ID cannot start another turn. If delivery is uncertain, the pilot
blocks new submissions until the operator reconciles the outcome against the
thread history. The form reports pending approval requests for the operator
to inspect in Codex.

## Install the continuation pilot on Ubuntu 26.04 LTS

Enable Ubuntu's `universe` repository for the `python3-websockets` dependency.
Download the `.deb` and `SHA256SUMS` from the same [release](https://github.com/akinfold/codex-manager/releases)
into an empty directory. Run these commands from that directory.

```sh
sha256sum -c SHA256SUMS
sudo apt install ./codex-manager_*_all.deb
```

Follow the [package guide](packaging/README.Debian) to connect the form to a
Codex daemon and open it through an SSH local forward. The guide is also
installed at `/usr/share/doc/codex-manager/README.Debian`.

## Develop

On Ubuntu 26.04 LTS, run the pilot and registry tests with the system Python.

```sh
sudo apt install acl libjs-jquery python3-cryptography python3-django python3-websockets python3-whitenoise
export CODEX_MANAGER_STATE_DIR=$(mktemp -d)
python3 -c 'import secrets; print(secrets.token_urlsafe(64))' > "$CODEX_MANAGER_STATE_DIR/django-key"
python3 -B -m unittest discover -s tests
python3 -B -m django collectstatic --noinput --settings=codex_manager.registry.settings
python3 -B -m django test codex_manager.registry --settings=codex_manager.registry.settings
./packaging/build-deb dist
rm -rf -- "$CODEX_MANAGER_STATE_DIR"
unset CODEX_MANAGER_STATE_DIR
```

GitHub Actions runs the tests, builds the Debian package, and checks that
APT can install and remove it. Branch and pull request runs keep the package
as a workflow artifact. A version tag also publishes a GitHub release with the
package, installer archive, checksums, and signed provenance. Set the Debian version in
[`packaging/control`](packaging/control) before tagging. For example,
`0.1.0~pilot2` maps to `v0.1.0-pilot2`.

## License

[MIT](LICENSE)
