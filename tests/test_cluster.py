"""Duplicates: the keys, GBIF's rules for two records, the clusters and their fields."""

import gzip
import json

from conftest import ATTRIBUTION, OCCURRENCES, VERBATIMS

from gbif2biocache import cluster
from gbif2biocache.cli import main
from gbif2biocache.cluster import Candidate, Clusters, keys, relation, relations, representative
from gbif2biocache.mapping import DocBuilder

SEEN = {
    "dataResourceUid": "dr1", "speciesID": "100", "taxonConceptID": "100", "scientificName": "Lynx pardinus", "countryCode": "ES",
    "basisOfRecord": "HUMAN_OBSERVATION", "decimalLatitude": 40.4168, "decimalLongitude": -3.7038, "year": 2020, "month": 5, "day": 17,
}  # fmt: skip


def doc(record_id, **more):
    made = {"id": record_id, **SEEN, **more}
    return {name: value for name, value in made.items() if value is not None}


def candidate(record_id="a", **more):
    return Candidate.of(doc(record_id, **more))


def test_identifiers_are_compared_without_punctuation():
    assert cluster.normalize_id("MA-123.456 / b") == "MA123456B"
    assert cluster.normalize_id("--") is None and cluster.normalize_id(None) is None
    assert {"SN", "NOAPLICA", "COLLECTORNUMBERSN", "[]"} <= cluster.OMIT_IDS


def test_the_keys_of_an_observation():
    assert keys(candidate(recordedBy="Wanjiru | Okafor")) == ["100|40417|-3704|2020|5|17", "100|2020|[Wanjiru | Okafor]"]
    assert keys(candidate(day=None)) == []  # no day: no key by place and date
    assert keys(candidate(dataResourceUid=None)) == []
    assert keys(candidate(decimalLatitude=-0.0005, decimalLongitude=0.0005))[0].startswith("100|0|1|")  # Java's rounding


def test_the_keys_of_a_specimen():
    specimen = candidate(
        basisOfRecord="PRESERVED_SPECIMEN", occurrenceID="urn:MA:1", catalogNumber="MA-1", recordNumber="na", fieldNumber="...",
        otherCatalogNumbers=["MA-1", "K 22"], typeStatus=["HOLOTYPE", "SYNTYPE"], decimalLatitude=None,
    )  # fmt: skip
    assert keys(specimen) == ["100|URNMA1", "100|null", "100|MA1", "100|K22", "100|HOLOTYPE", "100|SYNTYPE"]
    # an observation with the same identifiers gets none of the keys by identifier
    assert keys(candidate(occurrenceID="urn:MA:1", decimalLatitude=None)) == []


def test_the_same_species_at_the_same_point_is_a_duplicate_whatever_the_day():
    why = relation(candidate("a"), candidate("b", year=1990, month=1, day=1))
    assert why == "SAME_ACCEPTED_SPECIES,SAME_DATE,SAME_COORDINATES,SAME_COUNTRY"


def test_how_near_two_records_have_to_be():
    near = candidate("b", decimalLatitude=40.4178)  # about 110 m
    far = candidate("c", decimalLatitude=40.4268)  # about 1.1 km
    assert relation(candidate("a"), near) == "SAME_ACCEPTED_SPECIES,SAME_DATE,WITHIN_200m,WITHIN_2Km,SAME_COUNTRY"
    assert relation(candidate("a"), far) is None
    # within two kilometres it takes an identifier in common
    assert relation(candidate("a", recordNumber="K-22"), candidate("c", decimalLatitude=40.4268, fieldNumber="k 22")) == (
        "SAME_ACCEPTED_SPECIES,SAME_DATE,WITHIN_2Km,SAME_COUNTRY,IDENTIFIERS_OVERLAP"
    )
    assert relation(candidate("a", recordNumber="s.n."), candidate("c", decimalLatitude=40.4268, recordNumber="S.N.")) is None
    assert relation(candidate("a"), candidate("d", decimalLatitude=50.0)) is None
    assert relation(candidate("a"), candidate("e", speciesID="101")) is None


def test_records_without_coordinates_and_in_other_countries():
    bare = {"decimalLatitude": None, "decimalLongitude": None}
    assert relation(candidate("a", **bare), candidate("b", **bare)) is None
    assert relation(candidate("a", catalogNumber="X1", **bare), candidate("b", catalogNumber="x-1", **bare)) == (
        "SAME_ACCEPTED_SPECIES,SAME_DATE,NON_CONFLICTING_COORDINATES,SAME_COUNTRY,IDENTIFIERS_OVERLAP"
    )
    assert relation(candidate("a"), candidate("b", countryCode="PT")) is None
    assert "NON_CONFLICTING_COUNTRY" in relation(candidate("a"), candidate("b", countryCode=None))
    # one with a latitude alone and the other with nothing is not "no conflict" for GBIF's rule
    assert relation(candidate("a", catalogNumber="X1", decimalLongitude=None), candidate("b", catalogNumber="X1", **bare)) is None


