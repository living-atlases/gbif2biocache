# gbif2biocache

Converts the interpreted Parquet that GBIF exports for a dataset into documents for the Solr index of a Living Atlas (`biocache`), without running la-pipelines.

GBIF has already interpreted the records: dates, coordinates, countries, and a match against its checklists. la-pipelines repeats that work from the publisher's archive. This tool starts from GBIF's result and adds only what a Living Atlas index needs on top: its field names, its record ids, the data resource of the portal's collectory and, when asked, a match against the portal's own names index.

**Status: prototype.** It writes documents that Solr accepts with the biocache schema and that biocache-service 3.8.1 searches, shows and maps. Compared with a production index built by la-pipelines, coordinates, dates and country agree in every record, and the taxonomy in 94 to 100 % of them. What is and isn't checked is in [docs/DESIGN.md](docs/DESIGN.md#what-has-been-checked).

**Before loading into a real portal:** give `--sensitive` the address of the portal's sensitive data service. Without it the records of sensitive species keep their exact coordinates. `load` refuses a Solr on another machine without it.

## What you need

- Python 3.11 or later and [uv](https://docs.astral.sh/uv/).
- An export of one dataset, in either of GBIF's two layouts: the pipelines layout of `s3://gbif-pipelines-experimental` (a folder `<datasetKey>/<attempt>/Occurrence/*.parquet`, nested structs; this is where a node's own datasets are), or the flat format 1.2.0 of `s3://gbif-pipelines-experimental-2` (`occurrence/*.parquet` and `verbatim/*.parquet`).
- The uid of the data resource in your collectory (`dr123`) that the dataset belongs to.

## Install

```bash
uv venv && uv pip install -e ".[dev]"
```

## Use

1. Download the latest export of a dataset:

   ```bash
   .venv/bin/gbif2biocache fetch --bucket https://gbif-pipelines-experimental-2.s3.eu-north-1.amazonaws.com --dataset 001db2b9-e713-43e4-ac5d-2c52ef009ef1 --out exports
   ```

   It prints the folder it downloaded into, `exports/<datasetKey>/<attempt>`.

   For a dataset of the whole world, add `--country ES` (once per country). When GBIF has split that dataset by country, only those slices are downloaded; when it has not, the whole dataset is, and the other countries are left out later, on reading.

2. See what will happen to each column, before converting anything:

   ```bash
   .venv/bin/gbif2biocache columns exports/001db2b9-e713-43e4-ac5d-2c52ef009ef1/223 --kind unused
   ```

3. Load it into a Solr collection. The documents the data resource had are replaced:

   ```bash
   .venv/bin/gbif2biocache load exports/001db2b9-e713-43e4-ac5d-2c52ef009ef1/223 --data-resource dr603 --solr http://localhost:8983/solr/biocache
   ```

   To write to a Solr on another machine, add `--allow-remote`. Without it the command stops, so a production index is never written to by accident.

`load` builds every document before it touches Solr, so a conversion that fails leaves the index as it was. Run one load at a time per collection: Solr's commit and rollback are of the whole collection, so two loads at once can publish or discard each other's documents.

#### One data resource for many datasets

A national portal keeps the records other countries publish about it in one data resource. Load each dataset with the country and `--replace dataset`, so the other datasets of that resource stay:

```bash
.venv/bin/gbif2biocache load exports/03d14189-f1bc-4ed7-a638-8ece364305ed/56 --data-resource dr603 --country ES --replace dataset --solr http://localhost:8983/solr/biocache
```

Without `--replace dataset` the command stops when the data resource holds other datasets, and says so. With it, the command stops when the resource holds documents another tool loaded: they carry no dataset key, and every record would be there twice.

`--country` also works with `convert` and `parity`. It needs an export in the pipelines layout.

To look at the documents without a Solr, use `convert` with `--out docs.jsonl` in place of `load` and `--solr`.

### Options that change the result

