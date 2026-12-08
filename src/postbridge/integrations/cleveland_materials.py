"""Public Cleveland collection records and CC0 delivery images."""
from postbridge.integrations.material_catalog import (
    CatalogItemRejected, CatalogueSubject, MaterialRecord, plain, stated_date,
)
from postbridge.integrations.open_material_http import official_url

API = "https://openaccess-api.clevelandart.org/api/artworks"
OPEN_ACCESS = "https://www.clevelandart.org/open-access"
CC0 = "https://creativecommons.org/publicdomain/zero/1.0/"
IMAGE_HOST = "openaccess-cdn.clevelandart.org"


def parse_object(row):
    if not isinstance(row, dict):
        raise CatalogItemRejected("MATERIAL_FACTS_UNVERIFIED")
    identifier = row.get("id")
    card, title = row.get("url"), plain(row.get("title"), 220)
    date, kind = plain(row.get("creation_date"), 120), plain(row.get("type"), 100)
    official_card = any(official_url(card, host, "/art/") for host in ("www.clevelandart.org", "clevelandart.org"))
    if type(identifier) is not int or identifier <= 0 or not title or not date or not kind or not official_card:
        raise CatalogItemRejected("MATERIAL_FACTS_UNVERIFIED")
    images = row.get("images")
    web = images.get("web") if isinstance(images, dict) else None
    image = web.get("url") if isinstance(web, dict) else None
    if row.get("share_license_status") != "CC0" or not official_url(image, IMAGE_HOST, "/"):
        raise CatalogItemRejected("MATERIAL_IMAGE_RIGHTS_UNVERIFIED")
    creators = row.get("creators")
    names = (plain(author.get("description"), 150) for author in creators if isinstance(author, dict)) if isinstance(
        creators, list) else ()
    creator = ", ".join(filter(None, names))[:150] or None
    credit = plain(row.get("creditline"), 180) or "The Cleveland Museum of Art"
    try:
        subject = CatalogueSubject(id=f"cleveland_art:{identifier}", record_url=card, title=title, object_type=kind,
            date=stated_date(date, row.get("creation_date_earliest"), row.get("creation_date_latest")),
            creator=creator, fact_source_url=card, medium=plain(row.get("technique"), 150) or None)
        return MaterialRecord(reference=f"{API}/{identifier}", record_url=card, image_url=image, title=title,
            catalog_date=date, creator=subject.creator or "Unknown", credit=credit, license=CC0, origin_url=card,
            rights_evidence=f"CC0 image from the Open Access record. {OPEN_ACCESS}", subject=subject)
    except ValueError as exc:
        raise CatalogItemRejected("MATERIAL_FACTS_UNVERIFIED") from exc


class ClevelandCatalogue:
    id = "cleveland_art"
    name = "The Cleveland Museum of Art"
    search_language = "en"
    material_types = ("catalogued_object",)
    request_interval = .6
    default_backoff = 60

    def __init__(self, transport, scope):
        self.transport = transport
        self.rows = {}

    def search(self, phrase):
        payload = self.transport.json(API + "/", params={"q": phrase, "cc0": "1", "has_image": "1", "limit": 8})
        rows = payload.get("data") or []
        matches = {str(row["id"]): row for row in rows
                   if isinstance(row, dict) and type(row.get("id")) is int and row["id"] > 0}
        self.rows.update(matches)
        return [(identifier, "") for identifier in matches]

    def photo(self, lookup):
        return parse_object(self.rows.get(lookup[0]))

    def download(self, photo):
        return self.transport.image(photo.image_url) if official_url(photo.image_url, IMAGE_HOST, "/") else (b"", "")
