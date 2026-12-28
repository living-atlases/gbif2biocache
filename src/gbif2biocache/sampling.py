"""The values of the portal's spatial layers at each record's point (`cl*`, `el*`).

la-pipelines' sampling step sends the different points of a data resource to the portal's
spatial service, which answers with the value of every layer at each point, and the index
gets one field per layer: `cl…` (a named area: a province, a protected site) and `el…` (a
number: a temperature, an altitude). This does the same, with the same calls:

- `GET fields`: the layers; the enabled ones are sampled;
- `POST intersect/batch` with the layers and the points: starts a job;
- `GET intersect/batch/<id>` until it is finished, then the zip it names, a CSV with a row
  per point.

It asks the portal's service to work: a job per 25,000 different points, as la-pipelines.
"""

from __future__ import annotations

import csv
import io
import json
import time
import urllib.parse
import urllib.request
import zipfile

from . import net
from .mapping import java_double

BATCH = 25_000  # la-pipelines' samplingService.batchSize
TIMEOUT = 120
POLL_SECONDS = 1.0
WAIT_SECONDS = 3600


class SamplingError(Exception):
    pass


def _http(url: str, form: dict | None = None) -> bytes:
    data = urllib.parse.urlencode(form).encode("ascii") if form is not None else None
    request = urllib.request.Request(url, data=data, headers={"Accept": "application/json, */*;q=0.8"})
    if form is None:
        return net.read(request, TIMEOUT)
    with urllib.request.urlopen(request, timeout=TIMEOUT) as response:  # starts a job: not tried again
        return response.read()


class Sampler:
    def __init__(self, base_url: str, http=_http, sleep=time.sleep):
        self.base = base_url.rstrip("/")
        self.http = http
        self.sleep = sleep
        self._fields: list[str] | None = None
        self._values: dict[tuple[float, float], dict] = {}
        self.jobs = 0
        self.unanswered = 0  # points the service gave no row for: their records get no layer

    def fields(self) -> list[str]:
        if self._fields is None:
            try:
                listed = json.loads(self.http(f"{self.base}/fields"))
            except (OSError, ValueError) as error:
                raise SamplingError(f"{self.base}/fields: {error}") from error
            self._fields = [str(field["id"]) for field in listed if field.get("enabled")]
        return self._fields

    def prepare(self, points) -> None:
        """Sample the points not sampled yet; the answers stay for `values`."""
        wanted = [p for p in dict.fromkeys(points) if p not in self._values and None not in p]
        if not wanted or not self.fields():
            return
        for start in range(0, len(wanted), BATCH):
            chunk = wanted[start : start + BATCH]
            answered = dict(self._job(chunk))
            for point in chunk:
                self._values[point] = answered.get(point, {})
            self.unanswered += sum(1 for point in chunk if point not in answered)

    def _job(self, points: list[tuple[float, float]]):
        # as la-pipelines writes them: Java's text of each number
        coordinates = ",".join(f"{java_double(lat)},{java_double(lng)}" for lat, lng in points)
        try:
            started = json.loads(self.http(f"{self.base}/intersect/batch", {"fids": ",".join(self.fields()), "points": coordinates}))
            batch = started["batchId"]
            self.jobs += 1
            waited = 0.0
            while True:
                status = json.loads(self.http(f"{self.base}/intersect/batch/{batch}"))
                state = str(status.get("status") or "").lower()
                if state == "finished":
                    break
                if state == "error" or waited >= WAIT_SECONDS:
                    raise SamplingError(f"sampling job {batch} of {self.base} ended as '{state or 'unknown'}' after {waited:.0f} s")
                self.sleep(POLL_SECONDS)
                waited += POLL_SECONDS
            archive = zipfile.ZipFile(io.BytesIO(self.http(status["downloadUrl"])))
        except (OSError, ValueError, KeyError, zipfile.BadZipFile) as error:
            raise SamplingError(f"sampling at {self.base}: {error}") from error
        for name in archive.namelist():
            if name.endswith("/"):
                continue
            rows = csv.reader(io.TextIOWrapper(archive.open(name), encoding="utf-8"))
            header = next(rows, None)
            for row in rows:
                if header is None or len(row) != len(header):
                    continue
                values: dict = {}
                for field, text in zip(header[2:], row[2:]):
                    if not text.strip():
                        continue
                    if field.startswith("el"):
                        try:
                            values[field] = float(text)
                        except ValueError:
                            pass
                    else:
                        values[field] = text
                try:
                    yield (float(row[0]), float(row[1])), values
                except ValueError:
                    continue

    def values(self, lat, lng) -> dict:
        """The layers' values at a point: {} for a point that was not sampled."""
        if lat is None or lng is None:
            return {}
        if (lat, lng) not in self._values:
            self.prepare([(lat, lng)])
        return self._values.get((lat, lng), {})
