"""Sensitive species: the service's rules, and what they do to a document.

Every coordinate and place here is invented."""

import urllib.error

import pytest
from conftest import ATTRIBUTION, OCCURRENCES, VERBATIMS

from gbif2biocache import sensitive
from gbif2biocache.cli import main
from gbif2biocache.convert import convert
from gbif2biocache.mapping import DocBuilder, UnsupportedGeneralisation
from gbif2biocache.taxonomy import Answers

# The rules of a portal, as its service gives them (api/generalisations).
RULES = [
    {"action": "message", "field": "dwc:informationWithheld", "message": "Record is {1} in {2}. Information withheld by {0}.", "append": True, "trigger": "WITHHOLD"},
    {"action": "message", "field": "dwc:dataGeneralizations", "message": "Record is {1} in {2}. Generalised to {3} by {0}.", "append": True, "trigger": "GENERALISE"},
    {"action": "latLong", "latitudeField": "dwc:decimalLatitude", "longitudeField": "dwc:decimalLongitude"},
    {"action": "clear", "field": "dwc:verbatimLatitude"},
    {"action": "clear", "field": "dwc:locality"},
    {"action": "retain", "field": "dwc:municipality"},
    {"action": "retain", "field": "dwc:stateProvince"},
    {"action": "retain", "field": "dwc:country"},
    {"action": "clear", "field": "http://unknown.org/gridReference"},
    {"action": "add", "field": "dwc:coordinateUncertaintyInMeters", "retainUnparsable": False, "useSensitivity": True, "add": 0},
    {"action": "add", "field": "http://unknown.org/generalisationToApplyInMetres", "retainUnparsable": False, "useSensitivity": True, "add": 0},
    {"action": "add", "field": "http://unknown.org/generalisationInMetres", "retainUnparsable": False, "useSensitivity": True, "add": 0},
    {"action": "clear", "field": "dwc:eventID"},
    {"action": "retain", "field": "dwc:year"},
]  # fmt: skip


def instance(generalisation="10km", **more):
    found = {
        "authority": "The Committee",
        "category": {"id": "EN", "value": "Endangered"},
        "zone": {"id": "ESP", "name": "Spain"},
        "generalisation": {"generalisation": generalisation} if generalisation else None,
        **more,
    }
    return found


def report(*instances, **flags):
    return {"valid": True, "sensitive": True, "loadable": True, "report": {"taxon": {"instances": list(instances)}}, **flags}


class Service:
    """A sensitive data service that knows one sensitive species."""

    def __init__(self, answer=None, rules=RULES, sensitive_names=("Vinciguerria attenuata",)):
        self.answer = answer if answer is not None else report(instance())
        self.rules, self.names, self.calls = rules, sensitive_names, []

    def __call__(self, url, body=None):
        self.calls.append((url.rsplit("/", 1)[-1], body))
        if url.endswith("/generalisations"):
            return self.rules
        if url.endswith("/isSensitive"):
            return body["scientificName"] in self.names
        return self.answer

    def asked(self, what):
        return [body for name, body in self.calls if name == what]


def apply(supplied, *instances, rules=RULES):
    return sensitive.apply(rules, supplied, [sensitive.Instance.from_json(found) for found in instances or (instance(),)])


def test_java_s_numbers():
    assert [sensitive.java_round(value) for value in (2.5, -2.5, -2.51, 0.49)] == [3, -2, -3, 0]
    assert [sensitive.parse_int(text) for text in ("500", "+5", "-1", "500.0", " 500", "5e2", "99999999999")] == [500, 5, -1, None, None, None, None]
    assert [sensitive.parse_double(text) for text in ("43.25", " -3.5 ", "1e2", "2.0d", "abc", "1_0", "", None)] == [43.25, -3.5, 100.0, 2.0, None, None, None, None]


def test_java_s_message_format():
    pattern = "Record is {1} in {2}. Generalised to {3} by {0}."
    assert sensitive.message_format(pattern, ["A", "B", "C", "D"]) == "Record is B in C. Generalised to D by A."
    assert sensitive.message_format("it''s {0}, not '{0}'", [None]) == "it's null, not {0}"
    with pytest.raises(sensitive.SensitiveDataError):
        sensitive.message_format("{name}", [])


