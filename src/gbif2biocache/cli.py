"""Command line: fetch an export, see how its columns map, convert it, load it into Solr."""

from __future__ import annotations

import argparse
import gzip
import json
import sys
import urllib.error
from collections import Counter
from pathlib import Path

from . import attribution as attribution_module
from . import cluster as cluster_module
from . import compare as compare_module
from . import geocode as geocode_module
from . import ids as ids_module
from . import images as images_module
from . import lists as lists_module
from . import sampling as sampling_module
from . import sensitive as sensitive_module
from . import fetch as fetch_module
from . import parity as parity_module
from . import nested, reader
from .convert import classify_occurrence, classify_verbatim, convert
from .mapping import DATASET_KEY_FIELD, Options, UnsupportedGeneralisation, with_cluster
from .schema import SolrSchema
from .collectory import Collectory, CollectoryError
from .solr import Solr, SolrError, is_local, load
from .taxonomy import Answers, NameMatcher


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="gbif2biocache",
        description="Convert GBIF interpreted Parquet exports into a Living Atlas biocache Solr index.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    fetch = sub.add_parser("fetch", help="download the latest export of a dataset from a public bucket")
    fetch.add_argument("--bucket", required=True, help="HTTPS address of the bucket")
    fetch.add_argument("--dataset", required=True, help="GBIF dataset key")
    fetch.add_argument("--out", required=True, help="folder to download into")
    fetch.add_argument(
        "--country", action="append", metavar="CC",
        help="download only this country's slice of a global dataset, when it has one (repeatable)",
    )  # fmt: skip

    columns = sub.add_parser("columns", help="show what happens to each column of an export")
    columns.add_argument("export_dir")
    columns.add_argument("--schema", help="Solr schema file (default: the pinned biocache schema)")
    columns.add_argument("--checklist", default="gbif")
    columns.add_argument("--kind", help="only columns of this kind, e.g. unused")

    def conversion_options(command: argparse.ArgumentParser) -> None:
        command.add_argument("export_dir", help="folder with occurrence/ and verbatim/")
        source = command.add_mutually_exclusive_group(required=True)
        source.add_argument("--attribution", help="JSON map of GBIF dataset key to data resource")
        source.add_argument("--data-resource", help="uid (dr123) for every dataset of the export")
        command.add_argument("--data-resource-name")
        command.add_argument("--schema", help="Solr schema file (default: the pinned biocache schema)")
        command.add_argument("--checklist", default="gbif", help="prefix of the checklist columns (default: gbif)")
        command.add_argument("--id", choices=("uuid", "gbifid"), default="uuid", dest="id_mode")
        command.add_argument("--namematching", help="address of the portal's ala-namematching-service")
        command.add_argument(
            "--match-by", choices=("id", "name", "verbatim"), default="id",
            help="how a taxon is looked up: by GBIF's key (default), by GBIF's name, or as "
            "la-pipelines does, by the names the record was published with",
        )  # fmt: skip
        command.add_argument(
            "--names-cache", metavar="FILE",
            help="keep the names service's answers in this file and reuse them in later runs, so a second run "
            "does not ask again. Delete the file when the portal changes its names index",
        )  # fmt: skip
        command.add_argument(
            "--time-zone", metavar="ZONE",
            help="zone a date without one is read in, e.g. Europe/Madrid: the zone of the machine "
            "la-pipelines runs on (default: UTC)",
        )  # fmt: skip
        command.add_argument(
            "--no-outlier-layers", action="store_true",
            help="the portal has no expert distributions and runs no jackknife: write what la-pipelines' "
            "outlier steps write for every record then (outlierLayerCount 0, distanceFromExpertDistribution -1)",
        )  # fmt: skip
        command.add_argument(
            "--concept-names", choices=("capital", "gbif"), default="capital",
            help="capital: establishmentMeans, degreeOfEstablishment and pathway with a capital first letter (Native), "
            "as the vocabulary files of 2022 name them and a node that kept those files indexes them (default). "
            "gbif: as GBIF names them now (native)",
        )  # fmt: skip
        command.add_argument(
            "--sex", choices=("la-pipelines", "gbif"), default="la-pipelines",
            help="la-pipelines: the published sex read as la-pipelines 2 reads it (MALE, FEMALE, HERMAPHRODITE; default). "
            "gbif: GBIF's reading, with its vocabulary (INDETERMINATE and MIXED too, and no ♂)",
        )  # fmt: skip
        command.add_argument(
            "--type-status", choices=("la-pipelines", "gbif"), default="la-pipelines",
            help="la-pipelines: the published typeStatus read as la-pipelines 2 reads it (default). gbif: GBIF's reading",
        )  # fmt: skip
        command.add_argument(
            "--continent", choices=("la-pipelines", "gbif"), default="la-pipelines",
            help="la-pipelines: no continent for a record with coordinates, as in an index it built (default). "
            "gbif: the continent GBIF gives every record, with GBIF's issues for it",
        )  # fmt: skip
        command.add_argument(
            "--collectory", metavar="URL",
            help="web services of the portal's collectory, e.g. https://collections.example.org/ws: "
            "gives each record its collection and institution, and with --data-resource the "
            "data resource's name, provider and licence",
        )  # fmt: skip
        command.add_argument("--limit", type=int, help="convert only this many records")
        command.add_argument(
            "--country", action="append", metavar="CC",
            help="keep the records of this country only (ISO code, repeatable): its slice of a "
            "global dataset when the export has one, a filter on the whole dataset when not",
        )  # fmt: skip
        command.add_argument(
            "--geocode", metavar="FILE",
            help="the portal's own layers (country, province, biome), as a JSON file: see geocode.py. "
            "With it the country checks, stateProvince and biome are la-pipelines', not GBIF's",
        )  # fmt: skip
        command.add_argument(
            "--sampling", metavar="URL",
            help="the portal's spatial service, e.g. https://spatial.example.org/ws: adds the value of each of "
            "its layers at the record's point (cl*, el*). It makes that service work, as la-pipelines' sampling does",
        )  # fmt: skip
        command.add_argument(
            "--lists", metavar="URL",
            help="the portal's lists tool, e.g. https://lists.example.org: adds the authoritative lists each "
            "record's taxon is in (speciesListUid) and its conservation or invasive status there",
        )  # fmt: skip
        command.add_argument(
            "--sensitive", metavar="URL",
            help="the portal's sensitive data service, e.g. https://sensitive.example.org: the records of "
            "sensitive species get their coordinates generalised and their locality cleared, as la-pipelines does",
        )  # fmt: skip
        command.add_argument(
            "--sensitive-cache", metavar="FILE",
            help="keep the sensitive data service's answers in this file and reuse them in later runs. Delete "
            "the file when the portal's sensitive lists change: an old answer can leave a species unprotected",
        )  # fmt: skip
        command.add_argument(
            "--images", metavar="URL",
            help="the portal's image-service, e.g. https://images.example.org: a record whose media that service "
            "already holds gets imageID, imageIDs and multimedia, as la-pipelines' image sync does. It only reads: "
            "no file is sent to the service",
        )  # fmt: skip
        command.add_argument(
            "--clusters", metavar="FILE",
            help="the duplicates `gbif2biocache cluster` found among the documents of every data resource: a "
            "record in a cluster gets isInCluster and the duplicate… fields. Without it isInCluster is false",
        )  # fmt: skip
        command.add_argument(
            "--ids", metavar="FILE",
            help="ids the records already have in the portal, as `gbif2biocache ids` writes them: "
            "a record found there keeps its id",
        )  # fmt: skip
        command.add_argument(
            "--ids-key", choices=("terms", "gbifid"), default="terms",
            help="what names a record in --ids: the data resource's unique terms (default: "
            "occurrenceID, or what the collectory says), or the gbifID",
        )  # fmt: skip
        command.add_argument("--report", help="write the report to this file as JSON")

    convert_cmd = sub.add_parser("convert", help="write the Solr documents of an export to a file")
    conversion_options(convert_cmd)
    convert_cmd.add_argument("--out", required=True, help="JSON lines file; .gz to compress")

    load_cmd = sub.add_parser("load", help="replace the data resource's documents in a Solr collection")
    conversion_options(load_cmd)
    load_cmd.add_argument(
        "--replace", choices=("resource", "dataset"), default="resource",
        help="what the load replaces: the whole data resource (default), or only this GBIF "
        "dataset inside it, for a data resource that many datasets share",
    )
    load_cmd.add_argument("--solr", required=True, help="collection address, e.g. http://localhost:8983/solr/biocache")
    load_cmd.add_argument(
        "--allow-remote", action="store_true", help="required to write to a Solr that is not on this machine"
    )
    load_cmd.add_argument(
        "--without-sensitive", action="store_true",
        help="required to write to a Solr that is not on this machine without --sensitive: for a portal "
        "that protects no species. Otherwise the exact places of its sensitive species would be indexed",
    )

    cluster_cmd = sub.add_parser(
        "cluster", help="find the duplicates among converted documents, as la-pipelines' clustering does"
    )
    cluster_cmd.add_argument("docs", nargs="+", help="files `convert --out` wrote: the documents of every data resource of the index")
    cluster_cmd.add_argument("--out", required=True, help="file of clusters to write, for --clusters")
    cluster_cmd.add_argument(
        "--cutoff", type=int, default=cluster_module.CUTOFF,
        help="records that share a key are not compared when they are this many or more (la-pipelines' candidatesCutoff: 50)",
    )  # fmt: skip
    cluster_cmd.add_argument("--work-dir", help="folder for the temporary files (default: the system's)")
    cluster_cmd.add_argument("--memory", type=float, metavar="GB", help="the most memory its database may take (default: 80 %% of the machine's)")

    send_cmd = sub.add_parser("send", help="load documents `convert --out` wrote into a Solr collection")
    send_cmd.add_argument("docs", nargs="+", help="files of documents")
    send_cmd.add_argument("--clusters", metavar="FILE", help="the duplicates `gbif2biocache cluster` found, to write into the documents")
    send_cmd.add_argument(
        "--replace", choices=("resource", "dataset", "none"), default="resource",
        help="as in load; none removes nothing, for a data resource sent in several files, one call each",
    )
    send_cmd.add_argument(
        "--no-commit", action="store_true",
        help="leave the commit to the collection's automatic one or to a later call: for many files sent at once",
    )
    send_cmd.add_argument("--solr", required=True, help="collection address, e.g. http://localhost:8983/solr/biocache")
    send_cmd.add_argument(
        "--allow-remote", action="store_true",
        help="required to write to a Solr that is not on this machine. The documents go as they were converted: "
        "if that was without --sensitive, the exact places of sensitive species go too",
    )  # fmt: skip

    attribution_cmd = sub.add_parser(
        "attribution", help="write the attribution map of every data resource the collectory has a GBIF key for"
    )
    attribution_cmd.add_argument("--collectory", required=True, metavar="URL", help="its web services, e.g. https://collections.example.org/ws")
    attribution_cmd.add_argument("--out", required=True, help="JSON file to write")

    parity_cmd = sub.add_parser(
        "parity", help="compare the documents with the same records in a running biocache-service"
    )
    conversion_options(parity_cmd)
    parity_cmd.add_argument("--ws", required=True, help="address of the biocache-service to compare with")
    parity_cmd.add_argument("--fq", help="filter for the other side, e.g. dataResourceUid:dr603")
    parity_cmd.add_argument(
        "--key", choices=("gbifid", "occurrenceid"), default="gbifid",
        help="what the other side's occurrenceID holds: the gbifID (default) or the occurrenceID",
    )  # fmt: skip
    parity_cmd.add_argument("--sample", type=int, default=200, help="records to compare (default: 200)")
    parity_cmd.add_argument(
        "--their-time-zone", help="zone the other side's la-pipelines ran in, e.g. Europe/Madrid, to compare dates"
    )
    parity_cmd.add_argument("--out", help="write the comparison to this file as JSON")

    ids_cmd = sub.add_parser("ids", help="read the ids the records of a data resource have in a running index")
    ids_cmd.add_argument("--ws", required=True, help="biocache-service on that index")
    ids_cmd.add_argument("--data-resource", required=True, help="uid, e.g. dr320")
    ids_cmd.add_argument(
        "--term", action="append", metavar="TERM",
        help="term of the data resource's unique key, in order (repeatable; default: occurrenceID)",
    )  # fmt: skip
    ids_cmd.add_argument("--strip", action="store_true", help="the collectory says to strip spaces from the key")
    ids_cmd.add_argument("--out", required=True, help="file to write: a key and its id per line")

    compare_cmd = sub.add_parser(
        "compare", help="compare every stored field of the same records in two running biocache-services"
    )
    compare_cmd.add_argument("--ours", required=True, help="biocache-service on the index to check")
    compare_cmd.add_argument("--theirs", required=True, help="biocache-service on the index to compare with")
    compare_cmd.add_argument("--fq", required=True, help="the records to compare, e.g. dataResourceUid:dr603")
    compare_cmd.add_argument("--key", default="occurrenceID", help="field that names a record on both sides")
    compare_cmd.add_argument("--sample", type=int, default=300, help="records to compare (default: 300)")
    compare_cmd.add_argument("--out", help="write the comparison, with an example per difference, as JSON")
    return parser


