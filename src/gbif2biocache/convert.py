"""Converting an export folder: the records in, the Solr documents out, and a report."""

from __future__ import annotations

from collections.abc import Iterator
from itertools import islice
from pathlib import Path

from . import geocode, nested, reader
from .mapping import (
    INTERPRETED,
    OCCURRENCE_SKIP,
    TAXON_TERMS,
    VERBATIM_KEYS,
    DocBuilder,
    Options,
    Report,
    sanitize,
)
from .schema import SolrSchema

# Columns of `occurrence` that an explicit rule of the mapping reads.
RULE_COLUMNS = {
    "eventDateGte": "eventDate, when the date names its day",
    "year": "year, decade and occurrenceYear",
    "countryCode": "countryCode and country",
    "hasGeospatialIssues": "spatiallyValid",
    "decimalLatitude": "decimalLatitude, lat_long and the point-* grid fields",
    "decimalLongitude": "decimalLongitude, lat_long and the point-* grid fields",
    "issue": "assertions",
    "taxonomicIssue": "taxonomicIssues, when the checklist has no column of its own",
    "datasetKey": "the data resource, through the attribution map",
    "lastInterpreted": "lastProcessedDate",
    "lastCrawled": "firstLoadedDate, when fragmentCreated is empty",
    "fragmentCreated": "firstLoadedDate",
}


POINTS_BATCH = 25_000


def convert(
    export_dir: str | Path,
    attribution: dict[str, dict],
    schema: SolrSchema | None = None,
    options: Options | None = None,
    matcher=None,
    limit: int | None = None,
    countries: list[str] | None = None,
    collectory=None,
    geocoder=None,
    sampler=None,
    species_lists=None,
    sensitive=None,
    clusters=None,
    images=None,
) -> tuple[Iterator[dict], Report]:
    """The documents of an export, lazily, and the report they fill in as they are read.

    `countries` keeps the records of those countries only (pipelines layout). `collectory`
    gives each record the collection and institution its codes are mapped to. `geocoder`
    gives it the country, province and biome of the portal's own layers, and `sampler` the
    values of the portal's spatial layers at its point. `species_lists` says which of the
    portal's authoritative lists its taxon is in, and `sensitive` what the portal's sensitive
    data service says to hide of it. `clusters` has the duplicates found among the documents
    of an earlier conversion of the whole index (`cluster.py`). `images` says which of the
    record's media the portal's image-service holds."""
    if images is not None and not nested.is_nested(export_dir):
        raise reader.NotAnExport("--images needs an export in the pipelines layout (Occurrence/): the other has no media")
    if nested.is_nested(export_dir):
        records = nested.read_records(export_dir, limit=limit, countries=countries, media=images is not None)
    elif countries:
        raise reader.NotAnExport("--country needs an export in the pipelines layout (Occurrence/)")
    else:
        occurrence, verbatim = reader.tables(export_dir)
        records = reader.read_records(occurrence, verbatim, limit=limit)
    builder = DocBuilder(
        schema or SolrSchema.load(), attribution, options, matcher, collectory=collectory, geocoder=geocoder, sampler=sampler,
        species_lists=species_lists, sensitive=sensitive, clusters=clusters, images=images,
    )  # fmt: skip

    def batches() -> Iterator[list]:
        """With layers to ask, the records go in batches: the points of a batch are looked
        up together, which is far quicker than one lookup per record."""
        if geocoder is None and sampler is None:
            yield records
            return
        source = iter(records)
        while batch := list(islice(source, POINTS_BATCH)):
            points = [(occ.get("decimalLatitude"), occ.get("decimalLongitude")) for occ, _ in batch]
            if geocoder is not None:
                points = [geocode.published_point(*point, occ.get("issue")) for point, (occ, _) in zip(points, batch)]
                geocoder.prepare(points)
            yield batch

    def docs() -> Iterator[dict]:
        for batch in batches():
            if sampler is None:
                for occ, verb in batch:
                    doc = builder.build(occ, verb)
                    if doc is not None:
                        yield doc
                continue
            # The layers are sampled where each document ends up, which for a sensitive
            # record is its generalised point: so the documents first, then their points.
            drafts = [doc for occ, verb in batch if (doc := builder.draft(occ, verb)) is not None]
            sampler.prepare(point for doc in drafts if (point := builder.sample_point(doc)) is not None)
            builder.report.unsampled_points = getattr(sampler, "unanswered", 0)
            for doc in drafts:
                yield builder.finish(doc)

    return docs(), builder.report


def classify_occurrence(column: str, schema: SolrSchema, checklist: str = "gbif") -> tuple[str, str]:
    """What happens to a column of `occurrence`: (kind, detail).

    kind is one of: field (indexed under its own name), rule (read by an explicit rule),
    taxonomy (a column of the chosen checklist), verbatim (taken from `verbatim` instead),
    skipped (left out on purpose) or unused (the schema has no field for it).
    """
    if column.startswith(f"{checklist}_"):
        return "taxonomy", f"taxonomy of the {checklist} checklist"
    if column in OCCURRENCE_SKIP:
        return "skipped", OCCURRENCE_SKIP[column]
    if column in TAXON_TERMS:
        return "verbatim", "taxon term: the publisher's value is taken from verbatim"
    if column in RULE_COLUMNS and column not in schema.fields:
        return "rule", RULE_COLUMNS[column]
    if column in schema.fields and schema.writable(column):
        detail = column
        if column in RULE_COLUMNS:
            detail += f"; also {RULE_COLUMNS[column]}"
        return "field", detail
    return "unused", "no field in the biocache schema"


def classify_verbatim(column: str, schema: SolrSchema) -> tuple[str, str]:
    """Where a column of `verbatim` is indexed: (kind, Solr field)."""
    if column in VERBATIM_KEYS:
        return "skipped", "key of the export"
    if column == "otherTerms":
        return "rule", "each term inside it, by the same rule as a column"
    if column == "dynamicProperties":
        return "rule", "dynamicProperties, and dynamicProperties_<key> for each key of its JSON"
    name = f"raw_{column}" if column in INTERPRETED else column
    if schema.resolve(name) is None or not schema.writable(name):
        return "field", f"dynamicProperties_{sanitize(column)}"
    return "field", name