def test_how_far_a_rule_generalises():
    ten = sensitive.Rule("10km")
    assert (ten.metres, ten.withhold) == (10000, False)
    assert ten.format(ten.latitude(40.4168, -3.7038)) == "40.4"
    assert ten.format(ten.longitude(40.4168, -3.7038)) == "-3.7"
    one = sensitive.Rule(" 1 km ")
    assert one.format(one.latitude(40.4168, -3.7038)) == "40.42" and one.format(one.longitude(40.4168, -3.7038)) == "-3.70"
    hundred = sensitive.Rule("100km")
    assert hundred.format(hundred.latitude(40.4168, -3.7038)) == "40" and hundred.format(hundred.longitude(40.4168, -3.7038)) == "-4"
    assert sensitive.Rule("500m").metres == 500
    assert (sensitive.Rule("withhold").metres, sensitive.Rule("WITHHOLD").withhold) == (1_000_000, True)
    with pytest.raises(sensitive.SensitiveDataError, match="10 miles"):
        sensitive.Rule("10 miles")


def test_a_generalised_record():
    supplied = {
        "decimalLatitude": "40.4168", "decimalLongitude": "-3.7038", "coordinateUncertaintyInMeters": "250.0",
        "locality": "By the old mill", "municipality": "Somewhere", "eventID": "E-1", "year": "1972",
        "verbatimLatitude": None,
    }  # fmt: skip
    original, altered = apply(supplied)
    assert altered == {
        "dataGeneralizations": "Record is Endangered in Spain. Generalised to 10km by The Committee.",
        "decimalLatitude": "40.4",
        "decimalLongitude": "-3.7",
        "locality": None,
        "coordinateUncertaintyInMeters": "10000",  # "250.0" is no whole number for Java: it starts from 0
        "generalisationToApplyInMetres": "10000",
        "generalisationInMetres": "10000",
        "eventID": None,
    }
    assert original == {
        "dataGeneralizations": None,
        "decimalLatitude": "40.4168",
        "decimalLongitude": "-3.7038",
        "locality": "By the old mill",
        "coordinateUncertaintyInMeters": "250.0",
        "generalisationToApplyInMetres": None,
        "generalisationInMetres": None,
        "eventID": "E-1",
    }


def test_the_uncertainty_adds_to_a_whole_number_only():
    assert apply({"coordinateUncertaintyInMeters": "500"})[1]["coordinateUncertaintyInMeters"] == "10500"
    assert apply({"coordinateUncertaintyInMeters": "-1"})[1]["coordinateUncertaintyInMeters"] == "9999"
    assert apply({"coordinateUncertaintyInMeters": "about 30"})[1]["coordinateUncertaintyInMeters"] == "10000"
    assert apply({})[1]["coordinateUncertaintyInMeters"] == "10000"
    kept = [{"action": "add", "field": "dwc:coordinateUncertaintyInMeters", "add": 5}]  # retainUnparsable by default
    assert apply({"coordinateUncertaintyInMeters": "about 30"}, rules=kept) == ({}, {})
    assert apply({"coordinateUncertaintyInMeters": "30"}, rules=kept)[1] == {"coordinateUncertaintyInMeters": "10035"}


def test_a_note_the_record_already_had_is_kept_in_front():
    _, altered = apply({"dataGeneralizations": "UTM 10x10"})
    assert altered["dataGeneralizations"] == "UTM 10x10 Record is Endangered in Spain. Generalised to 10km by The Committee."


def test_a_withheld_record():
    supplied = {"decimalLatitude": "40.4168", "decimalLongitude": "-3.7038", "locality": "By the old mill"}
    original, altered = apply(supplied, instance("WITHHOLD"))
    assert (altered["decimalLatitude"], altered["decimalLongitude"], altered["locality"]) == (None, None, None)
    assert altered["informationWithheld"] == "Record is Endangered in Spain. Information withheld by The Committee."
    assert "dataGeneralizations" not in altered
    assert altered["coordinateUncertaintyInMeters"] == "1000000"
    assert original["decimalLatitude"] == "40.4168"


def test_the_first_instance_decides_a_field():
    _, altered = apply({"decimalLatitude": "40.4168", "decimalLongitude": "-3.7038"}, instance("1km", authority="First"), instance("10km"))
    assert (altered["decimalLatitude"], altered["generalisationInMetres"]) == ("40.42", "1000")
    assert altered["dataGeneralizations"].endswith("Generalised to 1km by First.")


