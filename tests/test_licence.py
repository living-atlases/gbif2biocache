import pytest

from gbif2biocache.licence import name_of


@pytest.mark.parametrize(
    ("published", "name"),
    [
        ("http://creativecommons.org/licenses/by-nc/4.0/", "CC-BY-NC 4.0 (Int)"),
        ("https://creativecommons.org/licenses/by-nc/4.0/legalcode.es", "CC-BY-NC 4.0 (Int)"),
        ("http://creativecommons.org/licenses/by/4.0/legalcode", "CC-BY 4.0 (Int)"),
        ("https://creativecommons.org/licenses/by-sa/3.0/", "CC-BY-SA 3.0 (Int)"),
        ("http://creativecommons.org/publicdomain/zero/1.0/legalcode", "CC0"),
        ("CC-BY-NC", "CC-BY-NC 4.0 (Int)"),
        ("Creative Commons Attribution Non Commercial 4.0", "CC-BY-NC 4.0 (Int)"),
        ("All rights reserved", "Custom"),
    ],
)
def test_the_name_la_pipelines_gives_a_published_licence(published, name):
    assert name_of(published) == name
