"""Where a point is, by the portal's own layers.

la-pipelines does not take the country and the province of a record from GBIF: it looks the
coordinates up in shapefiles the portal chooses (`geocodeConfig` in its la-pipelines.yaml),
and that is where `stateProvince`, `biome` and some checks of the index come from. This
module asks the same layers the same questions:

- the country of a point: the country layer, else the sea layer (EEZ), else what the four
  corners of a square around the point agree on (`GeocodeShpIntersectService`);
- whether the country the record names is the one of its coordinates, or would be with a
  sign changed or the two swapped (GBIF's `LocationMatcher`, which la-pipelines runs on its
  own layers, so a coarse country layer gives other answers than GBIF's);
- the province of a point, and the name the portal's list of provinces gives it. A name
  that is not in that list is dropped (`StateProvinceParser`), also when the layer gave it;
- land or sea, from the bitmap of the biome layer (`BinaryBitmapLookup`);
- whether the point is the centre of its country or province (`CentrePoints`).

la-pipelines puts a bitmap in front of the country and province layers to save lookups; it
is not read here: every point is looked up in the layer itself.

The layers are read with DuckDB's spatial extension. The configuration is a JSON file:

    {"country": {"path": "/data/pipelines-shp/political", "field": "ISO_A2", "buffer": 0.135,
                 "mapping": {"CX": "AU"}},
     "eez": {"path": "/data/pipelines-shp/eez", "field": "ISO2", "buffer": 0.135},
     "stateProvince": {"path": "/data/pipelines-shp/provincias", "field": "nameunit",
                       "buffer": 0, "encoding": "ISO-8859-1"},
     "biome": {"path": "/data/pipelines-shp/gadm0"},
     "stateProvinceNames": "/path/stateProvinces.tsv",
     "stateProvinceCentrePoints": "/path/stateProvinceCentrePoints.txt",
     "countryCentrePoints": null}

Paths have no extension, as in la-pipelines.yaml. Every part but `country` can be left out.
Without `countryCentrePoints`, la-pipelines' own file is used.
"""

from __future__ import annotations

import json
import math
from decimal import ROUND_HALF_UP, Decimal
from importlib import resources
from pathlib import Path

LAYERS = ("country", "eez", "stateProvince")
ANTARCTICA_LATITUDE = -60

# LocationParser tries these, in this order, on a point that is not in the record's country.
TRANSFORMS = (
    (("PRESUMED_NEGATED_LATITUDE",), lambda lat, lng: (-lat, lng)),
    (("PRESUMED_NEGATED_LONGITUDE",), lambda lat, lng: (lat, -lng)),
    (("PRESUMED_NEGATED_LATITUDE", "PRESUMED_NEGATED_LONGITUDE"), lambda lat, lng: (-lat, -lng)),
    (("PRESUMED_SWAPPED_COORDINATE",), lambda lat, lng: (lng, lat)),
)
# The issues GBIF's own lookup gave, which the lookup here replaces.
REPLACED = frozenset(
    {"COUNTRY_COORDINATE_MISMATCH", "COUNTRY_DERIVED_FROM_COORDINATES", "PRESUMED_NEGATED_LATITUDE",
     "PRESUMED_NEGATED_LONGITUDE", "PRESUMED_SWAPPED_COORDINATE"}
)  # fmt: skip
# gbif-api's OccurrenceIssue.GEOSPATIAL_RULES: with one of them the record is not spatially valid.
GEOSPATIAL_RULES = frozenset(
    {"ZERO_COORDINATE", "COORDINATE_OUT_OF_RANGE", "COORDINATE_INVALID", "COUNTRY_COORDINATE_MISMATCH",
     "PRESUMED_SWAPPED_COORDINATE", "PRESUMED_NEGATED_LONGITUDE", "PRESUMED_NEGATED_LATITUDE"}
)  # fmt: skip


class BadGeocodeConfig(Exception):
    pass


def valid(lat, lng) -> bool:
    return lat is not None and lng is not None and -90 <= lat <= 90 and -180 <= lng <= 180