def test_an_instance_without_a_rule_and_coordinates_that_are_no_numbers():
    _, altered = apply({"decimalLatitude": "40.4168", "decimalLongitude": "-3.7038"}, instance(None))
    # the service's client gives the latitude back for the longitude then; so does this
    assert altered == {"decimalLatitude": "40.4168", "decimalLongitude": "40.4168", "coordinateUncertaintyInMeters": "0",
                       "generalisationToApplyInMetres": "0", "generalisationInMetres": "0"}  # fmt: skip
    original, altered = apply({"decimalLatitude": "north", "decimalLongitude": "-3.7038"})
    assert (original["decimalLatitude"], altered["decimalLatitude"], altered["decimalLongitude"]) == ("north", None, "-3.7")


def test_the_service_is_asked_once_per_species_and_per_place():
    http = Service()
    service = sensitive.SensitiveData("http://sds/", http_json=http)
    assert service.is_sensitive("Vinciguerria attenuata", "1") and service.is_sensitive("Vinciguerria attenuata", "1")
    assert not service.is_sensitive("Parus major", None)
    supplied = {"scientificName": "Vinciguerria attenuata", "taxonConceptID": "1", "country": "Spain", "stateProvince": None}
    for _ in range(2):
        outcome = service.generalise("dr1", {**supplied, "decimalLatitude": "40.4168", "decimalLongitude": "-3.7038"}, False)
    assert outcome.sensitive == "generalised" and outcome.generalisation_in_metres == "10000"
    assert service.fields()[:3] == ["informationWithheld", "dataGeneralizations", "decimalLatitude"]
    assert [name for name, _ in http.calls] == ["isSensitive", "isSensitive", "report", "generalisations"]
    assert http.asked("report") == [{"scientificName": "Vinciguerria attenuata", "taxonId": "1", "dataResourceUid": "dr1", "country": "Spain"}]


def test_when_a_record_counts_as_already_generalised():
    service = sensitive.SensitiveData("http://sds", http_json=Service())
    name = {"scientificName": "Vinciguerria attenuata"}
    moved = {**name, "decimalLatitude": "40.4168", "decimalLongitude": "-3.7038"}
    assert service.generalise("dr1", moved, False).sensitive == "generalised"
    assert service.generalise("dr1", moved, True).sensitive == "alreadyGeneralised"  # published with a note
    assert service.generalise("dr1", {**name, "decimalLatitude": "40.4", "decimalLongitude": "-3.7"}, False).sensitive == "alreadyGeneralised"
    assert service.generalise("dr1", name, False).sensitive == "generalised"  # no coordinates


def test_a_report_that_is_not_sensitive_or_not_valid():
    service = sensitive.SensitiveData("http://sds", http_json=Service(report(sensitive=False, valid=False, loadable=False)))
    outcome = service.generalise("dr1", {"scientificName": "Vinciguerria attenuata"}, False)
    assert outcome.sensitive is None and outcome.altered == {}
    assert outcome.issues == ["SENSITIVITY_REPORT_INVALID", "SENSITIVITY_REPORT_NOT_LOADABLE"]


def test_a_service_that_fails_stops_the_conversion():
    def down(url, body=None):
        raise urllib.error.HTTPError(url, 404, "Not Found", None, None)

    with pytest.raises(sensitive.SensitiveDataError, match="Not Found"):
        sensitive.SensitiveData("http://sds", http_json=down).is_sensitive("A", None)
    with pytest.raises(sensitive.SensitiveDataError, match="isSensitive gave None"):
        sensitive.SensitiveData("http://sds", http_json=lambda url, body=None: None).is_sensitive("A", None)
    with pytest.raises(sensitive.SensitiveDataError, match="cannot apply"):
        sensitive.SensitiveData("http://sds", http_json=Service(rules=[{"action": "blur", "field": "dwc:locality"}])).rules()
    with pytest.raises(sensitive.SensitiveDataError, match="without instances"):
        sensitive.SensitiveData("http://sds", http_json=Service({"valid": True, "sensitive": True, "loadable": True})).generalise("dr1", {}, False)


