"""Writing documents to a Solr collection, the way la-pipelines' last step does: the
documents of a data resource replace the ones the index had, and nothing shows until the
commit."""

from __future__ import annotations

import json
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Iterable

TIMEOUT = 120
COMMIT_TIMEOUT = 1800  # a commit of a big collection, with others loading it, takes minutes
LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})


class SolrError(RuntimeError):
    pass


def is_local(url: str) -> bool:
    return (urllib.parse.urlparse(url).hostname or "") in LOCAL_HOSTS


class Solr:
    def __init__(self, collection_url: str):
        """`collection_url` is the collection's address, e.g. http://localhost:8983/solr/biocache"""
        self.url = collection_url.rstrip("/")

    def _request(self, path: str, body=None, timeout: int = TIMEOUT) -> dict:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
        request = urllib.request.Request(
            f"{self.url}{path}", data=data, headers={"Content-Type": "application/json"}
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as error:
            detail = error.read().decode("utf-8", "replace")
            try:
                detail = json.loads(detail)["error"]["msg"]
            except (ValueError, KeyError, TypeError):
                detail = detail[:500]
            raise SolrError(f"Solr answered {error.code} to {path.split('?')[0]}: {detail}") from error
        except urllib.error.URLError as error:
            raise SolrError(f"cannot reach Solr at {self.url}: {error.reason}") from error
        except TimeoutError as error:  # while it answered: the request may still be done there
            raise SolrError(f"Solr at {self.url} did not answer {path.split('?')[0]} in {timeout} s") from error

    def add(self, docs: list[dict]) -> None:
        if docs:
            self._request("/update?wt=json", docs)

    def delete_data_resource(self, uid: str) -> None:
        self._request("/update?wt=json", {"delete": {"query": f'dataResourceUid:"{uid}"'}})

    def delete_dataset(self, uid: str, field: str, dataset_key: str) -> None:
        """The documents of one GBIF dataset inside a data resource."""
        query = f'dataResourceUid:"{uid}" AND {field}:"{dataset_key}"'
        self._request("/update?wt=json", {"delete": {"query": query}})

    def rollback(self) -> None:
        """Drop the changes sent since the last commit. Not available in SolrCloud."""
        self._request("/update?wt=json", {"rollback": {}})

    def commit(self) -> None:
        self._request("/update?wt=json&commit=true", [], timeout=COMMIT_TIMEOUT)

    def count(self, query: str = "*:*") -> int:
        params = urllib.parse.urlencode({"q": query, "rows": 0, "wt": "json"})
        return self._request(f"/select?{params}")["response"]["numFound"]

    def select(self, query: str, **params) -> dict:
        encoded = urllib.parse.urlencode({"q": query, "wt": "json", **params}, doseq=True)
        return self._request(f"/select?{encoded}")


class WouldRemoveOthers(SolrError):
    pass


class WouldDuplicate(SolrError):
    pass


def _add(solr: Solr, docs: Iterable[dict], batch: int) -> int:
    sent = 0
    pending: list[dict] = []
    for doc in docs:
        pending.append(doc)
        if len(pending) >= batch:
            solr.add(pending)
            sent += len(pending)
            pending = []
    solr.add(pending)
    return sent + len(pending)


def load(
    solr: Solr,
    docs: Iterable[dict],
    data_resources: Iterable[str],
    batch: int = 500,
    datasets: Iterable[tuple[str, str]] | None = None,
    replace: str = "resource",
    dataset_field: str = "dynamicProperties_gbifDatasetKey",
    commit: bool = True,
) -> int:
    """Replace the documents of `data_resources` with `docs`. Returns how many were sent.

    `datasets` are the pairs (data resource uid, GBIF dataset key) being loaded. With
    `replace="dataset"` only the documents of those datasets are replaced and the rest of
    each data resource stays: for a data resource that many datasets share.
    With `replace="resource"` the whole data resource is replaced, and the load is refused
    when the resource holds documents of other datasets, which it would remove.

    With `replace="none"` nothing is removed: the documents are added, and one with the id of
    a document already there takes its place. For a data resource sent in several files.

    Without `commit` the documents are left to the collection's own automatic commit, or to
    the commit of a later call: when many files are sent at once, a commit each makes every
    one of them wait for a new searcher of the whole collection.

    Both checks go by the dataset key this tool writes in every document. Documents another
    tool loaded (la-pipelines) have no such key and other ids: replacing by dataset would
    leave them beside the new ones, so it is refused; replacing the resource removes them.

    Every document is built first, into a temporary file, and only then is Solr touched: a
    conversion that fails half way (a bad file, the names service down) leaves the index as
    it was. Then the old documents are deleted and the new ones added before the one commit
    at the end, so a search never sees the resource half loaded. If Solr refuses something
    in between, the pending changes are rolled back; SolrCloud has no rollback, so there the
    error says the collection has uncommitted changes.
    """
    uids = sorted(set(data_resources))
    pairs = sorted(set(datasets or ()))
    if replace == "dataset" and not pairs:
        raise SolrError("replacing by dataset needs the dataset key of each data resource")
    if replace == "none":
        # Nothing is removed, so there is nothing to protect by building every document
        # first: what a failure leaves half sent, the next try writes again by its id.
        sent = _add(solr, docs, batch)
        if commit:
            solr.commit()
        return sent
    with tempfile.TemporaryFile("w+", encoding="utf-8") as spool:
        for doc in docs:
            spool.write(json.dumps(doc, ensure_ascii=False) + "\n")
        spool.seek(0)
        if replace == "dataset":  # both checks are asked before anything is changed
            for uid in sorted({owner for owner, _ in pairs}):
                unkeyed = solr.count(f'dataResourceUid:"{uid}" AND NOT {dataset_field}:*')
                if unkeyed:
                    raise WouldDuplicate(
                        f"{uid} holds {unkeyed} documents without a GBIF dataset key (another tool "
                        "loaded them): they cannot be replaced one dataset at a time, and these "
                        "records would be there twice. Use --replace resource to replace them all"
                    )
        else:
            for uid in uids:
                mine = " OR ".join(f'"{key}"' for owner, key in pairs if owner == uid)
                query = f'dataResourceUid:"{uid}" AND {dataset_field}:*'
                others = solr.count(f"{query} AND NOT {dataset_field}:({mine})" if mine else query) if pairs else 0
                if others:
                    raise WouldRemoveOthers(
                        f"{uid} holds {others} documents of other GBIF datasets, and replacing the "
                        "whole data resource would remove them: use --replace dataset"
                    )
        try:
            if replace == "dataset":
                for uid, dataset_key in pairs:
                    solr.delete_dataset(uid, dataset_field, dataset_key)
            else:
                for uid in uids:
                    solr.delete_data_resource(uid)
            sent = _add(solr, (json.loads(line) for line in spool), batch)
            if commit:
                solr.commit()
        except SolrError as error:
            try:
                solr.rollback()
            except SolrError:
                raise SolrError(
                    f"{error}. The rollback failed too: the collection has uncommitted changes, "
                    "and the next commit by anyone will publish them. Load the resource again."
                ) from error
            raise
    return sent
