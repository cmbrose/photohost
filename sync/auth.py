import os
import logging
import threading
from pathlib import Path

from contracts import connect, transaction, utcnow

from .storage import sync_directory

log = logging.getLogger(__name__)


class AuthenticationRequired(RuntimeError):
    pass


class ConfigurationRequired(AuthenticationRequired):
    pass


class Auth:
    # Files.Read.All is required to read folders other accounts shared with this one.
    SCOPES = ["Files.Read.All"]

    def __init__(self, root: Path, db_path=None, *, app=None, cache=None, client_id=None):
        self.root, self.db_path = Path(root), db_path
        self.cache_path = self.root / "secrets" / "token_cache.json"
        self.account_path = self.root / "secrets" / "account_id"
        self.lock = threading.RLock()
        self.flow = None
        self.thread = None
        self.injected = app is not None
        self.client_id = client_id
        if app is None:
            import msal
            cache = msal.SerializableTokenCache()
            if self.cache_path.exists():
                os.chmod(self.cache_path, 0o600)
                cache.deserialize(self.cache_path.read_text(encoding="utf-8"))
        self.app, self.cache = app, cache
        self.active_client_id = None

    def _ensure_app(self):
        if self.injected:
            return
        import json
        import msal
        db = connect("sync", self.db_path)
        try:
            row = db.execute("SELECT value FROM settings WHERE key='onedrive.client_id'").fetchone()
            configured = json.loads(row[0]) if row else None
        finally:
            db.close()
        environment_id = os.environ.get("PHOTOHOST_CLIENT_ID", "").strip()
        client_id = self.client_id or environment_id or configured
        if not isinstance(client_id, str) or not client_id.strip():
            raise ConfigurationRequired("Configure PHOTOHOST_CLIENT_ID or the client ID in Settings")
        if self.app is None or client_id != self.active_client_id:
            self.app = msal.PublicClientApplication(
                client_id.strip(), authority="https://login.microsoftonline.com/consumers",
                token_cache=self.cache,
            )
            self.active_client_id = client_id

    def _state(self, state, *, account=None, error=None):
        db = connect("sync", self.db_path)
        try:
            with transaction(db):
                db.execute(
                    """INSERT INTO auth_state(owner_id,state,account_label,last_refresh_at,last_error)
                    VALUES(1,?,?,?,?) ON CONFLICT(owner_id) DO UPDATE SET
                    state=excluded.state, account_label=coalesce(excluded.account_label,account_label),
                    last_refresh_at=coalesce(excluded.last_refresh_at,last_refresh_at),
                    last_error=excluded.last_error""",
                    (state, account, utcnow() if state == "signed_in" else None, error),
                )
        finally:
            db.close()

    def _save(self):
        if self.cache is None or not self.cache.has_state_changed:
            return
        try:
            self._write_secret(self.cache_path, self.cache.serialize())
        except BaseException:
            self.cache.has_state_changed = True
            raise

    def _write_secret(self, path, text):
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(path.parent, 0o700)
        temporary = path.with_suffix(".pending")
        fd = os.open(temporary, os.O_CREAT | os.O_TRUNC | os.O_WRONLY, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as file:
                file.write(text)
                file.flush()
                os.fsync(file.fileno())
            os.chmod(temporary, 0o600)
            os.replace(temporary, path)
            sync_directory(path.parent)
            sync_directory(self.root)
        finally:
            temporary.unlink(missing_ok=True)

    def _pinned(self):
        # Deleting the token cache (and restarting sync) is the reset path.
        if not self.cache_path.exists():
            return None
        try:
            return self.account_path.read_text(encoding="utf-8").strip() or None
        except FileNotFoundError:
            return None

    def _account(self):
        """The library's pinned account; the first sign-in pins it so another account can't take over."""
        accounts = self.app.get_accounts()
        pinned = self._pinned()
        if pinned is None and len(accounts) == 1 and accounts[0].get("home_account_id"):
            pinned = accounts[0]["home_account_id"]
            if not self.account_path.exists() or self.account_path.read_text(encoding="utf-8").strip() != pinned:
                self._write_secret(self.account_path, pinned)
        return next((a for a in accounts if pinned and a.get("home_account_id") == pinned), None)

    def token(self, *, refresh=False):
        with self.lock:
            self._ensure_app()
            account = self._account()
            if account is None:
                if not (self.thread and self.thread.is_alive()):
                    self._state("needs_reauth" if self.cache_path.exists() else "signed_out")
                raise AuthenticationRequired("Sign in to OneDrive")
            result = self.app.acquire_token_silent_with_error(
                self.SCOPES, account=account, force_refresh=refresh,
            )
            self._save()
            if not result or "access_token" not in result:
                self._state("needs_reauth", error="OneDrive sign-in expired or was revoked")
                raise AuthenticationRequired("OneDrive sign-in expired or was revoked")
            self._state("signed_in", account=account.get("username"))
            return result["access_token"]

    def begin(self):
        with self.lock:
            if self.thread and self.thread.is_alive():
                return self._public_flow(self.flow)
            self._ensure_app()
            flow = self.app.initiate_device_flow(scopes=self.SCOPES)
            if "user_code" not in flow:
                raise AuthenticationRequired("Unable to start OneDrive device sign-in")
            self.flow = flow
            self._state("pending")
            self.thread = threading.Thread(target=self._complete, args=(flow,), daemon=True)
            self.thread.start()
            return self._public_flow(flow)

    @staticmethod
    def _public_flow(flow):
        return {key: flow.get(key) for key in
                ("user_code", "verification_uri", "expires_in", "message")}

    def _complete(self, flow):
        # Do not hold the token lock while MSAL polls for user approval.
        try:
            result = self.app.acquire_token_by_device_flow(flow)
            with self.lock:
                if "access_token" in result:
                    claims = result.get("id_token_claims", {})
                    accounts = [a for a in self.app.get_accounts()
                                if claims.get("oid") and a.get("local_account_id") == claims["oid"]]
                    pinned = self._pinned()
                    if pinned is not None and not any(a.get("home_account_id") == pinned for a in accounts):
                        for account in accounts:
                            self.app.remove_account(account)
                        self._save()
                        self._state("needs_reauth", error="Signed in with a different Microsoft account than this library uses")
                        return
                    if pinned is None and accounts:
                        self._write_secret(self.account_path, accounts[0]["home_account_id"])
                    self._save()
                    self._state("signed_in", account=claims.get("preferred_username"))
                else:
                    self._save()
                    self._state("needs_reauth", error="Device sign-in expired or was declined")
        except Exception:
            log.warning("Device sign-in failed; start sign-in again")
            self._state("needs_reauth", error="Device sign-in failed; start sign-in again")