def test_answers_kept_between_runs_but_never_the_rules(tmp_path):
    path = str(tmp_path / "answers.sqlite")
    first = Service()
    service = sensitive.SensitiveData("http://sds", http_json=first, answers=Answers(path))
    service.is_sensitive("Vinciguerria attenuata", "1"), service.is_sensitive("Parus major", None), service.rules()
    service.generalise("dr1", {"scientificName": "Vinciguerria attenuata"}, False)
    second = Service(sensitive_names=())
    again = sensitive.SensitiveData("http://sds", http_json=second, answers=Answers(path))
    assert again.is_sensitive("Vinciguerria attenuata", "1") and not again.is_sensitive("Parus major", None)
    assert again.generalise("dr1", {"scientificName": "Vinciguerria attenuata"}, False).sensitive == "generalised"
    assert [name for name, _ in second.calls] == ["generalisations"]


# -- the document ------------------------------------------------------------------------

OCC = {**OCCURRENCES[0], "locality": "By the old mill", "eventID": "E-1", "dataGeneralizations": "published note"}
VERB = {
    **VERBATIMS[0], "decimalLatitude": "40.4168", "decimalLongitude": "-3.7038", "locality": " By the old mill ",
    "verbatimLatitude": "40° 25' 0.5 N", "eventID": "E-1", "municipality": "Somewhere",
}  # fmt: skip
SECRET = ("40.4168", "-3.7038", "old mill", "E-1", "40°")


def builder(schema, http=None, **more):
    return DocBuilder(schema, ATTRIBUTION, sensitive=sensitive.SensitiveData("http://sds", http_json=http or Service()), **more)


def test_a_document_of_a_sensitive_species(schema):
    plain = DocBuilder(schema, ATTRIBUTION).build(OCC, VERB)
    assert (plain["decimalLatitude"], plain["locality"], plain["raw_locality"], plain["eventID"]) == (40.4168, "By the old mill", " By the old mill ", "E-1")
    made = builder(schema)
    doc = made.build(OCC, VERB)
    assert (doc["decimalLatitude"], doc["decimalLongitude"], doc["coordinateUncertaintyInMeters"]) == (40.4, -3.7, 10000.0)
    assert (doc["lat_long"], doc["point-0.0001"], doc["point-1"], doc["geodeticDatum"]) == ("40.4,-3.7", "40.4,-3.7", "40,-4", "EPSG:4326")
    assert (doc["raw_decimalLatitude"], doc["raw_decimalLongitude"], doc["raw_coordinateUncertaintyInMeters"]) == ("40.4", "-3.7", "10000")
    assert doc["sensitive"] == "generalised"
    assert doc["dataGeneralizations"] == "Record is Endangered in Spain. Generalised to 10km by The Committee."
    assert (doc["generalisationInMetres"], doc["generalisationToApplyInMetres"]) == ("10000", "10000")
    assert (doc["sensitive_decimalLatitude"], doc["sensitive_decimalLongitude"]) == ("40.4168", "-3.7038")
    assert (doc["sensitive_locality"], doc["sensitive_eventID"], doc["sensitive_coordinateUncertaintyInMeters"]) == ("By the old mill", "E-1", "250.0")
    assert doc["sensitive_verbatimLatitude"] == VERB["verbatimLatitude"]
    for gone in ("locality", "raw_locality", "eventID", "verbatimLatitude", "informationWithheld", "sensitive_dataGeneralizations"):
        assert gone not in doc, gone
    # what was kept: the place names, the date, the taxon
    assert (doc["municipality"], doc["country"], doc["year"]) == ("Somewhere", plain["country"], 1972)
    # nothing outside sensitive_* still tells the place
    for name, value in doc.items():
        if not name.startswith("sensitive_"):
            assert not any(secret in str(value) for secret in SECRET), (name, value)
    # everything else is the document of a record that is not sensitive
    changed = {"decimalLatitude", "decimalLongitude", "coordinateUncertaintyInMeters", "raw_decimalLatitude", "raw_decimalLongitude",
               "raw_coordinateUncertaintyInMeters", "locality", "raw_locality", "eventID", "verbatimLatitude", "sensitive", "dataGeneralizations",
               "generalisationInMetres", "generalisationToApplyInMetres", "lat_long", "lastLoadDate", "lastProcessedDate", "firstLoadedDate"}  # fmt: skip
    changed |= {name for name in doc if name.startswith(("sensitive_", "point-"))}
    assert {name: value for name, value in doc.items() if name not in changed} == {name: value for name, value in plain.items() if name not in changed}
    assert made.report.sensitive == {"generalised": 1}
    assert made.sensitive.http_json.asked("report") == [
        {"scientificName": doc["scientificName"], "taxonId": doc["taxonConceptID"], "dataResourceUid": "dr603", "country": doc["country"]}
    ]


