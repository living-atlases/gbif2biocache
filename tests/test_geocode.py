"""The portal's own layers: country, province, biome and the checks that need them."""

import json

import duckdb
import pytest
from conftest import ATTRIBUTION, OCCURRENCES, VERBATIMS

from gbif2biocache import geocode
from gbif2biocache.cli import main
from gbif2biocache.convert import convert
from gbif2biocache.mapping import DocBuilder

NAMES = {"ES": "Spain", "FR": "France", "AQ": "Antarctica"}.get


def square(west, south, east, north):
    return f"POLYGON(({west} {south},{east} {south},{east} {north},{west} {north},{west} {south}))"


def write_layer(path, field, shapes):
    db = duckdb.connect()
    db.execute("LOAD spatial")
    rows = " UNION ALL ".join(f"SELECT '{value}' AS \"{field}\", ST_GeomFromText('{wkt}') AS geom" for value, wkt in shapes)
    db.execute(f"COPY ({rows}) TO '{path}.shp' WITH (FORMAT GDAL, DRIVER 'ESRI Shapefile')")


@pytest.fixture(scope="module")
def layers(tmp_path_factory):
    """A land of two countries side by side, a sea to the west and two provinces."""
    folder = tmp_path_factory.mktemp("layers")
    write_layer(folder / "political", "ISO_A2", [("ES", square(-10, 35, 0, 45)), ("FR", square(0, 35, 10, 45)), ("CX", square(100, 0, 101, 1))])
    write_layer(folder / "eez", "ISO2", [("ES", square(-15, 35, -10, 45))])
    write_layer(folder / "provinces", "name", [("Madrid", square(-5, 39, -3, 41)), ("Sevilla", square(-7, 36, -5, 38))])
    (folder / "names.tsv").write_text("Madrid\tMadrid\nComunidad de Madrid\tMadrid\nGerona\tGerona\n", encoding="utf-8")
    (folder / "centres.txt").write_text("Madrid\t40.0123\t-4.0456\n", encoding="utf-8")
    config = {
        "country": {"path": str(folder / "political"), "field": "ISO_A2", "buffer": 0.5, "mapping": {"CX": "ES"}},
        "eez": {"path": str(folder / "eez"), "field": "ISO2", "buffer": 0.5},
        "stateProvince": {"path": str(folder / "provinces"), "field": "name", "buffer": 0},
        "stateProvinceNames": str(folder / "names.tsv"),
        "stateProvinceCentrePoints": str(folder / "centres.txt"),
    }
    (folder / "geocode.json").write_text(json.dumps(config), encoding="utf-8")
    return folder


@pytest.fixture(scope="module")
def geocoder(layers):
    return geocode.Geocoder.from_file(layers / "geocode.json")


def test_the_country_of_a_point(geocoder):
    assert geocoder.country_of(40, -4) == "ES"
    assert geocoder.country_of(40, 4) == "FR"
    assert geocoder.country_of(40, -12) == "ES"  # at sea: the EEZ layer
    assert geocoder.country_of(40, 10.3) == "FR"  # outside every shape: the corners around it agree
    assert geocoder.country_of(34.8, 0) is None  # the corners give two countries
    assert geocoder.country_of(40, 60) is None
    assert geocoder.country_of(0.5, 100.5) == "ES"  # the portal maps that territory to its country
    assert geocoder.country_of(-70, 0) == "AQ" and geocoder.country_of(-70, 0, "ES") is None
    assert geocoder.country_of(95, 0) is None


def test_the_country_the_record_names_against_its_coordinates(geocoder):
    assert geocoder.match_country("ES", 40, -4) == ("ES", [])
    # a point of the other country that would be in this one with the sign of the longitude changed
    assert geocoder.match_country("ES", 40, 4) == ("ES", ["PRESUMED_NEGATED_LONGITUDE"])
    assert geocoder.match_country("ES", -40, -4) == ("ES", ["PRESUMED_NEGATED_LATITUDE"])
    assert geocoder.match_country("ES", -40, 4) == ("ES", ["PRESUMED_NEGATED_LATITUDE", "PRESUMED_NEGATED_LONGITUDE"])
    assert geocoder.match_country("ES", -4, 40) == ("ES", ["PRESUMED_SWAPPED_COORDINATE"])
    assert geocoder.match_country("ES", 20, 60) == ("ES", ["COUNTRY_COORDINATE_MISMATCH"])
    assert geocoder.match_country(None, 40, 4) == ("FR", ["COUNTRY_DERIVED_FROM_COORDINATES"])
    assert geocoder.match_country(None, 20, 60) == (None, [])
    # GBIF's pairs of countries taken for one another: Guadeloupe is France, without an issue
    assert geocoder.match_country("GP", 40, 4) == ("FR", [])


def test_the_province_is_the_layers_and_only_if_the_portal_lists_it(geocoder):
    place = geocoder.place(40.5, -4.5, "ES", NAMES, "Toledo", "Toledo")
    assert place["stateProvince"] == "Madrid"  # the layer's value wins over the published one
    assert place["issues"] == ["STATE_COORDINATE_MISMATCH"]
    assert geocoder.place(40.5, -4.5, "ES", NAMES, "Comunidad de Madrid", "Comunidad de Madrid")["issues"] == []
    # a province of the layer the portal's list does not have is dropped
    assert geocoder.place(37, -6, "ES", NAMES, None, None)["stateProvince"] is None
    # outside the layer: the published name, by the list
    assert geocoder.place(44, -1, "ES", NAMES, "gerona", "gerona") == {"country": "ES", "stateProvince": "Gerona", "biome": None, "issues": []}
    assert geocoder.place(44, -1, "ES", NAMES, "Lugo", "Lugo")["stateProvince"] is None
    # without coordinates nothing is looked up, and the list still applies
    assert geocoder.place(None, None, "ES", NAMES, "Gerona", "Gerona") == {"country": "ES", "stateProvince": "Gerona", "biome": None, "issues": []}
    assert geocoder.place(None, None, None, NAMES, "Lugo", "Lugo")["stateProvince"] is None


