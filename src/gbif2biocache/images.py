"""Images: which of a record's media are in the portal's image-service, as la-pipelines'
image sync finds them.

la-pipelines does not look at the files. Its `ImageServiceSyncPipeline` downloads from the
portal's image-service the list of what it holds for the data resource
(`ws/exportDataset/<uid>`: a gzipped CSV with the id the service gave each file and the
address the file was loaded from) and joins it with the media each record was published
with, by that address:

- a medium whose address is already one of the image-service's (`recognisedPaths`) is in
  the service by definition: its id is what follows the last `=` of the address, and its
  format and licence are the published ones;
- any other medium is looked up in the list by its address. The id, format and licence are
  then the list's. An address that several media have (in one record or in several) gives
  its image to one of them only, whichever comes first.

The record then gets `imageIDs`, `soundIDs` and `videoIDs` (by the start of the format),
`imageID` when it has an image (the id of its first medium of any kind: copied as it is),
`multimedia` (`Image`, `Sound`, `Video`) and `multimediaLicense`.

This only reads. The step that sends new files to the image-service is another one
(`ImageServiceDiffLoadPipeline`) and is not here: a medium that is not in the service yet
gives the record nothing.

Not repeatable in la-pipelines, and fixed here: the order of a record's media (here the
published one) and which record keeps a shared address (here the first one read).
"""

from __future__ import annotations

import csv
import gzip
import urllib.request

from . import net

TIMEOUT = 300
REQUIRED = ("imageid", "identifier", "creator", "format", "license")
MIN_COLUMNS = 9  # la-pipelines drops a shorter line
KINDS = (("image", "Image", "imageIDs"), ("audio", "Sound", "soundIDs"), ("video", "Video", "videoIDs"))


class ImagesError(Exception):
    pass


def _http(url: str) -> bytes:
    return net.read(urllib.request.Request(url), TIMEOUT)


def java_hash(text: str) -> int:
    """Java's `String.hashCode`."""
    value = 0
    data = text.encode("utf-16-be")
    for index in range(0, len(data), 2):
        value = (31 * value + ((data[index] << 8) | data[index + 1])) & 0xFFFFFFFF
    return value


def hash_set_order(values: list[str]) -> list[str]:
    """The distinct values in the order a Java `HashSet` gives them back: by bucket, and
    inside a bucket as they were added. (Buckets that Java turns into trees, eight values
    or more in one, are not followed.)"""
    distinct = list(dict.fromkeys(values))
    capacity = 16
    while len(distinct) > capacity * 0.75:
        capacity *= 2

    def bucket(text: str) -> int:
        code = java_hash(text)
        return (code ^ (code >> 16)) & (capacity - 1)

    return sorted(distinct, key=bucket)  # a stable sort keeps the order of adding


def parse_export(body: bytes) -> dict[str, dict]:
    """The image-service's list for one data resource: address -> id, creator, format, licence.

    Read as la-pipelines reads it: line by line, a line that is no CSV or has fewer than
    nine values is left out, and of two lines with one address the first is kept."""
    if body[:2] == b"\x1f\x8b":
        body = gzip.decompress(body)
    lines = body.decode("utf-8").splitlines()
    if not lines:
        raise ImagesError("the image-service's list is empty: not even its header")
    try:
        header = [name.strip().lower() for name in next(csv.reader([lines[0]], escapechar="\\", strict=True))]
    except (csv.Error, StopIteration) as error:
        raise ImagesError(f"the header of the image-service's list cannot be read: {error}") from error
    missing = [name for name in REQUIRED if name not in header]
    if missing:
        raise ImagesError(f"the image-service's list has no column {', '.join(missing)}: is it ws/exportDataset?")
    at = {name: header.index(name) for name in REQUIRED}
    found: dict[str, dict] = {}
    for line in lines:  # the header too, as in la-pipelines: its "address" is the word identifier
        try:
            parts = next(csv.reader([line], escapechar="\\", strict=True))
        except (csv.Error, StopIteration):
            continue
        if len(parts) < MIN_COLUMNS:
            continue
        found.setdefault(
            parts[at["identifier"]],
            {"identifier": parts[at["imageid"]], "creator": parts[at["creator"]], "format": parts[at["format"]], "license": parts[at["license"]]},
        )  # fmt: skip
    return found


class Images:
    def __init__(self, base_url: str, http=_http, recognised: list[str] | None = None):
        """`recognised`: the starts of the addresses that are the image-service's own
        (la-pipelines' `recognisedPaths`); by default the service's address."""
        self.base_url = base_url.rstrip("/")
        self.http = http
        self.recognised = [path for path in (recognised or [self.base_url]) if path]
        self._lists: dict[str, dict[str, dict]] = {}
        self._taken: dict[str, set[str]] = {}

    def of_resource(self, data_resource: str) -> dict[str, dict]:
        if data_resource not in self._lists:
            try:
                body = self.http(f"{self.base_url}/ws/exportDataset/{data_resource}")
            except ImagesError:
                raise
            except Exception as error:
                raise ImagesError(f"the image-service did not give its list for {data_resource}: {error}") from error
            self._lists[data_resource] = parse_export(body)
            self._taken[data_resource] = set()
        return self._lists[data_resource]

    def items(self, data_resource: str, media: list[dict] | None) -> list[dict]:
        """The media of one record that the image-service holds, each with its id there."""
        if not media:
            return []
        held = self.of_resource(data_resource)
        taken = self._taken[data_resource]
        found = []
        for medium in media:
            address = medium.get("identifier")
            if address is None:
                continue
            if any(address.startswith(path) for path in self.recognised):
                found.append({"identifier": address[address.rfind("=") + 1 :], "format": medium.get("format"), "license": medium.get("license")})
            elif address in held and address not in taken:
                taken.add(address)
                found.append(held[address])
        return found

    def fields(self, data_resource: str, media: list[dict] | None) -> dict:
        """The fields la-pipelines' index step writes for those media."""
        items = self.items(data_resource, media)
        if not items:
            return {}
        ids: dict[str, list[str]] = {}
        kinds: list[str] = []
        licences: list[str] = []
        for item in items:
            if item.get("license"):
                licences.append(item["license"])
            for start, kind, field in KINDS:
                if (item.get("format") or "").startswith(start):
                    kinds.append(kind)
                    ids.setdefault(field, []).append(item["identifier"])
        fields: dict = dict(ids)
        if ids.get("imageIDs"):
            fields["imageID"] = items[0]["identifier"]
        if kinds:
            fields["multimedia"] = hash_set_order(kinds)
        if licences:
            fields["multimediaLicense"] = hash_set_order(licences)
        return fields
