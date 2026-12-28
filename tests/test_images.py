"""Images: the image-service's list, the join by address and the fields of a record."""

import gzip

import pytest
from conftest import ATTRIBUTION, OCCURRENCES

from gbif2biocache import images, nested
from gbif2biocache.images import Images, ImagesError, hash_set_order, java_hash, parse_export
from gbif2biocache.mapping import DocBuilder

HEADER = '"imageID","identifier","audience","contributor","created","creator","description","format","license","publisher","references","rightsHolder","source","title","type"'
SERVICE = "https://images.example.org"


def line(image_id, address, creator="", media_format="image/jpeg", licence=""):
    return f'"{image_id}","{address}","","","","{creator}","","{media_format}","{licence}","","","","","",""'


def export(*lines, zipped=True):
    body = "\n".join((HEADER, *lines)).encode()
    return gzip.compress(body) if zipped else body


def service(*lines, calls=None):
    def http(url):
        if calls is not None:
            calls.append(url)
        return export(*lines)

    return Images(SERVICE, http=http)


def test_java_gives_its_sets_back_in_the_order_of_their_buckets():
    assert (java_hash("Image"), java_hash("Sound"), java_hash("Video")) == (70760763, 80074991, 82650203)
    assert hash_set_order(["Image", "Sound", "Video", "Image"]) == ["Video", "Sound", "Image"]
    assert hash_set_order([]) == []


def test_the_list_of_the_image_service_is_read_as_la_pipelines_reads_it():
    held = parse_export(export(
        line("id-1", "https://a.example/1.jpg", "Amaru Quispe", "image/jpeg", "CC-BY"),
        line("id-2", "https://a.example/1.jpg"),  # the same address again: the first is kept
        '"id-3","https://a.example/short.jpg"',  # fewer than nine values
        '"id-4","an "unbalanced quote',  # not CSV
        line("id-5", "https://a.example/a, b.png", media_format="image/png"),
    ))  # fmt: skip
    assert held["https://a.example/1.jpg"] == {"identifier": "id-1", "creator": "Amaru Quispe", "format": "image/jpeg", "license": "CC-BY"}
    assert held["https://a.example/a, b.png"]["identifier"] == "id-5"
    assert "https://a.example/short.jpg" not in held and len(held) == 3  # the header is a line too
    assert parse_export(export(zipped=False)) == parse_export(export())


def test_a_list_that_is_not_the_one_expected_stops_the_conversion():
    with pytest.raises(ImagesError, match="no column identifier, creator, format, license"):
        parse_export(b'"imageID","url"\n')  # ws/exportDatasetMapping: another list
    with pytest.raises(ImagesError, match="empty"):
        parse_export(b"")

    def refuses(url):
        raise OSError("connection refused")

    with pytest.raises(ImagesError, match="did not give its list for dr1"):
        Images(SERVICE, http=refuses).fields("dr1", [{"identifier": "https://a.example/1.jpg"}])


def test_a_record_gets_the_ids_of_its_media_by_their_kind():
    calls = []
    held = service(
        line("img-1", "https://a.example/1.jpg", licence="CC-BY"),
        line("snd-1", "https://a.example/1.mp3", media_format="audio/mpeg", licence="CC0"),
        line("vid-1", "https://a.example/1.mp4", media_format="video/mp4", licence="CC-BY"),
        line("doc-1", "https://a.example/1.pdf", media_format="application/pdf"),
        calls=calls,
    )
    media = [{"identifier": f"https://a.example/1.{ext}"} for ext in ("mp3", "jpg", "mp4", "pdf", "gif")] + [{"identifier": None}]
    assert held.fields("dr1", media) == {
        "soundIDs": ["snd-1"], "imageIDs": ["img-1"], "videoIDs": ["vid-1"],
        "imageID": "snd-1",  # the first medium, whatever it is: as in la-pipelines
        "multimedia": ["Video", "Sound", "Image"],
        "multimediaLicense": hash_set_order(["CC0", "CC-BY"]),
    }  # fmt: skip
    assert held.fields("dr1", None) == {} and held.fields("dr1", [{"identifier": "https://a.example/9.jpg"}]) == {}
    assert calls == [f"{SERVICE}/ws/exportDataset/dr1"]  # asked once per data resource


def test_a_sound_alone_gives_no_image_id():
    held = service(line("snd-1", "https://a.example/1.mp3", media_format="audio/mpeg"))
    assert held.fields("dr1", [{"identifier": "https://a.example/1.mp3"}]) == {"soundIDs": ["snd-1"], "multimedia": ["Sound"]}


def test_an_address_shared_by_two_records_gives_its_image_to_the_first():
    held = service(line("img-1", "https://a.example/1.jpg"))
    media = [{"identifier": "https://a.example/1.jpg"}]
    assert held.fields("dr1", media + media)["imageIDs"] == ["img-1"]
    assert held.fields("dr1", media) == {}


def test_an_address_of_the_image_service_is_its_own_id():
    held = service()
    media = [{"identifier": f"{SERVICE}/image/proxyImageThumbnailLarge?imageId=abc-123", "format": "image/jpeg", "license": "CC-BY-NC"}]
    for _ in range(2):  # not "taken": every record with that address gets it
        assert held.fields("dr1", media) == {"imageIDs": ["abc-123"], "imageID": "abc-123", "multimedia": ["Image"], "multimediaLicense": ["CC-BY-NC"]}
    assert Images(SERVICE, http=lambda url: export(), recognised=["https://old.example"]).fields("dr1", media) == {}


def test_the_media_of_a_row_reach_the_document(schema):
    row = {"basic": {}, "multimedia": {"multimediaItems": [{"identifier": "https://a.example/1.jpg", "format": "image/jpeg"}]}}
    occ, _ = nested.flatten(row, "k")
    assert occ["multimediaItems"] == [{"identifier": "https://a.example/1.jpg", "format": "image/jpeg"}]

    occ = {**OCCURRENCES[0], "multimediaItems": occ["multimediaItems"]}
    builder = DocBuilder(schema, ATTRIBUTION, images=service(line("img-1", "https://a.example/1.jpg", licence="CC-BY")))
    doc = builder.build(dict(occ), None)
    assert (doc["imageID"], doc["imageIDs"], doc["multimedia"], doc["multimediaLicense"]) == ("img-1", ["img-1"], ["Image"], ["CC-BY"])
    assert builder.report.with_media == 1
    plain = DocBuilder(schema, ATTRIBUTION).build(dict(occ), None)
    assert "imageID" not in plain and "multimediaItems" not in plain and "multimedia" not in plain
    assert images.MIN_COLUMNS == 9


def test_two_addresses_of_one_image_give_its_id_twice(schema):
    held = service(line("img-1", "https://a.example/1.jpg"), line("img-2", "https://a.example/2.jpg"), line("img-2", "https://a.example/copy-of-2.jpg"))
    media = [{"identifier": f"https://a.example/{name}.jpg", "format": "image/jpeg"} for name in ("1", "2", "copy-of-2")]
    doc = DocBuilder(schema, ATTRIBUTION, images=held).build({**OCCURRENCES[0], "multimediaItems": media}, None)
    assert doc["imageIDs"] == ["img-1", "img-2", "img-2"]  # as the node's index has them


def test_the_other_layout_has_no_media(tmp_path, capsys, export_dir):
    from gbif2biocache.cli import main

    assert main(["convert", str(export_dir), "--data-resource", "dr1", "--images", SERVICE, "--out", str(tmp_path / "x")]) == 1
    assert "--images needs an export in the pipelines layout" in capsys.readouterr().err
