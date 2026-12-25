"""File identity for completed material reservations on one editorial source."""

from urllib.parse import urlsplit

from postbridge.services.topic_novelty import _channel_material

FILE_REPEAT = "MATERIAL_FILE_REPEAT"


def _record_url(value):
    if not isinstance(value, str) or not value:
        return None
    try:
        parts = urlsplit(value.strip())
        if parts.scheme != "https" or not parts.hostname or parts.username or parts.password:
            return None
        return parts.hostname.lower(), parts.port or 443, parts.path or "/", parts.query
    except ValueError:
        return None


class MaterialHistory:
    def __init__(self, selections):
        self.references = set()
        self.urls = set()
        self.digests = set()
        self.editions = set()
        for row in selections:
            snapshot = row.snapshot
            if edition := snapshot.get("edition_key"):
                self.editions.add(edition)
            for frame in snapshot.get("frames", []):
                provider = frame.get("provider") or snapshot.get("provider")
                if provider and (reference := frame.get("reference")):
                    self.references.add((provider, reference))
                if url := _record_url(frame.get("record_url")):
                    self.urls.add(url)
                if digest := frame.get("sha256"):
                    self.digests.add(digest)

    @classmethod
    def for_channel(cls, db, tenant_id, channel_id, source_task_id):
        return cls(_channel_material(db, tenant_id, channel_id, include_ordinary=True, source_task_id=source_task_id))

    def known_source(self, provider, record):
        return (provider, record.reference) in self.references or _record_url(record.record_url) in self.urls

    def repeats(self, provider, photos):
        return any(digest in self.digests or self.known_source(provider, record)
                   for record, _, _, digest in photos)
