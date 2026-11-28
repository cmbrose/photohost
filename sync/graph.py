import base64
import time
import logging
from contextlib import closing
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import quote, urljoin, urlsplit

import httpx

log = logging.getLogger(__name__)


SHARED_ROOT = "/Shared with me"


class DeltaExpired(RuntimeError):
    pass


class GraphSource:
    """All Graph and download requests are GETs; write methods are never exposed."""

    def __init__(self, auth, *, client=None, base_url="https://graph.microsoft.com/v1.0",
                 sleep=time.sleep, retries=5, now=lambda: datetime.now(timezone.utc)):
        self.auth = auth
        self.client = client or httpx.Client(timeout=httpx.Timeout(120, connect=30))
        self.base_url = base_url.rstrip("/")
        self.sleep, self.retries = sleep, retries
        self.now = now

    def _graph_url(self, url):
        full = urljoin(self.base_url + "/", url)
        expected, actual = urlsplit(self.base_url), urlsplit(full)
        if (actual.scheme, actual.netloc) != (expected.scheme, expected.netloc):
            raise ValueError("Graph pagination URL has an unexpected origin")
        return full

    def _delay(self, response, attempt):
        value = response.headers.get("Retry-After")
        if value:
            try:
                return max(0, float(value))
            except ValueError:
                try:
                    return max(0, (parsedate_to_datetime(value) -
                                   self.now()).total_seconds())
                except (ValueError, TypeError):
                    pass
        return min(60, 2 ** attempt)

    def _get(self, url, *, authenticated=True, stream=False):
        url = self._graph_url(url) if authenticated else url
        for attempt in range(self.retries + 1):
            headers = {"Authorization": f"Bearer {self.auth.token()}"} if authenticated else {}
            request = self.client.build_request("GET", url, headers=headers)
            if not authenticated:
                request.headers.pop("Authorization", None)
            response = self.client.send(request, stream=stream, follow_redirects=False, auth=None)
            if response.status_code == 401 and authenticated and attempt < self.retries:
                response.close()
                log.warning("Microsoft Graph rejected the access token; requesting renewal")
                self.auth.token(refresh=True)
                continue
            if response.status_code in (429, 500, 502, 503, 504) and attempt < self.retries:
                delay = self._delay(response, attempt)
                log.warning("Microsoft Graph request retrying after HTTP %s in %.1f seconds",
                            response.status_code, delay)
                response.close()
                self.sleep(delay)
                continue
            try:
                if not response.is_redirect:
                    response.raise_for_status()
            except Exception:
                response.close()
                raise
            return response
        raise RuntimeError("Graph retry budget exhausted")

    @staticmethod
    def _shared_from(item):
        shared = item.get("shared") or {}
        for field in ("sharedBy", "owner"):
            user = (shared.get(field) or {}).get("user") or {}
            if user.get("displayName") or user.get("email"):
                return user.get("displayName") or user["email"]
        return None

    @staticmethod
    def _folder(item, drive_id=None, parent_path=None):
        """A folder entry, following shared-folder shortcuts (remoteItem) to the owner's drive."""
        name = item.get("name", "")
        remote = item.get("remoteItem")
        if remote and "folder" in remote:
            # The shortcut lives in the user's drive; content lives in the sharer's drive.
            ref = remote.get("parentReference", {})
            if not remote.get("id") or not ref.get("driveId"):
                return None
            base = parent_path.rstrip("/") if parent_path is not None else ""
            entry = {"id": remote["id"], "name": name or remote.get("name", ""),
                     "drive_id": ref["driveId"], "path": f"{base}/{name or remote.get('name', '')}",
                     "shared": True}
            shared_from = GraphSource._shared_from(remote) or GraphSource._shared_from(item)
            if shared_from:
                entry["shared_from"] = shared_from
            return entry
        if "folder" not in item:
            return None
        if parent_path is not None:
            path = parent_path.rstrip("/") + "/" + name
        else:
            path = item.get("parentReference", {}).get("path", "").split(":", 1)[-1] + "/" + name
        entry = {"id": item["id"], "name": name,
                 "drive_id": item.get("parentReference", {}).get("driveId", drive_id), "path": path}
        if remote is not None:
            entry["shared"] = True
        shared_from = GraphSource._shared_from(item)
        if shared_from:
            entry["shared_from"] = shared_from
        return entry

    def list_folders(self, parent=None, drive_id=None, parent_path=None):
        prefix = f"drives/{quote(drive_id, safe='')}" if drive_id else "me/drive"
        node = f"items/{quote(parent, safe='')}" if parent else "root"
        url = f"{prefix}/{node}/children?$select=id,name,folder,remoteItem,parentReference,shared&$top=200"
        folders = []
        while url:
            with closing(self._get(url)) as response:
                page = response.json()
            for item in page.get("value", []):
                entry = self._folder(item, drive_id, parent_path)
                if entry:
                    folders.append(entry)
            url = page.get("@odata.nextLink")
        return folders

    def shared_folders(self):
        """Combine paged sharedWithMe results and shared shortcuts in My files."""
        url = "me/drive/sharedWithMe?allowexternal=true"
        folders = []
        while url:
            with closing(self._get(url)) as response:
                page = response.json()
            for item in page.get("value", []):
                entry = self._folder(item, parent_path=SHARED_ROOT)
                if entry and entry.get("shared"):
                    folders.append(entry)
            url = page.get("@odata.nextLink")
        folders.extend(folder for folder in self.list_folders(parent_path=SHARED_ROOT)
                       if folder.get("shared"))
        unique = {}
        for folder in folders:
            key = (folder["drive_id"], folder["id"])
            if key not in unique:
                unique[key] = folder
            elif folder.get("shared_from"):
                unique[key]["shared_from"] = folder["shared_from"]
        for folder in unique.values():
            if folder.get("shared_from"):
                continue
            url = (f"drives/{quote(folder['drive_id'], safe='')}/items/"
                   f"{quote(folder['id'], safe='')}?$select=shared")
            try:
                with closing(self._get(url)) as response:
                    shared_from = self._shared_from(response.json())
            except httpx.HTTPStatusError as error:
                if error.response.status_code not in (403, 404):
                    raise
                log.warning("Shared folder owner metadata unavailable (HTTP %s)",
                            error.response.status_code)
                continue
            if shared_from:
                folder["shared_from"] = shared_from
        return list(unique.values())

    def resolve_share(self, link):
        """Resolve a OneDrive sharing URL to a folder entry via GET /shares/{id}/driveItem."""
        link = (link or "").strip()
        parts = urlsplit(link)
        if parts.scheme != "https" or not parts.netloc:
            raise ValueError("Enter an https OneDrive sharing link")
        share_id = "u!" + base64.urlsafe_b64encode(link.encode("utf-8")).decode("ascii").rstrip("=")
        url = (f"shares/{quote(share_id, safe='')}/driveItem"
               "?$select=id,name,folder,remoteItem,parentReference,shared")
        with closing(self._get(url)) as response:
            item = response.json()
        entry = self._folder(item, parent_path=SHARED_ROOT)
        if not entry:
            raise ValueError("The sharing link does not point to a folder")
        entry["shared"] = True
        return entry

    def changes_since(self, source, token=None):
        url = token or (f"drives/{quote(source['drive_id'], safe='')}/items/"
                        f"{quote(source['folder_item_id'], safe='')}/delta")
        try:
            with closing(self._get(url)) as response:
                page = response.json()
        except httpx.HTTPStatusError as error:
            if error.response.status_code == 410:
                raise DeltaExpired("The OneDrive delta checkpoint expired") from error
            raise
        checkpoint = page.get("@odata.nextLink") or page.get("@odata.deltaLink")
        if not checkpoint:
            raise RuntimeError("Graph delta page has no durable checkpoint")
        self._graph_url(checkpoint)
        return page.get("value", []), checkpoint, "@odata.nextLink" not in page

    def fetch(self, drive_id, item_id):
        url = f"drives/{quote(drive_id, safe='')}/items/{quote(item_id, safe='')}/content"
        response = self._get(url, stream=True)
        for _ in range(5):
            if not response.is_redirect:
                return response
            location = urljoin(str(response.url), response.headers.get("location", ""))
            response.close()
            if urlsplit(location).scheme != "https":
                raise ValueError("OneDrive download redirect must use HTTPS")
            # The signed CDN URL is a capability: never send the Graph bearer token.
            response = self._get(location, authenticated=False, stream=True)
        response.close()
        raise RuntimeError("Too many OneDrive download redirects")