def test_the_centre_of_a_province_to_the_decimals_of_the_point(geocoder):
    assert "COORDINATES_CENTRE_OF_STATEPROVINCE" in geocoder.place(40.01, -4.05, "ES", NAMES, None, None)["issues"]
    assert "COORDINATES_CENTRE_OF_STATEPROVINCE" in geocoder.place(40.0, -4.0, "ES", NAMES, None, None)["issues"]
    assert "COORDINATES_CENTRE_OF_STATEPROVINCE" not in geocoder.place(40.02, -4.05, "ES", NAMES, None, None)["issues"]
    # la-pipelines' own list of countries: Spain's centre
    centre = geocoder.country_centres["SPAIN"]
    assert "COORDINATES_CENTRE_OF_COUNTRY" in geocoder.place(round(centre[0], 1), round(centre[1], 1), "ES", NAMES, None, None)["issues"]


def test_the_point_as_published():
    assert geocode.published_point(40, -4, ["COORDINATE_ROUNDED"]) == (40, -4)
    assert geocode.published_point(40, -4, ["PRESUMED_NEGATED_LONGITUDE"]) == (40, 4)
    assert geocode.published_point(40, -4, ["PRESUMED_NEGATED_LATITUDE", "PRESUMED_NEGATED_LONGITUDE"]) == (-40, 4)
    assert geocode.published_point(40, -4, ["PRESUMED_SWAPPED_COORDINATE"]) == (-4, 40)
    assert geocode.published_point(None, -4, ["PRESUMED_SWAPPED_COORDINATE"]) == (None, -4)


def test_biome_from_the_bitmap(layers):
    image = pytest.importorskip("PIL.Image")
    picture = image.new("RGBA", (361, 181), (255, 255, 255, 255))  # a pixel per degree, all sea
    for x in range(170, 181):  # land from 10° W to 0°
        for y in range(45, 56):  # and from 45° N down to 35° N
            picture.putpixel((x, y), (0, 0, 0, 255))
    picture.save(layers / "biome.png")
    config = json.loads((layers / "geocode.json").read_text())
    geocoder = geocode.Geocoder({**config, "biome": {"path": str(layers / "biome")}})
    assert geocoder.biome_of(40, -4) == "TERRESTRIAL" and geocoder.biome_of(40, -30) == "MARINE"
    assert geocoder.place(40, -4, "ES", NAMES, None, None)["biome"] == "TERRESTRIAL"


def test_a_document_takes_the_place_from_the_layers(schema, geocoder):
    occ = {**OCCURRENCES[0], "decimalLatitude": 40.5, "decimalLongitude": -4.5, "countryCode": "FR", "stateProvince": "Toledo",
           "issue": ["COUNTRY_COORDINATE_MISMATCH", "COORDINATE_ROUNDED"], "hasGeospatialIssues": True}  # fmt: skip
    verb = {**VERBATIMS[0], "countryCode": "ES", "stateProvince": "Toledo"}
    doc = DocBuilder(schema, ATTRIBUTION, geocoder=geocoder).build(occ, verb)
    assert (doc["countryCode"], doc["country"], doc["stateProvince"]) == ("ES", "Spain", "Madrid")
    # GBIF's own verdict on the country is replaced by the layers'
    assert "COUNTRY_COORDINATE_MISMATCH" not in doc["assertions"] and "STATE_COORDINATE_MISMATCH" in doc["assertions"]
    assert doc["spatiallyValid"] is True

    # GBIF moved this point to the other side; la-pipelines leaves it and flags it
    occ = {**occ, "decimalLatitude": 40.0, "decimalLongitude": -4.0, "issue": ["PRESUMED_NEGATED_LONGITUDE"], "stateProvince": None}
    doc = DocBuilder(schema, ATTRIBUTION, geocoder=geocoder).build(occ, {**verb, "stateProvince": None})
    assert doc["decimalLongitude"] == 4.0 and doc["lat_long"] == "40.0,4.0"
    assert "PRESUMED_NEGATED_LONGITUDE" in doc["geospatialIssues"] and doc["spatiallyValid"] is False
    assert "stateProvince" not in doc


def test_the_points_of_an_export_are_looked_up_in_batches(export_dir, monkeypatch):
    class Layers:
        prepared = []

        def prepare(self, points):
            self.prepared.append(list(points))

        def place(self, lat, lng, *rest):
            return {"country": "ES", "stateProvince": None, "biome": "MARINE", "issues": []}

    monkeypatch.setattr("gbif2biocache.convert.POINTS_BATCH", 2)
    layers = Layers()
    docs, _ = convert(export_dir, ATTRIBUTION, geocoder=layers)
    docs = list(docs)
    assert len(layers.prepared) == -(-len(docs) // 2) and all(doc["biome"] == "MARINE" for doc in docs)


def test_a_configuration_that_cannot_be_read(tmp_path, export_dir, capsys):
    with pytest.raises(geocode.BadGeocodeConfig, match="does not exist"):
        geocode.Geocoder({"country": {"path": str(tmp_path / "nothing"), "field": "ISO_A2"}})
    with pytest.raises(geocode.BadGeocodeConfig, match="country"):
        geocode.Geocoder({})
    bad = tmp_path / "bad.json"
    bad.write_text("[]")
    assert main(["convert", str(export_dir), "--data-resource", "dr1", "--geocode", str(bad), "--out", str(tmp_path / "o.jsonl")]) == 1
    assert "not a JSON object" in capsys.readouterr().err