def published_point(lat, lng, gbif_issues) -> tuple:
    """The point as published. GBIF moves a point it presumes negated or swapped;
    la-pipelines flags it and leaves it where it was."""
    if lat is None or lng is None:
        return lat, lng
    issues = set(gbif_issues or ())
    if "PRESUMED_SWAPPED_COORDINATE" in issues:
        lat, lng = lng, lat
    if "PRESUMED_NEGATED_LATITUDE" in issues:
        lat = -lat
    if "PRESUMED_NEGATED_LONGITUDE" in issues:
        lng = -lng
    return lat, lng


def _confused() -> tuple[dict[str, set[str]], dict[str, set[str]]]:
    """GBIF's pairs of countries taken for one another: (equivalent, confused)."""
    equivalent: dict[str, set[str]] = {}
    confused: dict[str, set[str]] = {}
    text = resources.files("gbif2biocache.data").joinpath("confused-country-pairs.txt").read_text(encoding="utf-8")
    for line in text.splitlines():
        if not line or line.startswith("#"):
            continue
        a, b, with_issue = (part.strip() for part in line.split(",")[:3])
        target = confused if with_issue.lower() == "true" else equivalent
        for one, other in ((a.upper(), b.upper()), (b.upper(), a.upper())):
            target.setdefault(one, set()).update((one, other))
    return equivalent, confused


def _centre_points(text: str) -> dict[str, tuple[float, float]]:
    """la-pipelines' centre points: name, latitude, longitude and columns not used here."""
    centres = {}
    for line in text.splitlines():
        parts = line.strip().split("\t")
        if len(parts) in (3, 4, 7, 8):
            centres[parts[0].upper().replace('"', "")] = (float(parts[1]), float(parts[2]))
    return centres


def _decimals(value: float) -> int:
    text = repr(float(value))
    return len(text.split(".")[1]) if "." in text and "e" not in text else 0


def _is_centre(centres: dict, name, lat, lng) -> bool:
    """Whether the point is the centre of the place, to the decimals the point has."""
    centre = centres.get(str(name).upper()) if name else None
    if centre is None:
        return False

    def rounded(value: float, places: int) -> float:
        return float(Decimal(repr(value)).quantize(Decimal(1).scaleb(-places), rounding=ROUND_HALF_UP))

    return rounded(centre[0], _decimals(lat)) == lat and rounded(centre[1], _decimals(lng)) == lng