def test_collectors_and_types():
    assert "SAME_RECORDER_NAME" in relation(candidate("a", recordedBy="Okafor, L."), candidate("b", recordedBy="OKAFOR, l."))
    assert "SAME_RECORDER_NAME" not in relation(candidate("a", recordedBy="Okafor, L."), candidate("b", recordedBy="Okafor"))
    # two types of one name are related whatever else differs, also the country
    types = relation(candidate("a", typeStatus=["HOLOTYPE"]), candidate("b", typeStatus=["Holotype", "ISOTYPE"], countryCode="PT", decimalLatitude=1.0))
    assert types == "SAME_ACCEPTED_SPECIES,SAME_DATE,DIFFERENT_COUNTRY,SAME_SPECIMEN,TYPIFICATION_RELATION"
    assert relation(candidate("a", typeStatus=["ISOTYPE"]), candidate("b", typeStatus=["PARATYPE"], decimalLatitude=1.0)).endswith(",TYPIFICATION_RELATION")


def test_the_representative_of_a_cluster():
    coarse, fine, finer = candidate("a", decimalLatitude=40.4), candidate("b"), candidate("c", decimalLongitude=-3.70381)
    assert representative([coarse, fine, finer]).id == "c"  # the most decimals
    assert representative([candidate("b", day=None), candidate("c")]).id == "c"  # then the most complete date
    assert representative([candidate("c"), candidate("b")]).id == "b"  # then the lowest id
    assert representative([candidate("a", decimalLatitude=40.0, decimalLongitude=-3.0), candidate("b", decimalLatitude=None)]).id == "a"


def test_the_relations_of_the_candidates_of_a_key():
    group = [candidate("a"), candidate("b", dataResourceUid="dr2"), candidate("c", decimalLatitude=40.4178)]
    assert relations(group) == [
        ("b", "a", "dr2", "dr1", "SAME_ACCEPTED_SPECIES,SAME_DATE,SAME_COORDINATES,SAME_COUNTRY"),
        ("c", "a", "dr1", "dr1", "SAME_ACCEPTED_SPECIES,SAME_DATE,WITHIN_200m,WITHIN_2Km,SAME_COUNTRY"),
    ]
    assert relations([candidate("a"), candidate("b", speciesID="7")]) == []
    assert relations([candidate(str(number)) for number in range(50)]) == []  # too many to compare
    assert len(relations([candidate(str(number)) for number in range(49)])) == 48


def test_a_member_that_is_not_related_to_the_representative():
    # a chain: a - b - c, each about 150 m from the next, a and c 300 m apart. c is the most precise.
    a, b = candidate("a", decimalLatitude=40.4141), candidate("b", decimalLatitude=40.4154)
    c = candidate("c", decimalLatitude=40.41681)
    found = relations([a, b, c])
    # a is not within 200 m of c, so the pair it is in decides: b becomes a duplicate of a (the lowest id of
    # that pair). la-pipelines then keeps a as the representative for the members that follow, so b, which is
    # related to c, is written as a duplicate of a again, and a itself is nobody's duplicate.
    assert [(dup, rep) for dup, rep, *_ in found] == [("b", "a"), ("b", "a")]
    assert found[0][4].split(",")[2:4] == found[1][4].split(",")[2:4] == ["WITHIN_200m", "WITHIN_2Km"]


def test_an_index_is_clustered(tmp_path):
    docs = [
        doc("a"), doc("b", dataResourceUid="dr2"), doc("c"),
        doc("x", speciesID="7", taxonConceptID="7"), doc("y", speciesID="8", taxonConceptID="8", year=None),
    ]  # fmt: skip
    out = tmp_path / "clusters.sqlite"
    counts = cluster.cluster(docs, out)
    assert counts == {"records": 5, "keys": 4, "groups": 1, "dropped_groups": 0, "relations": 2, "in_cluster": 3}
    found = Clusters(out)
    assert len(found) == 3 and found.fields("x") == {} and found.fields("y") == {}
    # with a limit to the memory of its database it finds the same
    assert cluster.cluster(docs, tmp_path / "limited.sqlite", memory_gb=0.5) == counts
    assert found.fields("a") == {
        "isInCluster": True, "isRepresentativeOf": ["b", "c"], "associatedOccurrences": "b|c",
        "duplicateStatus": "REPRESENTATIVE", "duplicateType": ["SAME_DATASET", "DIFFERENT_DATASET"],
    }  # fmt: skip
    assert found.fields("b") == {
        "isInCluster": True, "isDuplicateOf": "a", "associatedOccurrences": "a", "duplicateStatus": "ASSOCIATED",
        "duplicateJustification": ["SAME_ACCEPTED_SPECIES", "SAME_DATE", "SAME_COORDINATES", "SAME_COUNTRY"],
        "duplicateType": ["DIFFERENT_DATASET"],
    }  # fmt: skip
    assert found.fields("c")["duplicateType"] == ["SAME_DATASET"]


