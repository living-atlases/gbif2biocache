"""Calls that read are tried again after a failure that may pass."""

import io
import urllib.error

import pytest

from gbif2biocache import net


class Answers:
    def __init__(self, *answers):
        self.answers, self.waited = list(answers), []

    def __call__(self, request, timeout):
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return io.BytesIO(answer)


def http_error(code):
    return urllib.error.HTTPError("http://x", code, "", {}, None)


def test_a_failure_that_may_pass_is_tried_again():
    opener = Answers(urllib.error.URLError("Temporary failure in name resolution"), http_error(503), b"ok")
    assert net.read("http://x", 5, sleep=opener.waited.append, opener=opener) == b"ok"
    assert opener.waited == [2, 5]


def test_a_wrong_request_is_not_tried_again():
    opener = Answers(http_error(404), b"never")
    with pytest.raises(urllib.error.HTTPError):
        net.read("http://x", 5, sleep=opener.waited.append, opener=opener)
    assert opener.waited == [] and opener.answers == [b"never"]


def test_it_gives_up_after_the_last_try():
    opener = Answers(*[TimeoutError()] * 4)
    with pytest.raises(TimeoutError):
        net.read("http://x", 5, sleep=opener.waited.append, opener=opener)
    assert opener.waited == [2, 5, 15]