| Option | What it does |
|---|---|
| `--attribution map.json` | Data resource, provider, hubs and licence per GBIF dataset key, in place of `--data-resource`. `gbif2biocache attribution --collectory URL --out map.json` writes it from the portal's collectory. Format in [`attribution.py`](src/gbif2biocache/attribution.py). |
| `--collectory URL` | The web services of the portal's collectory (`https://collections.example.org/ws`). Gives each record the collection and institution its codes are mapped to, and with `--data-resource` the name, provider and licence of that data resource. It only reads. |
| `--namematching URL` | Matches each taxon against the portal's ala-namematching-service. Adds `lft`, `rgt`, species groups and vernacular names. Without it, a search for a genus doesn't find the records of its species. |
| `--match-by id`, `name` or `verbatim` | With `--namematching`: look a taxon up by its GBIF key (a portal on the GBIF backbone), by its name and classification (a portal with its own taxonomy), or as la-pipelines does, by what the publisher wrote (`verbatim`): the same taxon, match type and taxon issues as an index la-pipelines built. |
| `--names-cache names.db` | Keep the names service's answers in this file and reuse them in later runs. Delete it when the portal changes its names index. |
| `--time-zone Europe/Madrid` | Read dates that name no zone in this zone, as la-pipelines does on a machine set to it. Default: UTC. |
| `--geocode layers.json` | The country, province and biome of each record from the portal's own shapefiles, with la-pipelines' checks (`PRESUMED_NEGATED_LONGITUDE`, `STATE_COORDINATE_MISMATCH`…), in place of GBIF's country. The file names the layers of the portal's `geocodeConfig`; its format is at the top of [`geocode.py`](src/gbif2biocache/geocode.py). The biome layer is a bitmap and needs Pillow: `pip install -e '.[geocode]'`. |
| `--sampling URL` | The value of each layer of the portal's spatial service at the record's point (`cl*`, `el*`). It makes that service work, as la-pipelines' sampling does: a job per 25,000 different points. |
| `--lists URL` | The authoritative lists of the portal's lists tool each record's taxon is in (`speciesListUid`), and its conservation or invasive status there. |
| `--sensitive URL` | The portal's sensitive data service: the records of sensitive species get their coordinates generalised, their locality cleared and the note, as la-pipelines does; the values before go to `sensitive_*`. A service that does not answer stops the conversion. |
| `--sensitive-cache sds.db` | Keep that service's answers between runs. Delete it when the portal's sensitive lists change: an old answer can leave a species unprotected. |
| `--images URL` | The portal's image-service: a record whose media that service already holds gets `imageID`, `imageIDs` and `multimedia`, as la-pipelines' image sync does. It only reads; no file is sent. Needs an export in the pipelines layout. |
| `--clusters clusters.db` | The duplicates `gbif2biocache cluster` found: adds `duplicateStatus`, `isDuplicateOf` and the other duplicate fields to the records in that file. See "Duplicates" below. |
| `--continent gbif` | Keep the continent GBIF gives every record. Without it the continent is la-pipelines' (none for a record with coordinates), so the index equals one la-pipelines built. |
| `--sex gbif`, `--type-status gbif` | Keep GBIF's reading of `sex` and `typeStatus`, with its vocabularies. Without them the published terms are read as la-pipelines 2 reads them, which is what an index it built has: `MALE`, `FEMALE` and `HERMAPHRODITE` only (and `MALE` for `♂`), and no type status for `P`. |
| `--concept-names gbif` | Leave `establishmentMeans`, `degreeOfEstablishment` and `pathway` as GBIF names the concepts now (`native`). Without it they start with a capital (`Native`), as the vocabulary files of 2022 name them and a node that kept those files indexes them. |
| `--no-outlier-layers` | For a portal with no expert distributions and no jackknife: writes what la-pipelines' outlier steps write then (`outlierLayerCount` 0, `distanceFromExpertDistribution` -1). |
| `--ids ids.tsv` | Keep the id each record already has in the portal. `gbif2biocache ids --ws URL --data-resource drN --out ids.tsv` reads them from a running index. `--ids-key gbifid` when the portal's copy names its records by the gbifID. For a data resource of millions of records the file can be one that `gbif2biocache.ids.store` writes (SQLite): it is read a key at a time instead of being taken to memory. |
| `--checklist gbif` | Prefix of the checklist columns the taxonomy is read from. |
| `--country ES` | Only the records of that country: its slice of the dataset when GBIF made one, or the whole dataset with the other countries left out. Repeat it for several countries. |
| `--replace resource` or `dataset` | `load` only. What is removed before the new documents go in: everything the data resource had (default), or only this GBIF dataset. |
| `--id uuid` or `gbifid` | Record id: a UUID derived from the gbifID (default), or the gbifID itself. |
| `--report file.json` | Counts per field, records left out and values dropped. |