def test_the_dataset_of_a_record_is_its_data_resource(tmp_path):
    """Two GBIF datasets in one data resource (repatriated records) are the same dataset, as in la-pipelines."""
    docs = [doc("a", dynamicProperties_gbifDatasetKey="k1"), doc("b", dynamicProperties_gbifDatasetKey="k2"), doc("c", dataResourceUid="dr2")]
    cluster.cluster(docs, tmp_path / "clusters.sqlite")
    found = Clusters(tmp_path / "clusters.sqlite")
    assert found.fields("b")["duplicateType"] == ["SAME_DATASET"]
    assert found.fields("c")["duplicateType"] == ["DIFFERENT_DATASET"]


def test_a_record_with_two_representatives_keeps_the_lowest(tmp_path):
    # m is at p's point on the day, and shares the collector and year with the more precise n elsewhere
    docs = [
        doc("m", recordedBy="Okafor"),
        doc("p"),
        doc("n", recordedBy="Okafor", decimalLatitude=40.41685, day=1),
    ]
    out = tmp_path / "clusters.sqlite"
    cluster.cluster(docs, out)
    found = Clusters(out)
    assert found.fields("m")["isDuplicateOf"] == "n" and found.fields("m")["duplicateStatus"] == "REPRESENTATIVE"
    assert found.fields("m")["isRepresentativeOf"] == ["p"] and found.fields("m")["associatedOccurrences"] == "n"
    assert found.fields("p")["isDuplicateOf"] == "m" and found.fields("n")["isRepresentativeOf"] == ["m"]


def test_groups_of_fifty_are_left_alone(tmp_path):
    counts = cluster.cluster([doc(f"r{number:02}") for number in range(50)], tmp_path / "clusters.sqlite")
    assert (counts["dropped_groups"], counts["groups"], counts["in_cluster"]) == (1, 0, 0)
    counts = cluster.cluster([doc(f"r{number:02}") for number in range(50)], tmp_path / "clusters.sqlite", cutoff=51)
    assert (counts["dropped_groups"], counts["in_cluster"]) == (0, 50)


def test_a_document_gets_the_fields_of_its_cluster(schema, tmp_path):
    plain = DocBuilder(schema, ATTRIBUTION).build(OCCURRENCES[0], VERBATIMS[0])
    assert plain["isInCluster"] is False
    twin = {**plain, "id": "another"}
    out = tmp_path / "clusters.sqlite"
    cluster.cluster([plain, twin], out)
    made = DocBuilder(schema, ATTRIBUTION, clusters=Clusters(out))
    found = made.build(OCCURRENCES[0], VERBATIMS[0])
    assert (found["isInCluster"], found["duplicateStatus"], found["duplicateType"]) == (True, "ASSOCIATED", ["SAME_DATASET"])
    assert found["isDuplicateOf"] == "another" and made.report.in_cluster == 1
    assert made.build(OCCURRENCES[2], VERBATIMS[2])["isInCluster"] is False


def test_the_command_reads_the_files_convert_writes(tmp_path, capsys, export_dir):
    first, second = tmp_path / "dr1.jsonl", tmp_path / "dr2.jsonl.gz"
    first.write_text(json.dumps(doc("a")) + "\n\n" + json.dumps(doc("c", speciesID="7")) + "\n")
    with gzip.open(second, "wt", encoding="utf-8") as lines:
        lines.write(json.dumps(doc("b", dataResourceUid="dr2")) + "\n")
    out = tmp_path / "clusters.sqlite"
    assert main(["cluster", str(first), str(second), "--out", str(out)]) == 0
    assert "2 of 3 records are in a cluster" in capsys.readouterr().err
    assert Clusters(out).fields("b")["isDuplicateOf"] == "a"
    assert main(["convert", str(export_dir), "--data-resource", "dr1", "--clusters", str(tmp_path / "none.sqlite"), "--out", str(tmp_path / "x")]) == 1
    assert "no such file of clusters" in capsys.readouterr().err