class Geocoder:
    def __init__(self, config: dict):
        import duckdb

        if "country" not in config:
            raise BadGeocodeConfig("the geocode configuration needs a `country` layer")
        self.config = config
        self.db = duckdb.connect()
        try:
            self.db.execute("LOAD spatial")
        except duckdb.Error:
            self.db.execute("INSTALL spatial")
            self.db.execute("LOAD spatial")
        self._cache: dict[str, dict] = {layer: {} for layer in LAYERS}
        for layer in LAYERS:
            if layer in config:
                self._load(layer, config[layer])
        self.mapping = (config["country"].get("mapping") or {}) if "country" in config else {}
        self.equivalent, self.confused = _confused()
        self.state_names = self._names(config.get("stateProvinceNames"))
        self.state_centres = self._centres(config.get("stateProvinceCentrePoints")) if config.get("stateProvinceCentrePoints") else {}
        self.country_centres = self._centres(config.get("countryCentrePoints"))
        self._biome = self._bitmap(config.get("biome"))

    @classmethod
    def from_file(cls, path: str | Path) -> Geocoder:
        try:
            config = json.loads(Path(path).read_text(encoding="utf-8"))
        except (OSError, ValueError) as error:
            raise BadGeocodeConfig(f"{path}: {error}") from error
        if not isinstance(config, dict):
            raise BadGeocodeConfig(f"{path}: not a JSON object")
        return cls(config)

    # -- reading the configuration -------------------------------------------------------

    def _load(self, layer: str, spec: dict) -> None:
        import duckdb

        shp = f"{spec['path']}.shp"
        if not Path(shp).exists():
            raise BadGeocodeConfig(f"{layer}: {shp} does not exist")
        options = f", open_options=['ENCODING={spec['encoding']}']" if spec.get("encoding") else ""
        field = str(spec["field"]).replace('"', '""')
        try:
            self.db.execute(
                f'CREATE TABLE "{layer}" AS SELECT row_number() OVER () AS n, CAST("{field}" AS VARCHAR) AS value, geom '
                f"FROM ST_Read(?{options})",
                [shp],
            )
        except duckdb.Error as error:
            hint = "" if spec.get("encoding") else ' (a layer with accents and no .cpg file needs "encoding": "ISO-8859-1")'
            raise BadGeocodeConfig(f"{layer}: {shp} cannot be read with field {spec['field']}{hint}: {error}") from error

    @staticmethod
    def _names(path) -> dict[str, str] | None:
        """The portal's list of provinces: a name as it may come, and the name it is given."""
        if not path:
            return None
        names = {}
        for line in Path(path).read_text(encoding="utf-8").splitlines():
            key, tab, value = line.partition("\t")
            if tab and key.strip():
                names.setdefault(key.strip().upper(), value.strip())
        return names

    @staticmethod
    def _centres(path) -> dict:
        if path:
            return _centre_points(Path(path).read_text(encoding="utf-8"))
        own = resources.files("gbif2biocache.data").joinpath("country-centre-points.txt")
        return _centre_points(own.read_text(encoding="utf-8"))

    @staticmethod
    def _bitmap(spec):
        if not spec:
            return None
        try:
            from PIL import Image
        except ImportError as error:
            raise BadGeocodeConfig("the biome layer is a bitmap: it needs Pillow (pip install gbif2biocache[geocode])") from error
        Image.MAX_IMAGE_PIXELS = None
        image = Image.open(f"{spec['path']}.png").convert("RGB")
        return image.size, image.load()

    # -- the layers ----------------------------------------------------------------------

    def _intersect(self, layer: str, points: list[tuple[float, float]]) -> dict:
        """The value of the layer at each point: {point: value or None}."""
        cache = self._cache[layer]
        wanted = [p for p in dict.fromkeys(points) if p not in cache and valid(*p)]
        for start in range(0, len(wanted), 5000):
            chunk = wanted[start : start + 5000]
            values = ",".join(f"({i},{lat!r}::DOUBLE,{lng!r}::DOUBLE)" for i, (lat, lng) in enumerate(chunk))
            rows = self.db.execute(
                f'SELECT p.i, arg_min(l.value, l.n) FROM (VALUES {values}) AS p(i, lat, lng) '
                f'JOIN "{layer}" l ON ST_Contains(l.geom, ST_Point(p.lng, p.lat)) GROUP BY p.i'
            ).fetchall()
            for point in chunk:
                cache[point] = None
            for i, value in rows:
                cache[chunk[i]] = value
        return {p: cache.get(p) for p in points}

    def _buffered(self, layer: str, points: list[tuple[float, float]]) -> dict:
        """For points outside every shape of the layer: what the four corners of a square
        around each agree on."""
        buffer = self.config[layer].get("buffer") or 0
        if not buffer or not points:
            return {p: None for p in points}
        corners = {
            p: [(p[0] - buffer, p[1] - buffer), (p[0] + buffer, p[1] - buffer), (p[0] - buffer, p[1] + buffer), (p[0] + buffer, p[1] + buffer)]
            for p in points
        }
        found = self._intersect(layer, [corner for four in corners.values() for corner in four])
        answers = {}
        for point, four in corners.items():
            values = {found.get(corner) for corner in four} - {None}
            answers[point] = values.pop() if len(values) == 1 else None
        return answers

    def prepare(self, points) -> None:
        """Look many points up at once; the answers stay for `country_of` and `state_of`."""
        points = [p for p in dict.fromkeys(points) if valid(*p)]
        self._countries(points)
        if "stateProvince" in self.config:
            self._states(points)

    def _countries(self, points: list) -> dict:
        cache = self._cache.setdefault("countries", {})
        todo = [p for p in points if p not in cache]
        if todo:
            answer = dict(self._intersect("country", todo))
            missing = [p for p in todo if answer[p] is None]
            if missing and "eez" in self.config:
                answer.update(self._intersect("eez", missing))
                missing = [p for p in missing if answer[p] is None]
            if missing:
                answer.update(self._buffered("country", missing))
                missing = [p for p in missing if answer[p] is None]
            if missing and "eez" in self.config:
                answer.update(self._buffered("eez", missing))
            for point in todo:
                code = answer[point]
                cache[point] = self.mapping.get(code, code) if code else None
        return cache

    def _states(self, points: list) -> dict:
        cache = self._cache.setdefault("states", {})
        todo = [p for p in points if p not in cache]
        if todo:
            answer = dict(self._intersect("stateProvince", todo))
            missing = [p for p in todo if answer[p] is None]
            answer.update(self._buffered("stateProvince", missing))
            cache.update(answer)
        return cache

    # -- the questions -------------------------------------------------------------------

    def country_of(self, lat: float, lng: float, supplied: str | None = None) -> str | None:
        """The ISO code of the country at a point, or None. `supplied` is the country the
        record names: south of 60° S, a record that names no country, or names Antarctica,
        is in Antarctica."""
        if not valid(lat, lng):
            return None
        if lat < ANTARCTICA_LATITUDE and supplied in (None, "AQ"):
            return "AQ"
        code = self._countries([(lat, lng)])[(lat, lng)]
        return code if code and len(code) == 2 and code.isalpha() and code != "ZZ" else None

    def match_country(self, supplied: str | None, lat: float, lng: float) -> tuple[str | None, list[str]]:
        """The country of a record with coordinates, and the issues of the comparison
        (GBIF's `LocationMatcher`)."""
        found = self.country_of(lat, lng, supplied)
        if supplied is None:
            return (found, ["COUNTRY_DERIVED_FROM_COORDINATES"]) if found else (None, [])
        if found == supplied:
            return supplied, []
        if found and found in self.equivalent.get(supplied, ()):
            return found, []
        if found and found in self.confused.get(supplied, ()):
            return found, ["COUNTRY_DERIVED_FROM_COORDINATES"]
        for issues, transform in TRANSFORMS:
            if self.country_of(*transform(lat, lng), supplied) == supplied:
                return supplied, list(issues)
        return supplied, ["COUNTRY_COORDINATE_MISMATCH"]

    def state_of(self, lat: float, lng: float) -> str | None:
        if "stateProvince" not in self.config or not valid(lat, lng):
            return None
        return self._states([(lat, lng)])[(lat, lng)]

    def formal_state(self, name: str | None) -> str | None:
        """The name the portal's list gives a province, or None for a name that is not in
        it. Without a list the name stays."""
        if name is None or self.state_names is None:
            return name
        return self.state_names.get(str(name).strip().upper()) or None

    def biome_of(self, lat: float, lng: float) -> str | None:
        """TERRESTRIAL or MARINE, by the pixel of the biome bitmap the point falls on."""
        if self._biome is None or not valid(lat, lng):
            return None
        (width, height), pixels = self._biome
        x = math.floor((lng + 180) / 360 * (width - 1) + 0.5)
        y = height - 1 - math.floor((lat + 90) / 180 * (height - 1) + 0.5)
        return "MARINE" if pixels[x, y][:3] == (255, 255, 255) else "TERRESTRIAL"

    def place(self, lat, lng, supplied_country, country_name, published_state, verbatim_state) -> dict:
        """What la-pipelines' LocationTransform works out from the layers for one record:
        `country` (ISO code), `stateProvince`, `biome` and `issues`.

        `country_name` gives the name of a country code; `published_state` is the record's
        province as interpreted, `verbatim_state` as published."""
        issues: list[str] = []
        country, state, biome = supplied_country, published_state, None
        located = valid(lat, lng)
        if located:
            country, issues = self.match_country(supplied_country, lat, lng)
            state = self.state_of(lat, lng) or published_state
            biome = self.biome_of(lat, lng)
            # verifyLocationInfo
            if country and _is_centre(self.country_centres, country_name(country), lat, lng):
                issues.append("COORDINATES_CENTRE_OF_COUNTRY")
            if state:
                state = self.formal_state(state)
                if verbatim_state and str(verbatim_state).strip():
                    supplied = self.formal_state(verbatim_state) or str(verbatim_state)
                    if state is None or supplied.lower() != state.lower():
                        issues.append("STATE_COORDINATE_MISMATCH")
                if state and _is_centre(self.state_centres, state, lat, lng):
                    issues.append("COORDINATES_CENTRE_OF_STATEPROVINCE")
        # validateStateProvince: with or without coordinates
        state = self.formal_state(state) if state else None
        return {"country": country, "stateProvince": state, "biome": biome, "issues": issues}
