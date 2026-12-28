import json

import pytest

from gbif2biocache import attribution


def test_load_a_map(tmp_path):
    path = tmp_path / "map.json"
    path.write_text(json.dumps({"k1": {"dataResourceUid": "dr1", "dataResourceName": "One"}}))
    assert attribution.load(path)["k1"]["dataResourceName"] == "One"


def test_not_json(tmp_path):
    path = tmp_path / "map.json"
    path.write_text("dr1")
    with pytest.raises(attribution.BadAttribution, match="is not JSON"):
        attribution.load(path)


@pytest.mark.parametrize(
    "data, message",
    [
        ([], "must be an object"),
        ({"k1": "dr1"}, "must be an object"),
        ({"k1": {}}, "needs a dataResourceUid"),
        ({"k1": {"dataResourceUid": "603"}}, "needs a dataResourceUid like dr123"),
        ({"k1": {"dataResourceUid": "dr1", "dataResourceUID": "dr1"}}, "unknown keys"),
    ],
)
def test_a_wrong_map_says_what_is_wrong(data, message):
    with pytest.raises(attribution.BadAttribution, match=message):
        attribution.validate(data)


def test_single():
    assert attribution.single("dr9", "k", "Name") == {"k": {"dataResourceUid": "dr9", "dataResourceName": "Name"}}
    assert attribution.single("dr9", "k") == {"k": {"dataResourceUid": "dr9"}}
    with pytest.raises(attribution.BadAttribution):
        attribution.single("nine", "k")