def _attribution(args, export_dir: str, collectory=None) -> dict[str, dict]:
    if args.attribution:
        return attribution_module.load(args.attribution)
    if nested.is_nested(export_dir):
        keys = {nested.dataset_key(export_dir)}
    else:
        occurrence, _ = reader.tables(export_dir)
        keys = {occ.get("datasetKey") for occ, _ in reader.read_records(occurrence, limit=1)}
    keys.discard(None)
    if len(keys) != 1:
        raise attribution_module.BadAttribution("--data-resource needs an export with a datasetKey")
    key = keys.pop()
    if collectory is not None:
        found = collectory.data_resource(args.data_resource)
        if args.data_resource_name:
            found["dataResourceName"] = args.data_resource_name
        return attribution_module.validate({key: found})
    return attribution_module.single(args.data_resource, key, args.data_resource_name)


def _conversion(args):
    schema = SolrSchema.load(args.schema)
    matcher = None
    if args.namematching:
        answers = Answers(args.names_cache) if args.names_cache else None
        matcher = NameMatcher(args.namematching, by=args.match_by, answers=answers)
    collectory = Collectory(args.collectory) if args.collectory else None
    attempt, success = fetch_module.export_version(args.export_dir)
    options = Options(
        checklist=args.checklist, id_mode=args.id_mode, time_zone=args.time_zone,
        ids=ids_module.load(args.ids) if args.ids else None, ids_key=args.ids_key,
        no_outlier_layers=args.no_outlier_layers,
        continent=args.continent,
        sex=args.sex, type_status=args.type_status, concept_names=args.concept_names,
        attempt=attempt, success_at=success,
    )  # fmt: skip
    source = _attribution(args, args.export_dir, collectory)
    geocoder = geocode_module.Geocoder.from_file(args.geocode) if args.geocode else None
    species_lists = None
    if args.lists:
        named = geocoder is not None and geocoder.state_names is not None
        species_lists = lists_module.SpeciesLists(args.lists, state_name=geocoder.formal_state if named else None)
    sensitive = None
    if args.sensitive:
        kept = Answers(args.sensitive_cache) if args.sensitive_cache else None
        sensitive = sensitive_module.SensitiveData(args.sensitive, answers=kept)
        sensitive.rules()  # a service that does not answer stops here, before anything is read
    clusters = cluster_module.Clusters(args.clusters) if args.clusters else None
    images = images_module.Images(args.images) if args.images else None
    docs, report = convert(
        args.export_dir, source, schema, options, matcher, args.limit, args.country, collectory, geocoder,
        sampling_module.Sampler(args.sampling) if args.sampling else None, species_lists, sensitive, clusters, images,
    )
    return docs, report, source