### Duplicates

la-pipelines looks for duplicates among the records of every data resource at once, so it is a step after the conversion. Write the documents of each resource to a file, look for duplicates in all the files, and send them with the result:

```bash
.venv/bin/gbif2biocache convert exports/<datasetKey>/<attempt> --data-resource dr320 --out docs/dr320.jsonl.gz
```

```bash
.venv/bin/gbif2biocache cluster docs/*.jsonl.gz --out clusters.db
```

```bash
.venv/bin/gbif2biocache send docs/dr320.jsonl.gz --clusters clusters.db --solr http://localhost:8983/solr/biocache
```

`cluster` with the files of one resource finds the duplicates inside it, not the ones it has in other resources. It keeps its work in a database on disk (`--work-dir` says where) and `--memory GB` limits the memory that database takes. `send` replaces the documents of the data resources in the files, as `load` does, and takes `--replace dataset` and `--allow-remote` too. A data resource converted in several files (some of the export's Parquet files each, to convert it in several processes) is sent one file at a time with `--replace none`, which removes nothing and reads each document once; add `--no-commit` when many are sent at once, and commit at the end, or every one of them waits for a new searcher of the whole collection. The rules, and what la-pipelines does that cannot be repeated, are in docs/DESIGN.md (rule 10).

## Try it on your machine

```bash
scripts/e2e-up.sh       # Solr 8.9 with the biocache configset (port 8984) and biocache-service 3.8.1 (port 8985), in Docker
scripts/check.sh        # every test; the ones against them run when they are up, and are skipped when not
scripts/e2e-down.sh     # stops them and removes their data
```

`scripts/solr-up.sh` starts the Solr alone.

To look at the index as a portal shows it, start ala-hub (the records search of a Living Atlas) on the local biocache-service. It listens on localhost only, has no login and only reads:

```bash
HUB_COLLECTORY=https://collections.example.org scripts/hub-up.sh
```

Then open `http://localhost:8986/occurrences/search?q=*:*`. `HUB_COLLECTORY` is the collectory the names of collections and data resources link to; `HUB_VERSION` chooses another version than 8.3.0. `scripts/hub-down.sh` stops it.

### A names server of your own

`lft`, `rgt` and the species groups come from the portal's name index, so `--namematching` needs a names service on that same index. With a copy of the index (gbif-taxonomy-for-la builds it) and the ala-namematching-server jar, start one on your machine:

```bash
NAMES_INDEX=/data/lucene/<index folder with cb/ and id/> NAMES_JAR=/path/to/ala-namematching-server.jar NAMES_GROUPS=/path/to/groups.json NAMES_SUBGROUPS=/path/to/subgroups.json scripts/names-up.sh
```

Then add `--namematching http://127.0.0.1:9179 --match-by id` to `convert`, `load` or `parity`. With the same variables, `scripts/e2e-up.sh` starts it too and gives it to the local biocache-service, which needs it to search by taxon (`lsid:`). `scripts/names-down.sh` stops it. Use the portal's own `groups.json` and `subgroups.json`: with other files the species groups differ. Release 1.8.1 of the server gives `lft`, `rgt` and the groups; see docs/DESIGN.md ("Names index") for what was checked with which build.

## Compare with a portal

`compare` takes records of a running index and looks the same records up in another, then lists the fields that are equal, different or on one side only. It reads every field each index returns, so it also shows what nobody thought of comparing. It only reads.

```bash
.venv/bin/gbif2biocache compare --ours http://localhost:8985 --theirs https://registros-ws.gbif.es --fq dataResourceUid:dr320 --sample 300
```

`parity` does it without loading: it converts the records, looks them up in a running biocache-service and compares them field by field. It only reads.

```bash
.venv/bin/gbif2biocache parity exports/<datasetKey>/<attempt> --data-resource dr603 --ws https://registros-ws.gbif.es --fq dataResourceUid:dr603 --their-time-zone Europe/Madrid
```

## A whole index

`convert` and `send` work on one data resource. The scripts in [scripts/whole-index](scripts/whole-index) do it for every data resource of a portal that has an export, several at a time, into a trial collection of a SolrCloud, and compare that collection with the one the portal reads. They are the scripts of the run described in [docs/DESIGN.md](docs/DESIGN.md#a-run-of-the-whole-index), not a finished tool.

## What it does not do

- **Sensitive data without `--sensitive`:** then the coordinates of sensitive species are not generalised. With it, a portal whose rules hide the date or the taxon of a record is not supported: the conversion stops.
- **Duplicates without `cluster`:** then `isInCluster` is false in every record and the `duplicate…` fields are missing.
- **Outlier detection**, for a portal that has expert distributions or runs the jackknife.
- **Some dates of numbers that GBIF did not read**: with a year of two digits, as "ddMMyyyy" or with a time zone. The common forms ("8/4/2021", "1/9/2011 10:00:00") are read day first, as la-pipelines does.
- **Sending images to image-service.** `--images` finds the ones that are already there; a medium the service does not hold gives the record no `imageID`.
- **Annotations by users:** biocache-service writes them into a new index itself (its `/sync`), as after a load by la-pipelines.
- **Datasets that are not published in GBIF.**

A run with every option, as the comparison with the Spanish node was made:

```bash
.venv/bin/gbif2biocache load exports/<datasetKey>/<attempt> --data-resource dr320 --collectory https://colecciones.gbif.es/ws --namematching https://name-matching.gbif.es --match-by verbatim --time-zone Europe/Madrid --ids ids-dr320.tsv --geocode layers.json --sampling https://espacial.gbif.es/ws --lists https://listas.gbif.es --sensitive https://datos-sensibles.gbif.es --no-outlier-layers --solr http://localhost:8983/solr/biocache
```

## Licence and sources

Apache-2.0, see [LICENSE](LICENSE). Some files come from other projects, whose code is under Apache-2.0 as well: `src/gbif2biocache/data/biocache-schema.xml` is the Solr schema of [AtlasOfLivingAustralia/pipelines](https://github.com/AtlasOfLivingAustralia/pipelines) at commit `ede867d7`, `src/gbif2biocache/data/sex-names.tsv` and `type-status-names.tsv` are the lists of names of [gbif/parsers](https://github.com/gbif/parsers) 0.63 (`dictionaries/parse/sex.tsv`, `typeStatus.tsv`), the version in the la-pipelines the node runs; `src/gbif2biocache/data/licence-names.txt` is its list of licence patterns (`livingatlas/pipelines/src/main/resources/license.txt`), `country-centre-points.txt` its centre points of countries, `confused-country-pairs.txt` and `country-continents.txt` are from [gbif/pipelines](https://github.com/gbif/pipelines) (`sdks/core/src/main/resources`), `continent-names.tsv` is from [gbif/parsers](https://github.com/gbif/parsers) (`dictionaries/parse/continents.tsv`), `country-codes.json` and `countries.json` are GBIF's enumeration of countries (`api.gbif.org/v1/enumeration/country`: its names and codes, and its titles), and the files in `solr/biocache/conf/` and `e2e/biocache/config/pipelines-field-config.json` come from [ala-install](https://github.com/AtlasOfLivingAustralia/ala-install); they are used only to run the local Solr and biocache-service for the tests. `e2e/hub/config/charts.json` and `grouped_facets_ala.json` are ala-install's too, for the local ala-hub.