def test_a_value_only_gbif_has_is_cleared_too(schema):
    verb = {name: value for name, value in VERB.items() if name != "eventID"}
    assert DocBuilder(schema, ATTRIBUTION).build(OCC, verb)["eventID"] == "E-1"
    doc = builder(schema).build(OCC, verb)
    assert "eventID" not in doc and doc["sensitive_eventID"] == "E-1"


def test_a_note_published_with_the_record(schema):
    verb = {**VERB, "dataGeneralizations": "published note"}
    plain = DocBuilder(schema, ATTRIBUTION).build(OCC, verb)
    # la-pipelines keeps the plain name for its own step: a published note is only raw_
    assert plain["raw_dataGeneralizations"] == "published note" and "dataGeneralizations" not in plain
    doc = builder(schema).build(OCC, verb)
    note = "published note Record is Endangered in Spain. Generalised to 10km by The Committee."
    assert (doc["sensitive"], doc["dataGeneralizations"], doc["raw_dataGeneralizations"]) == ("alreadyGeneralised", note, note)
    assert doc["sensitive_dataGeneralizations"] == "published note"


def test_a_species_that_is_not_sensitive_is_left_alone(schema):
    http = Service(sensitive_names=())
    made = builder(schema, http)
    assert _without_dates(made.build(OCC, VERB)) == _without_dates(DocBuilder(schema, ATTRIBUTION).build(OCC, VERB))
    assert [name for name, _ in http.calls] == ["isSensitive"] and made.report.sensitive == {}


def _without_dates(doc):
    return {name: value for name, value in doc.items() if name not in ("lastLoadDate", "lastProcessedDate", "firstLoadedDate")}


def test_a_withheld_record_has_no_point(schema):
    doc = builder(schema, Service(report(instance("WITHHOLD")))).build(OCC, VERB)
    for gone in ("decimalLatitude", "decimalLongitude", "lat_long", "point-1", "geodeticDatum", "raw_decimalLatitude", "dataGeneralizations"):
        assert gone not in doc, gone
    assert doc["informationWithheld"].startswith("Record is Endangered in Spain. Information withheld")
    assert (doc["sensitive"], doc["sensitive_decimalLatitude"], doc["coordinateUncertaintyInMeters"]) == ("generalised", "40.4168", 1000000.0)


def test_issues_of_the_sensitive_step_are_assertions(schema):
    doc = builder(schema, Service(report(sensitive=False, valid=False))).build(OCC, VERB)
    assert doc["assertions"][-1] == "SENSITIVITY_REPORT_INVALID" and "sensitive" not in doc and doc["decimalLatitude"] == 40.4168
    http = Service()
    nameless = builder(schema, http).build(OCCURRENCES[1], {"gbifID": 1002})  # no match, and no published name
    assert nameless["assertions"][-1] == "NAME_NOT_SUPPLIED" and http.calls == []


def test_a_rule_this_cannot_apply_stops_the_conversion(schema):
    rules = [*RULES[:-1], {"action": "clear", "field": "dwc:year"}]
    with pytest.raises(UnsupportedGeneralisation, match="'year'"):
        builder(schema, Service(rules=rules)).build(OCC, VERB)


def test_the_layers_are_sampled_at_the_generalised_point(schema, export_dir):
    class Layers:
        asked = []

        def prepare(self, points):
            self.asked.extend(points)

        def values(self, lat, lng):
            return {"cl2": f"{lat},{lng}"}

    layers = Layers()
    docs, made = convert(export_dir, ATTRIBUTION, sampler=layers, sensitive=sensitive.SensitiveData("http://sds", http_json=Service()))
    docs = list(docs)
    assert layers.asked == [(40.4, -3.7)] and docs[0]["cl2"] == "40.4,-3.7"
    assert made.docs == len(docs) == 3 and made.fields["cl2"] == 1 and made.sensitive == {"generalised": 1}


def test_load_refuses_another_machine_without_the_sensitive_step(export_dir, tmp_path, capsys):
    attribution = tmp_path / "attribution.json"
    attribution.write_text('{"11111111-2222-3333-4444-555555555555": {"dataResourceUid": "dr603"}}')
    arguments = ["load", str(export_dir), "--attribution", str(attribution), "--solr", "https://solr.example.org/solr/biocache", "--allow-remote"]
    assert main(arguments) == 2
    assert "--without-sensitive" in capsys.readouterr().err