def _finish(args, report) -> None:
    summary = report.as_dict()
    if args.report:
        Path(args.report).write_text(json.dumps(summary, indent=2, ensure_ascii=False) + "\n")
    print(f"{report.docs} documents, {len(report.fields)} distinct fields", file=sys.stderr)
    for reason, count in report.skipped.items():
        print(f"left out {count} records: {reason}", file=sys.stderr)
    if report.unmatched_taxa:
        print(f"{report.unmatched_taxa} records without a matched taxon", file=sys.stderr)
    if report.unsampled_points:
        print(f"{report.unsampled_points} points got no answer from the spatial service: their records have no layers", file=sys.stderr)
    if report.with_media:
        print(f"{report.with_media} records have media in the image-service", file=sys.stderr)
    if report.in_cluster:
        print(f"{report.in_cluster} records are in a cluster of duplicates", file=sys.stderr)
    for kind, count in report.sensitive.items():
        print(f"{count} records of sensitive species: {kind}", file=sys.stderr)
    if report.repeated_ids:
        print(
            f"{report.repeated_ids} records have the unique key of another record of the export: "
            "they share its id, and only one of them stays in the index",
            file=sys.stderr,
        )  # fmt: skip
    if report.new_ids:
        print(f"{report.new_ids} records were not in the ids given and got a new id", file=sys.stderr)
    if report.unmapped_collections:
        records = sum(report.unmapped_collections.values())
        pairs = ", ".join(f"{inst or ''} / {coll}" for (inst, coll), _ in report.unmapped_collections.most_common(5))
        print(f"{records} records with codes the collectory maps to no collection: {pairs}", file=sys.stderr)
    if report.dropped:
        names = ", ".join(sorted(report.dropped)[:10])
        print(f"values with no field in the schema, dropped: {names}", file=sys.stderr)


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        if args.command == "fetch":
            print(fetch_module.fetch(args.bucket, args.dataset, args.out, countries=args.country))
        elif args.command == "columns":
            _columns(args)
        elif args.command == "convert":
            docs, report, _ = _conversion(args)
            opener = gzip.open if args.out.endswith(".gz") else open
            with opener(args.out, "wt", encoding="utf-8") as out:
                for doc in docs:
                    out.write(json.dumps(doc, ensure_ascii=False) + "\n")
            _finish(args, report)
        elif args.command == "load":
            if not is_local(args.solr) and not args.allow_remote:
                print(
                    f"{args.solr} is not on this machine. Loading replaces the data resource's "
                    "documents there; pass --allow-remote to do it.",
                    file=sys.stderr,
                )
                return 2
            if not is_local(args.solr) and not args.sensitive and not args.without_sensitive:
                print(
                    f"{args.solr} is not on this machine, and without --sensitive the records of sensitive "
                    "species would be indexed there with their exact coordinates. Pass --sensitive with the "
                    "address of the portal's sensitive data service, or --without-sensitive if it protects none.",
                    file=sys.stderr,
                )
                return 2
            docs, report, source = _conversion(args)
            uids = {entry["dataResourceUid"] for entry in source.values()}
            pairs = {(entry["dataResourceUid"], key) for key, entry in source.items()}
            sent = load(Solr(args.solr), docs, uids, datasets=pairs, replace=args.replace)
            _finish(args, report)
            print(f"sent {sent} documents to {args.solr}", file=sys.stderr)
        elif args.command == "cluster":
            counts = cluster_module.cluster(cluster_module.read_docs(args.docs), args.out, args.cutoff, args.work_dir, args.memory)
            print(
                f"{counts['in_cluster']} of {counts['records']} records are in a cluster ({counts['relations']} relations found "
                f"in {counts['groups']} groups of candidates); written to {args.out}",
                file=sys.stderr,
            )  # fmt: skip
            if counts["dropped_groups"]:
                print(f"{counts['dropped_groups']} groups of {args.cutoff} candidates or more were not compared", file=sys.stderr)
        elif args.command == "send":
            if not is_local(args.solr) and not args.allow_remote:
                print(f"{args.solr} is not on this machine. Loading replaces documents there; pass --allow-remote to do it.", file=sys.stderr)
                return 2
            clusters = cluster_module.Clusters(args.clusters) if args.clusters else None
            # What the load replaces: not asked of the files when it replaces nothing.
            pairs = set() if args.replace == "none" else {(doc["dataResourceUid"], doc.get(DATASET_KEY_FIELD)) for doc in cluster_module.read_docs(args.docs)}
            clustered = 0

            def documents():
                nonlocal clustered
                for doc in cluster_module.read_docs(args.docs):
                    if clusters is not None:
                        doc["isInCluster"] = False
                        for name in cluster_module.FIELDS:
                            doc.pop(name, None)
                        clustered += with_cluster(doc, clusters)
                    yield doc

            keyed = {(uid, key) for uid, key in pairs if key}
            sent = load(Solr(args.solr), documents(), {uid for uid, _ in pairs}, datasets=keyed, replace=args.replace, commit=not args.no_commit)
            print(f"sent {sent} documents to {args.solr}; {clustered} of them in a cluster of duplicates", file=sys.stderr)
        elif args.command == "attribution":
            found, left_out = Collectory(args.collectory).attribution_map()
            attribution_module.validate(found)
            Path(args.out).write_text(json.dumps(found, indent=2, ensure_ascii=False) + "\n")
            print(f"{len(found)} data resources written to {args.out}", file=sys.stderr)
            for uid, reason in left_out.items():
                print(f"left out: {uid}: {reason}", file=sys.stderr)
        elif args.command == "ids":
            search = compare_module.ws_search(args.ws)
            reading = ids_module.read(search, args.data_resource, args.term or ["occurrenceID"], args.strip)
            written = ids_module.write(args.out, reading.pairs.items())
            print(f"{written} ids of {reading.total} records written to {args.out} ({reading.requests} requests)", file=sys.stderr)
            if reading.without_key:
                print(f"{reading.without_key} records have none of the key's terms: a load cannot find them again", file=sys.stderr)
            if reading.repeated_keys:
                print(f"{reading.repeated_keys} records repeat the key of another: is the key the right one?", file=sys.stderr)
        elif args.command == "compare":
            ours, theirs = compare_module.ws_search(args.ours), compare_module.ws_search(args.theirs)
            tally = compare_module.run(ours, theirs, args.fq, args.key, args.sample)
            print("\n".join(tally.lines()))
            if args.out:
                Path(args.out).write_text(json.dumps(tally.as_dict(), indent=2, ensure_ascii=False) + "\n")
        elif args.command == "parity":
            docs, report, _ = _conversion(args)
            lookup = parity_module.ws_lookup(args.ws, args.fq)
            tally = parity_module.run(docs, lookup, args.key, args.sample, args.their_time_zone)
            print("\n".join(tally.lines()))
            _finish(args, report)  # of the records converted to find the sample
            if args.out:
                Path(args.out).write_text(json.dumps(tally.as_dict(), indent=2, ensure_ascii=False) + "\n")
    except urllib.error.URLError as error:
        print(f"error: a service did not answer: {error}", file=sys.stderr)
        return 1
    except (
        reader.NotAnExport,
        nested.NoRecordsForCountry,
        geocode_module.BadGeocodeConfig,
        sampling_module.SamplingError,
        lists_module.ListsError,
        images_module.ImagesError,
        sensitive_module.SensitiveDataError,
        UnsupportedGeneralisation,
        ids_module.IncompleteRead,
        attribution_module.BadAttribution,
        fetch_module.NoExport,
        SolrError,
        CollectoryError,
        FileNotFoundError,
    ) as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    return 0


def _columns(args) -> None:
    schema = SolrSchema.load(args.schema)
    occurrence, verbatim = reader.tables(args.export_dir)
    rows = [
        ("occurrence", name, *classify_occurrence(name, schema, args.checklist))
        for name, _ in reader.columns(occurrence)
    ]
    if verbatim:
        rows += [("verbatim", name, *classify_verbatim(name, schema)) for name, _ in reader.columns(verbatim)]
    totals = Counter((table, kind) for table, _, kind, _ in rows)
    for table, name, kind, detail in rows:
        if args.kind and kind != args.kind:
            continue
        print(f"{table}\t{name}\t{kind}\t{detail}")
    for (table, kind), count in sorted(totals.items()):
        print(f"{table}: {count} {kind}", file=sys.stderr)


if __name__ == "__main__":
    sys.exit(main())
