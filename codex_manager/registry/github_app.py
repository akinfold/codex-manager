"""GitHub App access with operation-scoped installation credentials."""

import base64
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import time
import urllib.error
import urllib.request


class GithubError(Exception):
    """Expose a fixed message that contains no provider response or credentials."""

    public_message = "GitHub is unavailable. Check the App configuration and repository access."

    def __init__(self):
        super().__init__(self.public_message)


class GithubConfigurationError(GithubError):
    public_message = "GitHub App access is not configured."


class GithubPermissionError(GithubError):
    public_message = "GitHub access was denied. Check the installation permissions."


class GithubCheckoutError(GithubError):
    public_message = "The repository operation could not be completed safely."


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _b64(value):
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")


class GithubApp:
    def __init__(self, app_id, installation_id, private_key_path, staging_root):
        try:
            self.app_id = self._id(app_id)
            self.installation_id = self._id(installation_id)
            self.private_key_path = Path(private_key_path)
            self.staging_root = Path(staging_root)
        except (ValueError, TypeError):
            raise GithubConfigurationError() from None

    @staticmethod
    def _id(value):
        if isinstance(value, bool) or not re.fullmatch(r"[1-9][0-9]*", str(value)):
            raise ValueError("Invalid identifier")
        return int(value)

    @classmethod
    def from_environment(cls):
        try:
            return cls(*(os.environ[name] for name in (
                "CODEX_MANAGER_GITHUB_APP_ID", "CODEX_MANAGER_GITHUB_INSTALLATION_ID",
                "CODEX_MANAGER_GITHUB_PRIVATE_KEY_PATH", "CODEX_MANAGER_GITHUB_STAGING_ROOT",
            )))
        except KeyError:
            raise GithubConfigurationError() from None

    def _jwt(self):
        try:
            fd = os.open(self.private_key_path, os.O_RDONLY | os.O_NOFOLLOW)
            with os.fdopen(fd, "rb") as source:
                info = os.fstat(source.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
                    raise GithubConfigurationError()
                if info.st_size > 65536:
                    raise GithubConfigurationError()
                now = int(time.time())
                value = _b64(b'{"alg":"RS256","typ":"JWT"}') + "." + _b64(json.dumps({
                    "iat": now - 60, "exp": now + 540, "iss": str(self.app_id),
                }, separators=(",", ":")).encode())
                # OpenSSL inherits the validated key descriptor, never key contents in arguments.
                signed = subprocess.run(
                    ["/usr/bin/openssl", "dgst", "-sha256", "-sign", f"/dev/fd/{source.fileno()}"],
                    input=value.encode(), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                    pass_fds=(source.fileno(),), timeout=10, check=True,
                    env={"PATH": "/usr/bin:/bin"},
                ).stdout
            return value + "." + _b64(signed)
        except (OSError, subprocess.SubprocessError):
            raise GithubConfigurationError() from None

    def _request(self, method, path, token, payload=None):
        if not path.startswith("/") or path.startswith("//") or "#" in path:
            raise GithubError()
        request = urllib.request.Request(
            "https://api.github.com" + path,
            data=json.dumps(payload).encode() if payload is not None else None,
            method=method,
            headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
                     "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "codex-manager",
                     "Content-Type": "application/json"},
        )
        try:
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
            with opener.open(request, timeout=20) as response:
                raw = response.read(8 * 1024 * 1024 + 1)
                if len(raw) > 8 * 1024 * 1024:
                    raise GithubError()
                result = json.loads(raw) if raw else {}
                if not isinstance(result, dict):
                    raise GithubError()
                return result
        except urllib.error.HTTPError as error:
            if error.code in (401, 403, 404):
                raise GithubPermissionError() from None
            raise GithubError() from None
        except (OSError, ValueError):
            raise GithubError() from None

    @contextmanager
    def installation_token(self, repository_id=None, *, write=False, write_authorized=False):
        """Issue a fresh token and revoke it after one operation.

        Callers must check the current user's write permission before passing
        write_authorized=True. Metadata-only discovery omits repository_id.
        """
        if write and (write_authorized is not True or repository_id is None):
            raise GithubPermissionError()
        payload = {"permissions": {"metadata": "read"}}
        if repository_id is not None:
            try:
                payload["repository_ids"] = [self._id(repository_id)]
            except ValueError:
                raise GithubPermissionError() from None
            payload["permissions"]["contents"] = "write" if write else "read"
        response = self._request(
            "POST", f"/app/installations/{self.installation_id}/access_tokens", self._jwt(), payload,
        )
        token = response.get("token")
        if not isinstance(token, str) or not re.fullmatch(r"[A-Za-z0-9_]{1,4095}", token):
            raise GithubError()
        try:
            yield token
        finally:
            try:
                self._request("DELETE", "/installation/token", token)
            except GithubError:
                # GitHub also expires installation tokens after one hour.
                pass

    def repositories(self):
        """List accessible repositories using stable numeric identifiers."""
        records = []
        with self.installation_token() as token:
            for page in range(1, 101):
                response = self._request("GET", f"/installation/repositories?per_page=100&page={page}", token)
                rows = response.get("repositories")
                if not isinstance(rows, list):
                    raise GithubError()
                for row in rows:
                    if not isinstance(row, dict):
                        raise GithubError()
                    records.append(self._record(row))
                if len(rows) < 100:
                    return records
        raise GithubError()

    @staticmethod
    def _record(row):
        try:
            if not isinstance(row, dict):
                raise ValueError()
            repository_id = GithubApp._id(row["id"])
            name = row["full_name"]
            if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", name):
                raise ValueError()
            return {"id": repository_id, "full_name": name, "private": row["private"] is True}
        except (KeyError, ValueError, TypeError):
            raise GithubError() from None

    def clone(self, repository_id, workspace_path):
        from .github_checkout import clone
        try:
            repository_id = self._id(repository_id)
        except ValueError:
            raise GithubPermissionError() from None
        # Discover the canonical name with the same repository-scoped credential.
        with self.installation_token(repository_id) as token:
            record = self._record(self._request("GET", f"/repositories/{repository_id}", token))
            if record["id"] != repository_id:
                raise GithubPermissionError()
            return clone(record["full_name"], token, Path(workspace_path), self.staging_root)

    def fetch(self, repository_id, workspace_path):
        raise GithubCheckoutError()

    def push(self, repository_id, workspace_path, *, write_authorized=False):
        if write_authorized is not True:
            raise GithubPermissionError()
        raise GithubCheckoutError()
